import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app
from src.review.agent import ReviewAgent, final_response, structured_response
from src.review.config import load_policy
from src.review.evidence import collect
from src.review.gitlab import BotGitLab
from src.review.models import Draft, Verification
from src.review.process import Cancelled, run_process
from src.review.report import reconcile
from src.review.service import ReviewService
from src.review.store import RunStore


def payload(note="/review", note_id=55):
    return {
        "object_kind": "note",
        "user": {"username": "alice"},
        "project": {"id": 9},
        "merge_request": {"iid": 42},
        "object_attributes": {
            "id": note_id,
            "note": note,
            "noteable_type": "MergeRequest",
            "noteable_iid": 42,
        },
    }


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Fixture")
    (repo / "calc.py").write_text("def divide(a, b):\n    return a / b\n")
    (repo / "AGENTS.md").write_text("Use focused regression tests.\n")
    (repo / ".gitbard").mkdir()
    (repo / ".gitbard/config.yaml").write_text("version: 1\nmax_findings: 3\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text("def divide(a, b):\n    return a / 0\n")
    (repo / ".gitbard/config.yaml").write_text(
        "version: 1\ncheck_overrides:\n  red-green: false\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "candidate")
    return repo, base, git(repo, "rev-parse", "HEAD")


def evidence(repo, base, head):
    return {
        "refs": {"head": head, "start": base, "base": base},
        "project": {"web_url": "https://gitlab.example/team/repo"},
        "mr_url": "https://gitlab.example/team/repo/-/merge_requests/42",
        "limitations": [],
        "sources": [
            {
                "id": "mr",
                "url": "https://gitlab.example/team/repo/-/merge_requests/42",
                "kind": "merge_request",
            }
        ],
        "policy": load_policy(repo, base, ["calc.py", ".gitbard/config.yaml"]),
    }


def candidate():
    return Draft.model_validate(
        {
            "summary": "Changes division.",
            "findings": [
                {
                    "id": "F1",
                    "severity": "High",
                    "title": "Division always fails",
                    "path": "calc.py",
                    "line": 2,
                    "explanation": "The divisor is always zero, raising ZeroDivisionError for every call.",
                    "recommendation": "Use b as the divisor.",
                    "evidence": [
                        {
                            "source": "repo:calc.py",
                            "detail": "Line 2 uses literal zero.",
                        }
                    ],
                }
            ],
        }
    )


def verified():
    return Verification.model_validate(
        {
            "decisions": [
                {
                    "finding_id": "F1",
                    "verdict": "ACCEPT",
                    "reason": "Confirmed literal zero divisor.",
                    "evidence": [
                        {
                            "source": "repo:calc.py",
                            "detail": "Every call evaluates a / 0.",
                        }
                    ],
                }
            ],
            "checks": [
                {
                    "id": "red-green",
                    "status": "PASS",
                    "explanation": "Author says tests pass.",
                    "evidence": [],
                }
            ],
        }
    )


def test_target_policy_scoping_and_invalid_configuration(repository):
    repo, base, head = repository
    policy = load_policy(repo, base, ["calc.py"])
    assert policy["config"]["max_findings"] == 3
    assert "red-green" in {c["id"] for c in policy["checks"]}
    (repo / ".gitbard/checks").mkdir()
    (repo / ".gitbard/checks/frontend.md").write_text(
        "---\nid: ui\ntitle: Frontend\npaths: ['ui/**']\n---\nUse shared UI components.\n"
    )
    (repo / ".gitbard/config.yaml").write_text(
        "version: 1\ninstruction_files: ['missing.md']\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "policy")
    with pytest.raises(ValueError, match="missing"):
        load_policy(repo, git(repo, "rev-parse", "HEAD"), ["calc.py"])
    (repo / ".gitbard/config.yaml").write_text("version: 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "policy fix")
    scoped_sha = git(repo, "rev-parse", "HEAD")
    assert "ui" not in {
        c["id"] for c in load_policy(repo, scoped_sha, ["calc.py"])["checks"]
    }
    assert "ui" in {
        c["id"] for c in load_policy(repo, scoped_sha, ["ui/page.tsx"])["checks"]
    }


def test_verification_downgrades_unproven_passes_and_requires_all_decisions(repository):
    repo, base, head = repository
    context = evidence(repo, base, head)
    report = reconcile(candidate(), verified(), context, repo)
    assert len(report["findings"]) == 1
    assert all(c["status"] == "UNVERIFIED" for c in report["checks"])
    with pytest.raises(ValueError, match="every candidate"):
        reconcile(candidate(), Verification(), context, repo)
    rejection = verified()
    rejection.decisions[0].verdict = "REJECT"
    assert reconcile(candidate(), rejection, context, repo)["findings"] == []


@pytest.mark.parametrize(
    "invalid", ["location", "reference", "outside_scope", "untracked_evidence"]
)
def test_fabricated_or_out_of_scope_findings_are_withheld(repository, invalid):
    repo, base, head = repository
    draft = candidate()
    if invalid == "location":
        draft.findings[0].line = 999
    elif invalid == "reference":
        draft.findings[0].evidence[0].source = "invented-test-result"
    elif invalid == "untracked_evidence":
        (repo / "invented.txt").write_text("A fabricated repository source")
        draft.findings[0].evidence[0].source = "repo:invented.txt"
    else:
        draft.findings[0].path = "AGENTS.md"
    report = reconcile(draft, verified(), evidence(repo, base, head), repo)
    assert not report["findings"]
    assert report["limitations"]


def test_bot_identity_and_agent_environment_do_not_inherit_personal_connections(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example")
    monkeypatch.delenv("GITBARD_GITLAB_TOKEN", raising=False)
    monkeypatch.setenv("GITLAB_TOKEN", "personal-token")
    with pytest.raises(ValueError, match="personal credentials"):
        BotGitLab(tmp_path)
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", "bot-token")
    monkeypatch.setenv("JIRA_TOKEN", "personal-jira")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"mcp":{"jira":{"enabled":true}}}')
    bot = BotGitLab(tmp_path)
    assert bot.env["GITLAB_TOKEN"] == "bot-token"
    assert "JIRA_TOKEN" not in bot.env
    assert Path(bot.env["GLAB_CONFIG_DIR"], "config.yml").is_file()
    monkeypatch.setattr(
        bot, "request", lambda *args, **kwargs: {"username": "developer"}
    )
    with pytest.raises(RuntimeError, match="refusing another account"):
        bot.verify_identity()
    monkeypatch.setattr(
        bot, "request", lambda *args, **kwargs: {"username": "ais-bugbard"}
    )
    assert bot.verify_identity()["username"] == "ais-bugbard"
    env = ReviewAgent(bot, tmp_path).environment(tmp_path, tmp_path, "detect", "Review")
    assert "GITLAB_TOKEN" not in env
    assert "GLAB_CONFIG_DIR" not in env
    assert "JIRA_TOKEN" not in env
    assert "jira" not in env["OPENCODE_CONFIG_CONTENT"]
    assert env["XDG_CONFIG_HOME"].startswith(str(tmp_path))
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "true"
    monkeypatch.setenv("GITBARD_REVIEW_MAX_STEPS", "3")
    limited = ReviewAgent(bot, tmp_path).environment(
        tmp_path, tmp_path, "detect", "Review"
    )
    assert (
        json.loads(limited["OPENCODE_CONFIG_CONTENT"])["agent"]["detect"]["steps"] == 3
    )
    monkeypatch.setenv("GITBARD_REVIEW_MAX_STEPS", "0")
    with pytest.raises(ValueError, match="between 2 and 60"):
        ReviewAgent(bot, tmp_path).environment(tmp_path, tmp_path, "detect", "Review")


def test_bot_client_uses_explicit_host_and_json_stdin(tmp_path, monkeypatch):
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example")
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", "bot-secret")
    calls = []

    def process(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, '{"id":1}', "")

    monkeypatch.setattr("src.review.gitlab.run_process", process)
    bot = BotGitLab(tmp_path)
    assert bot.request(
        "projects/9/merge_requests/42/notes",
        method="POST",
        data={"body": "literal `x` $HOME\nnext"},
    ) == {"id": 1}
    args, kwargs = calls[0]
    assert "bot-secret" not in str(args)
    assert args[args.index("--hostname") + 1] == "gitlab.example"
    assert args[args.index("--header") + 1] == "Content-Type: application/json"
    assert json.loads(kwargs["stdin"])["body"] == "literal `x` $HOME\nnext"
    with pytest.raises(ValueError):
        bot.request("https://other.example/user")


def test_process_timeout_output_limit_and_cancellation():
    env = {"PATH": os.environ.get("PATH", "")}
    with pytest.raises(TimeoutError) as timed_out:
        run_process(
            [
                sys.executable,
                "-c",
                "import time; print('partial trace', flush=True); time.sleep(30)",
            ],
            env=env,
            timeout=0.3,
        )
    assert timed_out.value.stdout == "partial trace\n"
    with pytest.raises(RuntimeError, match="output exceeded"):
        run_process([sys.executable, "-c", "print('x' * 2000)"], env=env, max_bytes=100)
    with pytest.raises(Cancelled):
        run_process(["not-a-command"], env=env, cancelled=lambda: True)


def test_durable_queue_deduplicates_recovers_and_cancels(tmp_path):
    store = RunStore(tmp_path)
    first, created = store.enqueue(payload())
    assert created
    duplicate, created = RunStore(tmp_path).enqueue(payload())
    assert not created and duplicate["id"] == first["id"]
    assert store.claim()["id"] == first["id"]
    store.update(first["id"], status="publishing")
    store.recover()
    assert store.get(first["id"])["status"] == "interrupted"
    second, _ = store.enqueue(payload(note_id=56))
    store.cancel(second["id"])
    assert store.claim() is None
    assert store.get(second["id"])["status"] == "cancelled"


def test_webhook_new_command_accepts_without_running_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", "fake-bot")
    monkeypatch.setenv("WEBHOOK_SECRET", "test-secret")
    manager = ReviewService(tmp_path)
    monkeypatch.setattr(app.app.state, "reviews", manager, raising=False)
    client = TestClient(app.app)
    assert client.post("/webhook", json=payload()).status_code == 401
    headers = {"X-Gitlab-Token": "test-secret"}
    response = client.post("/webhook", json=payload(), headers=headers)
    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert (
        client.post("/webhook", json=payload(), headers=headers).json()["status"]
        == "duplicate"
    )
    assert manager.store.get(response.json()["run_id"])["status"] == "queued"
    for note in (
        "/reviewer",
        "`/review`",
        "```\n/review\n```",
        "> /review",
        "/oc_review",
        "/oc_ask",
        "@ais-bugbard",
    ):
        assert (
            client.post("/webhook", json=payload(note), headers=headers).json()[
                "status"
            ]
            == "ignored"
        )
    issue = payload()
    issue["object_attributes"]["noteable_type"] = "Issue"
    assert (
        client.post("/webhook", json=issue, headers=headers).json()["reason"]
        == "review_requires_merge_request"
    )
    own = payload()
    own["user"]["username"] = "ais-bugbard"
    assert (
        client.post("/webhook", json=own, headers=headers).json()["reason"]
        == "self_note"
    )
    monkeypatch.setenv("GITBARD_ADMIN_TOKEN", "operator")
    assert client.get("/api/reviews").status_code == 401
    assert (
        client.get(
            "/api/reviews", headers={"Authorization": "Bearer operator"}
        ).status_code
        == 200
    )


class FakeGitLab:
    username = "ais-bugbard"
    host = "gitlab.example"
    env = {"PATH": os.environ.get("PATH", "")}

    def __init__(self, repo, base, head):
        self.repo, self.base, self.head = repo, base, head
        self.calls = []
        self.notes = []
        self.cancelled = lambda: False
        self.stale = False
        self.fail_publish = False
        self.fail_final_publish = False

    def redact(self, text):
        return text

    def verify_identity(self):
        return {"username": self.username}

    def clone(self, project, sha, iid, workspace):
        subprocess.run(
            ["git", "clone", "-q", str(self.repo), str(workspace)], check=True
        )
        git(workspace, "checkout", "--detach", sha)

    def pages(self, endpoint, limitations, max_pages=10):
        if endpoint.endswith("/versions"):
            return [{"id": 7, "head_commit_sha": self.head}]
        if endpoint.endswith("/notes") and "/issues/" not in endpoint:
            return self.notes
        if endpoint.endswith("/pipelines"):
            return [{"id": 1, "sha": "0" * 40}]
        return []

    def request(self, endpoint, *, method="GET", data=None):
        self.calls.append((endpoint, method, data))
        if method != "GET":
            if self.fail_final_publish and "**Status:** completed" in data["body"]:
                raise RuntimeError("Final publication failed")
            if self.fail_publish and "### Findings" in data["body"]:
                raise RuntimeError("GitLab unavailable")
            if method == "POST":
                self.notes.append(
                    {
                        "id": 50,
                        "body": data["body"],
                        "author": {"username": self.username},
                    }
                )
            else:
                self.notes[-1]["body"] = data["body"]
            return {"id": 50}
        if endpoint == "projects/9":
            return {
                "id": 9,
                "web_url": "https://gitlab.example/team/repo",
                "http_url_to_repo": "https://gitlab.example/team/repo.git",
            }
        if endpoint.endswith("/versions/7"):
            return {
                "head_commit_sha": self.head,
                "base_commit_sha": self.base,
                "start_commit_sha": self.base,
                "diffs": [
                    {
                        "old_path": "calc.py",
                        "new_path": "calc.py",
                        "diff": "@@ -1,2 +1,2 @@\n def divide(a, b):\n-    return a / b\n+    return a / 0",
                    }
                ],
            }
        if "/issues/" in endpoint:
            raise RuntimeError("Issue access denied")
        if endpoint.endswith("/merge_requests/42"):
            count = sum(
                ep.endswith("/merge_requests/42") and method == "GET"
                for ep, method, _ in self.calls
            )
            return {
                "iid": 42,
                "sha": "f" * 40 if self.stale and count > 1 else self.head,
                "web_url": "https://gitlab.example/team/repo/-/merge_requests/42",
                "title": "Fix CALC-12",
                "description": "Related to #9",
            }
        raise AssertionError(endpoint)


class FakeAgent:
    def select_scope(self, *, context, **kwargs):
        from src.review.scope import ReviewScope, scope_input
        return ReviewScope(rationale="No concrete expectations in fixture."), scope_input(context)

    def run(self, role, schema, **kwargs):
        if role == "detect":
            return candidate()
        return verified()


@pytest.mark.parametrize(
    "failure", [None, "publish", "final_publish", "mutation", "identity"]
)
def test_full_review_retains_evidence_and_reports_actual_outcome(
    repository, tmp_path, failure
):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    bot.stale = True
    if failure == "publish":
        bot.fail_publish = True
    if failure == "final_publish":
        bot.fail_final_publish = True
    if failure == "identity":

        def reject_identity():
            raise RuntimeError("Wrong identity")

        bot.verify_identity = reject_identity

    class Agent(FakeAgent):
        def run(self, role, schema, **kwargs):
            if failure == "mutation":
                (kwargs["workspace"] / "calc.py").write_text("changed\n")
            return super().run(role, schema, **kwargs)

    manager = ReviewService(
        tmp_path / "state",
        gitlab_factory=lambda *_: bot,
        agent_factory=lambda *_: Agent(),
    )
    queued, _ = manager.store.enqueue(payload())
    original_request = bot.request

    def request_with_publication_guard(endpoint, **kwargs):
        if "**Status:** completed" in (kwargs.get("data") or {}).get("body", ""):
            assert manager.store.get(queued["id"])["status"] == "publishing"
        return original_request(endpoint, **kwargs)

    bot.request = request_with_publication_guard
    manager.execute(manager.store.claim())
    run = manager.store.get(queued["id"])
    directory = manager.store.directory / "runs" / queued["id"]
    assert run["status"] == ("completed" if failure is None else "failed")
    assert not (directory / "workspace").exists()
    assert (directory / "report.md").exists()
    if failure == "identity":
        assert not bot.calls
        return
    assert len([c for c in bot.calls if c[1] == "POST"]) == 1
    context = json.loads((directory / "context.json").read_text())
    assert context["policy"]["revision"] == base
    assert not any("Jira" in s for s in context["limitations"])
    assert not any("No CI pipeline" in s for s in context["limitations"])
    assert any("No CI pipeline" in s for s in context["ci_limitations"])
    assert any("linked issue" in s for s in context["reference_collection_notes"])
    if failure is None:
        assert run["report"]["superseded"]
        assert run["report"]["findings"][0]["title"] == "Division always fails"
        assert "**Status:** completed" in bot.notes[0]["body"]
        assert "UNVERIFIED" in bot.notes[0]["body"]
    else:
        assert "**Status:** failed" in (directory / "report.md").read_text()
        if failure != "publish":
            assert "**Status:** failed" in bot.notes[0]["body"]
        else:
            # Persistent API failure cannot update the remote note, but must not
            # discard the verified review from local artifacts or recovery writes.
            assert "Division always fails" in (directory / "report.md").read_text()
            recovery = bot.calls[-1][2]["body"]
            assert "**Status:** failed" in recovery
            assert "Division always fails" in recovery


@pytest.mark.parametrize("response_lost", [False, True])
@pytest.mark.parametrize("recovery_fails", [False, True])
def test_final_publication_failure_preserves_verified_review(
    repository, tmp_path, response_lost, recovery_fails
):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    original_request = bot.request
    successful_reports = []

    def request(endpoint, *, method="GET", data=None):
        body = (data or {}).get("body", "")
        if "**Status:** completed" in body:
            assert successful_reports, "The full review must already be published"
            if response_lost:
                original_request(endpoint, method=method, data=data)
            raise RuntimeError("Completion response unavailable")
        if recovery_fails and "**Status:** failed" in body:
            raise RuntimeError("Recovery publication unavailable")
        result = original_request(endpoint, method=method, data=data)
        if "### Findings" in body:
            successful_reports.append(body)
        return result

    bot.request = request
    manager = ReviewService(
        tmp_path / "state",
        gitlab_factory=lambda *_: bot,
        agent_factory=lambda *_: FakeAgent(),
    )
    queued, _ = manager.store.enqueue(payload())
    manager.execute(manager.store.claim())
    run = manager.store.get(queued["id"])
    directory = manager.store.directory / "runs" / queued["id"]
    local_report = (directory / "report.md").read_text()

    assert run["status"] == "failed"
    assert run["error"] == "Completion response unavailable"
    assert run["stages"][-1]["status"] == "failed"
    assert json.loads((directory / "report.json").read_text()) == run["report"]
    assert "**Status:** failed" in local_report
    assert "Completion response unavailable" in local_report
    for body in (local_report, bot.notes[0]["body"]):
        assert "Division always fails" in body
        assert "### Requirements and policy" in body
        assert "Red / green evidence" in body
        assert head in body
    if not recovery_fails:
        assert bot.notes[0]["body"] == local_report


def test_evidence_refuses_mismatched_diff_and_keeps_pagination_limit(repository):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    original = bot.request

    def mismatched(endpoint, **kwargs):
        value = original(endpoint, **kwargs)
        if endpoint.endswith("/versions/7"):
            value["head_commit_sha"] = base
        return value

    bot.request = mismatched
    with pytest.raises(ValueError, match="Inconsistent"):
        collect(bot, 9, 42)
    fake = object.__new__(BotGitLab)
    fake.request = lambda endpoint: list(range(100))
    limitations = []
    assert len(fake.pages("items", limitations, max_pages=2)) == 200
    assert limitations


def test_real_agent_adapter_parses_stream_and_rejects_invalid_json(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example")
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", "bot")
    bot = BotGitLab(tmp_path)
    script = tmp_path / "fake_agent.py"
    script.write_text(
        "import json\nprint(json.dumps({'type':'text','part':{'text':json.dumps({'summary':'Reviewed safely'})}}))\n"
    )
    monkeypatch.setenv("OPENCODE_COMMAND", f"{sys.executable} {script}")
    config = {"config": {"validation_seconds": 10}}
    result = ReviewAgent(bot, tmp_path).run(
        "detect",
        Draft,
        workspace=tmp_path,
        run_dir=tmp_path,
        policy=config,
        request="/review",
    )
    assert result.summary == "Reviewed safely"
    script.write_text(
        "import json\nprint(json.dumps({'type':'error','error':{'type':'provider.no-route','message':'Model unavailable: test/model'}}))\nraise SystemExit(1)\n"
    )
    with pytest.raises(RuntimeError, match="Model unavailable: test/model"):
        ReviewAgent(bot, tmp_path).run(
            "detect",
            Draft,
            workspace=tmp_path,
            run_dir=tmp_path,
            policy=config,
            request="/review",
        )

    script.write_text("print('not a structured review')\n")
    with pytest.raises(ValueError, match="valid structured review"):
        ReviewAgent(bot, tmp_path).run(
            "detect",
            Draft,
            workspace=tmp_path,
            run_dir=tmp_path,
            policy=config,
            request="/review",
        )


def test_structured_response_uses_final_turn_without_investigation_commentary():
    events = [
        {
            "type": "text",
            "part": {
                "messageID": "investigate",
                "id": "p1",
                "text": "I will inspect the test runner.",
            },
        },
        {"type": "step_finish", "part": {"messageID": "investigate"}},
        {
            "type": "text",
            "part": {
                "messageID": "final",
                "id": "p2",
                "text": '{"summary":"Review complete"}',
            },
        },
        {"type": "step_finish", "part": {"messageID": "final"}},
    ]
    result = Draft.model_validate_json(
        final_response("\n".join(json.dumps(e) for e in events))
    )
    assert result.summary == "Review complete"
    assert (
        structured_response(
            'Step limit reached.\n\n{"summary":"Review complete"}', Draft
        ).summary
        == "Review complete"
    )
    with pytest.raises(ValueError):
        structured_response('{"summary":"Earlier draft"}\nThe review failed.', Draft)
    metadata = structured_response(
        '{"summary":"Review complete","reason-omitted":false}', Draft
    )
    assert metadata.summary == "Review complete" and metadata.limitations
    with pytest.raises(ValueError):
        structured_response(
            '{"summary":"Review complete","findings":"invalid","extra":false}', Draft
        )
    with pytest.raises(ValueError):
        structured_response('{"reason-omitted":false}', Draft)
    # Never fall back to an earlier valid JSON draft when the final answer is invalid.
    events.extend(
        [
            {
                "type": "text",
                "part": {"messageID": "later", "id": "p3", "text": "Incomplete result"},
            },
            {"type": "step_finish", "part": {"messageID": "later"}},
        ]
    )
    with pytest.raises(ValueError):
        Draft.model_validate_json(
            final_response("\n".join(json.dumps(e) for e in events))
        )


@pytest.mark.parametrize("exit_code", [0, 7])
def test_opt_in_preparation_records_real_command_outcomes(
    repository, tmp_path, exit_code
):
    repo, _, _ = repository
    command = [
        sys.executable,
        "-c",
        f"print('environment ready'); raise SystemExit({exit_code})",
    ]
    (repo / ".gitbard/config.yaml").write_text(
        json.dumps({"version": 1, "preparation_commands": [command]})
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "trusted preparation")
    head = git(repo, "rev-parse", "HEAD")
    bot = FakeGitLab(repo, head, head)
    manager = ReviewService(
        tmp_path / "state",
        gitlab_factory=lambda *_: bot,
        agent_factory=lambda *_: FakeAgent(),
    )
    queued, _ = manager.store.enqueue(payload())
    manager.execute(manager.store.claim())
    run = manager.store.get(queued["id"])
    assert run["status"] == "completed"
    records = json.loads(
        (manager.store.directory / "runs" / run["id"] / "preparation.json").read_text()
    )
    assert records[0]["returncode"] == exit_code
    assert records[0]["stdout"] == "environment ready\n"
    assert any(
        "preparation command failed" in text for text in run["report"]["limitations"]
    ) == bool(exit_code)


def test_ci_evidence_selects_exact_head_and_collects_jobs_and_test_summary(repository):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    original_pages, original_request = bot.pages, bot.request

    def pages(endpoint, limitations, max_pages=10):
        if endpoint.endswith("/pipelines"):
            return [
                {"id": 99, "sha": base},
                {
                    "id": 11,
                    "sha": head,
                    "web_url": "https://gitlab.example/pipeline/11",
                },
            ]
        if "/pipelines/11/jobs?" in endpoint:
            return [{"id": 1, "name": "regression", "status": "success"}]
        return original_pages(endpoint, limitations, max_pages)

    def request(endpoint, **kwargs):
        if endpoint.endswith("/pipelines/11"):
            return {"id": 11, "sha": head, "status": "success"}
        if endpoint.endswith("/pipelines/11/test_report_summary"):
            return {
                "total": {"count": 4, "failed": 0},
                "test_suites": [{"name": "regression", "build_ids": [1]}],
            }
        assert "/pipelines/99" not in endpoint
        return original_request(endpoint, **kwargs)

    bot.pages, bot.request = pages, request
    context = collect(bot, 9, 42)
    sources = {s["id"]: s["data"] for s in context["sources"]}
    assert sources["ci"]["id"] == 11
    assert sources["ci-jobs"][0]["name"] == "regression"
    assert sources["ci-tests"]["total"]["count"] == 4
    assert not any("No CI pipeline" in text for text in context["limitations"])


def test_repository_override_scopes_builtin_check(repository):
    repo, _, _ = repository
    (repo / ".gitbard/checks").mkdir()
    (repo / ".gitbard/checks/prompt.md").write_text(
        "---\nid: prompt-label\ntitle: Prompt labels\npaths: ['prompts/**']\n---\nVerify deployed labels.\n"
    )
    (repo / ".gitbard/config.yaml").write_text(
        "version: 1\ncheck_overrides:\n  prompt-label: true\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "scoped override")
    head = git(repo, "rev-parse", "HEAD")
    assert "prompt-label" not in {
        c["id"] for c in load_policy(repo, head, ["calc.py"])["checks"]
    }
    assert "prompt-label" in {
        c["id"] for c in load_policy(repo, head, ["prompts/system.md"])["checks"]
    }


def test_worker_drains_durable_queue_and_prevents_second_worker(repository, tmp_path):
    import threading

    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    manager = ReviewService(
        tmp_path / "state",
        gitlab_factory=lambda *_: bot,
        agent_factory=lambda *_: FakeAgent(),
    )
    queued, _ = manager.store.enqueue(payload())
    finished = threading.Event()
    original = manager.execute

    def execute(run):
        try:
            original(run)
        finally:
            finished.set()

    manager.execute = execute
    competitor = ReviewService(tmp_path / "state")
    try:
        manager.start()
        with pytest.raises(RuntimeError, match="one GitBard application worker"):
            competitor.start()
        assert finished.wait(5), "Worker did not drain the persisted queue"
        assert manager.store.get(queued["id"])["status"] == "completed"
    finally:
        manager.stop()
    assert not manager.thread.is_alive()


def test_snapshot_guard_handles_existing_crlf_mismatch_but_detects_edits(repository):
    repo, _, _ = repository
    env = {"PATH": os.environ.get("PATH", "")}
    (repo / "windows.tsx").write_bytes(b"export const value = 1;\r\n")
    git(repo, "add", "windows.tsx")
    git(repo, "commit", "-qm", "CRLF blob")
    (repo / ".gitattributes").write_text("*.tsx text eol=lf\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-qm", "normalization policy")
    head = git(repo, "rev-parse", "HEAD")
    # The attributes change alone need not invalidate Git's cached worktree
    # stat. Force a recheck without changing bytes or relying on clock timing.
    file_stat = (repo / "windows.tsx").stat()
    os.utime(
        repo / "windows.tsx",
        ns=(file_stat.st_atime_ns, file_stat.st_mtime_ns + 2_000_000_000),
    )
    assert "windows.tsx" in git(repo, "diff", "--name-only", "HEAD")
    snapshot = ReviewService._workspace_snapshot(repo, head, env)
    ReviewService._assert_workspace(repo, head, env, snapshot)
    (repo / "windows.tsx").write_bytes(b"export const value = 2;\r\n")
    with pytest.raises(RuntimeError, match="changed tracked code"):
        ReviewService._assert_workspace(repo, head, env, snapshot)


def test_directory_evidence_requires_tracked_contents(repository):
    repo, base, head = repository
    verification = verified()
    verification.decisions[0].evidence[0].source = "repo:.gitbard"
    assert reconcile(candidate(), verification, evidence(repo, base, head), repo)[
        "findings"
    ]
    (repo / "untracked-directory").mkdir()
    verification.decisions[0].evidence[0].source = "repo:untracked-directory"
    assert not reconcile(candidate(), verification, evidence(repo, base, head), repo)[
        "findings"
    ]
