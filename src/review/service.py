from __future__ import annotations

import json
import hashlib
import logging
import os
import shutil
import stat
import threading
import time
from pathlib import Path

from .agent import ReviewAgent
from .config import load_policy, safe_path
from .evidence import collect
from .gitlab import BotGitLab
from .models import Draft, Verification
from .process import Cancelled, run_process
from .report import reconcile, render
from .store import RunStore, now
from .security import redact_value


logger = logging.getLogger(__name__)


class ReviewService:
    def __init__(
        self, directory: Path, gitlab_factory=BotGitLab, agent_factory=ReviewAgent
    ):
        self.store = RunStore(directory)
        self.gitlab_factory = gitlab_factory
        self.agent_factory = agent_factory
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.lock = None

    def start(self):
        import fcntl

        self.lock = (self.store.directory / "worker.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            self.lock = None
            raise RuntimeError("Run one GitBard application worker per state directory")
        self.store.recover()
        self.thread = threading.Thread(
            target=self._worker, name="gitbard-review", daemon=True
        )
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=15)
        if self.lock and (not self.thread or not self.thread.is_alive()):
            self.lock.close()

    def submit(self, payload):
        if not os.getenv("GITBARD_GITLAB_TOKEN"):
            raise ValueError("/review requires GITBARD_GITLAB_TOKEN for ais-bugbard")
        run, created = self.store.enqueue(payload)
        self.wake.set()
        return run, created

    def _worker(self):
        while not self.stop_event.is_set():
            self.wake.clear()
            run = self.store.claim()
            if run:
                try:
                    self.execute(run)
                except Exception:
                    # Artifact I/O can fail outside execute's reporting handler.
                    # Keep subsequent queued reviews moving after such a failure.
                    logger.exception("Review worker failed for run %s", run["id"])
                    self.store.update(
                        run["id"],
                        status="failed",
                        error="Worker or artifact storage failed; inspect server logs",
                    )
            else:
                self.wake.wait(timeout=5)

    def execute(self, run: dict):
        run_id = run["id"]
        directory = self.store.directory / "runs" / run_id
        directory.mkdir(parents=True, mode=0o700)
        workspace = directory / "workspace"
        deadline = time.monotonic() + int(
            os.getenv("GITBARD_RUN_TIMEOUT_SECONDS", "2700")
        )
        gitlab = None
        stages = []
        context = None

        def cancelled():
            if self.stop_event.is_set() or self.store.get(run_id)["cancelled"]:
                return True
            if time.monotonic() >= deadline:
                raise TimeoutError("Review exceeded its total execution deadline")
            return False

        def save(name, value):
            if gitlab:
                value = redact_value(value, gitlab.redact)
            (directory / name).write_text(
                json.dumps(value, indent=2, ensure_ascii=False)
            )

        def publish(report=None, *, final=False):
            state = self.store.get(run_id)
            # Once verification is persisted, status/error updates must retain it,
            # including recovery after a successful write whose response was lost.
            if report is None:
                report = state.get("report")
            if final:
                state["status"] = "completed"
            body = gitlab.redact(render(state, report))
            (directory / "report.md").write_text(body)
            endpoint = f"projects/{run['project']}/merge_requests/{run['iid']}/notes"
            if state["note_id"]:
                gitlab.request(
                    f"{endpoint}/{state['note_id']}", method="PUT", data={"body": body}
                )
            else:
                # The marker allows recovery after a successful POST whose response
                # was lost. Never duplicate a note within one run.
                notes = gitlab.pages(endpoint, [], max_pages=10)
                marker = f"<!-- gitbard:review:{run_id} -->"
                existing = next(
                    (
                        n
                        for n in notes
                        if marker in str(n.get("body"))
                        and (n.get("author") or {}).get("username") == gitlab.username
                    ),
                    None,
                )
                note = existing or gitlab.request(
                    endpoint, method="POST", data={"body": body}
                )
                self.store.update(run_id, note_id=note["id"])
                if existing:
                    gitlab.request(
                        f"{endpoint}/{note['id']}", method="PUT", data={"body": body}
                    )

        def stage(name, fn, outcome):
            if cancelled():
                raise Cancelled("Review cancelled")
            entry = {
                "name": name,
                "status": "running",
                "started_at": now(),
                "outcome": "",
            }
            stages.append(entry)
            self.store.update(run_id, stages=stages)
            if gitlab and run.get("identity_verified"):
                try:
                    publish()
                except Exception as exc:
                    logger.warning(
                        "Progress note update failed for run %s: %s",
                        run_id,
                        gitlab.redact(str(exc))[:1000],
                    )
            value = fn()
            entry.update(status="completed", finished_at=now(), outcome=outcome)
            self.store.update(run_id, stages=stages)
            return value

        try:
            gitlab = self.gitlab_factory(self.store.directory, cancelled)
            stage(
                "Verify bot identity",
                gitlab.verify_identity,
                f"Authenticated as {gitlab.username}",
            )
            run["identity_verified"] = True
            context = stage(
                "Collect GitLab evidence",
                lambda: collect(gitlab, run["project"], run["iid"]),
                "Pinned MR diff, discussions, linked issues and head CI",
            )
            stage(
                "Prepare pinned workspace",
                lambda: gitlab.clone(
                    context["project"], context["refs"]["head"], run["iid"], workspace
                ),
                context["refs"]["head"],
            )
            snapshot = self._workspace_snapshot(
                workspace, context["refs"]["head"], gitlab.env
            )
            save(
                "workspace_snapshot.json",
                {"head": context["refs"]["head"], "sha256": snapshot},
            )
            paths = sorted(
                {
                    safe_path(c.get("new_path") or c["old_path"])
                    for c in context["changes"]
                }
            )
            policy = stage(
                "Load repository policy",
                lambda: load_policy(workspace, context["refs"]["start"], paths),
                f"Target revision {context['refs']['start']}",
            )
            context["policy"] = policy
            if policy["config"]["preparation_commands"]:

                def prepare():
                    prep_deadline = time.monotonic() + min(
                        policy["config"]["preparation_seconds"],
                        int(os.getenv("GITBARD_PREPARATION_MAX_SECONDS", "600")),
                    )
                    records = []
                    for command in policy["config"]["preparation_commands"]:
                        result = run_process(
                            command,
                            cwd=workspace,
                            env=gitlab.env,
                            timeout=max(0.01, prep_deadline - time.monotonic()),
                            max_bytes=2_000_000,
                            cancelled=cancelled,
                        )
                        records.append(
                            {
                                "command": command,
                                "returncode": result.returncode,
                                "stdout": gitlab.redact(result.stdout),
                                "stderr": gitlab.redact(result.stderr),
                            }
                        )
                        if result.returncode:
                            context["limitations"].append(
                                "A configured preparation command failed; do not claim the test environment is ready."
                            )
                            break
                    save("preparation.json", records)
                    context["sources"].append(
                        {
                            "id": "preparation",
                            "kind": "local preparation results",
                            "url": context["mr_url"],
                            "data": records,
                        }
                    )

                stage(
                    "Prepare test environment",
                    prepare,
                    "See preparation evidence for command outcomes",
                )
                self._assert_workspace(
                    workspace, context["refs"]["head"], gitlab.env, snapshot
                )
            if (workspace / ".gitmodules").exists():
                context["limitations"].append(
                    "Submodules are not initialized automatically; review covers the root repository and submodule pointer changes."
                )
            excluded = set(paths) - set(policy["paths"])
            if excluded:
                context["limitations"].append(
                    "Excluded paths: " + ", ".join(sorted(excluded))
                )
            context["changes"] = [
                c
                for c in context["changes"]
                if (c.get("new_path") or c.get("old_path")) not in excluded
            ]
            if any(p.startswith(".gitbard/") or p.endswith("AGENTS.md") for p in paths):
                context["limitations"].append(
                    "Proposed policy changes are reviewed as changes; this run uses the pinned target-branch policy."
                )
            save("context.json", context)
            save("policy.json", policy)
            if len(json.dumps(context)) > 2_000_000:
                raise ValueError(
                    "Collected review context exceeds 2 MB; retained for inspection. Narrow the MR or repository scope"
                )
            agent = self.agent_factory(gitlab, self.store.directory, cancelled)
            request = run["payload"]["object_attributes"]["note"]
            draft = stage(
                "Investigate changes",
                lambda: agent.run(
                    "detect",
                    Draft,
                    workspace=workspace,
                    run_dir=directory,
                    policy=policy,
                    request=request,
                ),
                "Candidate findings and evidence checks collected",
            )
            self._assert_workspace(
                workspace, context["refs"]["head"], gitlab.env, snapshot
            )
            save("draft.json", draft.model_dump())
            verification = stage(
                "Verify findings and checks",
                lambda: agent.run(
                    "verify",
                    Verification,
                    workspace=workspace,
                    run_dir=directory,
                    policy=policy,
                    request=request,
                ),
                "Independent verification completed",
            )
            self._assert_workspace(
                workspace, context["refs"]["head"], gitlab.env, snapshot
            )
            save("verification.json", verification.model_dump())
            report = reconcile(draft, verification, context, workspace)
            current = gitlab.request(
                f"projects/{run['project']}/merge_requests/{run['iid']}"
            )
            report["superseded"] = (
                current.get("sha") or (current.get("diff_refs") or {}).get("head_sha")
            ) != context["refs"]["head"]
            report["models"] = {}
            for role in ("detect", "verify"):
                metadata_path = directory / f"{role}.metadata.json"
                if metadata_path.exists():
                    report["models"][role] = json.loads(metadata_path.read_text())[
                        "model"
                    ]
            report = redact_value(report, gitlab.redact)
            self.store.update(run_id, report=report, status="publishing")
            save("report.json", report)
            stage(
                "Publish review",
                lambda: publish(report),
                "Structured review published to GitLab",
            )
            # Expose terminal success only after the final remote write. Otherwise
            # callers can stop the worker while its last publication is in flight.
            publish(report, final=True)
            self.store.update(run_id, status="completed", stages=stages)
        except Exception as exc:
            message = gitlab.redact(str(exc)) if gitlab else str(exc)
            status = "cancelled" if isinstance(exc, Cancelled) else "failed"
            if self.stop_event.is_set():
                status = "interrupted"
            if stages and (
                stages[-1]["status"] == "running"
                or stages[-1]["name"] == "Publish review"
            ):
                stages[-1].update(
                    status=status, outcome=message[:1000], finished_at=now()
                )
            self.store.update(
                run_id, status=status, error=message[:2000], stages=stages
            )
            failed_run = self.store.get(run_id)
            (directory / "report.md").write_text(
                render(failed_run, failed_run.get("report"))
            )
            if gitlab and run.get("identity_verified"):
                try:
                    gitlab.cancelled = lambda: False
                    publish()
                except Exception:
                    logger.warning("Could not publish failure for review %s", run_id)
            logger.warning("Review %s ended with status %s", run_id, status)
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    @staticmethod
    def _workspace_snapshot(workspace, head, env):
        # A fresh checkout can look dirty when committed CRLF bytes disagree
        # with .gitattributes. Compare actual bytes against the initial checkout,
        # plus the index and HEAD, instead of relying on Git's clean filters.
        git_env = {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        revision = run_process(["git", "rev-parse", "HEAD"], cwd=workspace, env=git_env)
        if revision.returncode or revision.stdout.strip() != head:
            raise RuntimeError("Reviewer changed HEAD; refusing a modified snapshot")
        listing = run_process(
            ["git", "ls-files", "--stage", "-z"], cwd=workspace, env=git_env
        )
        if listing.returncode:
            raise RuntimeError("Cannot inspect tracked snapshot")
        digest = hashlib.sha256(listing.stdout.encode())
        for entry in listing.stdout.split("\0"):
            if not entry:
                continue
            index, _, name = entry.partition("\t")
            path = workspace / safe_path(name)
            if index.startswith("160000 "):
                digest.update(
                    b"submodule-initialized"
                    if (path / ".git").exists()
                    else b"submodule-empty"
                )
                continue
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                digest.update(b"missing\0")
                continue
            digest.update(str(stat.S_IFMT(mode) | (mode & 0o111)).encode() + b"\0")
            if stat.S_ISLNK(mode):
                digest.update(os.fsencode(os.readlink(path)))
            elif stat.S_ISREG(mode):
                with path.open("rb") as file:
                    file_digest = hashlib.file_digest(file, "sha256")
                digest.update(file_digest.digest())
            else:
                raise RuntimeError(f"Unexpected tracked file type: {name}")
            digest.update(b"\0")
        return digest.hexdigest()

    @classmethod
    def _assert_workspace(cls, workspace, head, env, snapshot):
        if cls._workspace_snapshot(workspace, head, env) != snapshot:
            raise RuntimeError(
                "Reviewer changed tracked code or index; refusing a review of a modified snapshot"
            )
