from __future__ import annotations

import html
import logging
import os
from pathlib import Path
from urllib.parse import quote

from .config import safe_path
from .models import CheckResult, Draft, Verification
from .process import run_process

SEVERITY = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
logger = logging.getLogger(__name__)


def change_walkthrough(changes: list[dict]) -> list[str]:
    """Describe canonical changes without carrying detector conclusions forward."""
    items = []
    for change in changes[:12]:
        path = change.get("new_path") or change.get("old_path")
        if change.get("deleted_file"):
            items.append(f"Deleted {change['old_path']}")
        elif change.get("new_file"):
            items.append(f"Added {path}")
        elif change.get("renamed_file"):
            items.append(f"Renamed {change['old_path']} to {path}")
        else:
            items.append(f"Modified {path}")
    if len(changes) > 12:
        items.append(
            f"{len(changes) - 12} additional changed files; see the pinned MR diff."
        )
    return items


def reconcile(
    draft: Draft, verification: Verification, context: dict, workspace: Path
) -> dict:
    findings = {finding.id: finding for finding in draft.findings}
    if len(findings) != len(draft.findings):
        raise ValueError("Duplicate candidate finding IDs")
    decisions = {decision.finding_id: decision for decision in verification.decisions}
    if len(decisions) != len(verification.decisions) or set(decisions) != set(findings):
        raise ValueError("Verification must decide every candidate exactly once")
    sources = {s["id"] for s in context["sources"]}
    policy_paths = {i["path"] for i in context["policy"]["instructions"]}
    limitations = [
        *context["limitations"],
        *verification.limitations,
    ]
    git_env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    listing = run_process(
        ["git", "ls-files", "-z"],
        cwd=workspace,
        env=git_env,
    )
    if listing.returncode:
        raise ValueError("Cannot validate repository evidence against tracked files")
    tracked = set(listing.stdout.split("\0"))
    changes = context.get("changes", [])
    scoped_changes = [
        change
        for change in changes
        if (change.get("new_path") or change.get("old_path"))
        in context["policy"]["paths"]
    ]
    base_locations = {
        change["old_path"] for change in scoped_changes if not change.get("new_file")
    }
    deleted = {
        change["old_path"] for change in scoped_changes if change.get("deleted_file")
    }
    base_files = None
    base_text = {}

    def tracked_at_base():
        nonlocal base_files
        if base_files is None:
            tree = run_process(
                ["git", "ls-tree", "-r", "-z", context["refs"]["base"]],
                cwd=workspace,
                env=git_env,
            )
            if tree.returncode:
                raise ValueError("Cannot validate evidence at the pinned base revision")
            base_files = {
                entry.partition("\t")[2]
                for entry in tree.stdout.split("\0")
                if " blob " in entry.partition("\t")[0]
            }
        return base_files

    def text_at_base(path):
        path = safe_path(path)
        if path not in tracked_at_base():
            return None
        if path not in base_text:
            result = run_process(
                ["git", "show", f"{context['refs']['base']}:{path}"],
                cwd=workspace,
                env=git_env,
                max_bytes=2_000_000,
            )
            if result.returncode:
                return None
            base_text[path] = result.stdout
        return base_text[path]

    def valid_evidence(items):
        if not items:
            return False
        for item in items:
            if item.source in sources:
                continue
            if item.source.startswith("policy:") and item.source[7:] in policy_paths:
                continue
            if item.source.startswith("repo-base:"):
                try:
                    reference = safe_path(item.source[len("repo-base:") :])
                    prefix = "" if reference == "." else reference.rstrip("/") + "/"
                    if reference in tracked_at_base() or any(
                        name.startswith(prefix) for name in tracked_at_base()
                    ):
                        continue
                except ValueError:
                    pass
            if item.source.startswith("repo:"):
                try:
                    path = (workspace / safe_path(item.source[5:])).resolve()
                    if path.is_relative_to(workspace.resolve()):
                        reference = item.source[5:]
                        if reference in tracked and path.is_file():
                            continue
                        prefix = "" if reference == "." else reference.rstrip("/") + "/"
                        if path.is_dir() and any(
                            name and name.startswith(prefix) for name in tracked
                        ):
                            continue
                except ValueError:
                    pass
            return False
        return True

    accepted, withheld, seen = [], [], set()
    for finding_id, finding in findings.items():
        decision = decisions[finding_id]
        reason = decision.reason
        valid_location = False
        side = finding.side or ("base" if finding.path in deleted else "head")
        try:
            path = (workspace / safe_path(finding.path)).resolve()
            if side == "base" and finding.path in base_locations:
                previous_text = text_at_base(finding.path)
                valid_location = previous_text is not None and finding.line <= len(
                    previous_text.splitlines()
                )
            elif side == "head" and (
                finding.path in context["policy"]["paths"]
                and path.is_relative_to(workspace.resolve())
                and path.is_file()
                and path.stat().st_size <= 2_000_000
            ):
                valid_location = finding.line <= len(
                    path.read_text(errors="replace").splitlines()
                )
        except (ValueError, OSError, RuntimeError):
            pass
        key = (side, finding.path, finding.line, finding.title.casefold())
        if (
            decision.verdict == "ACCEPT"
            and valid_location
            and valid_evidence(finding.evidence)
            and valid_evidence(decision.evidence)
            and key not in seen
        ):
            seen.add(key)
            accepted.append(
                {
                    **finding.model_dump(),
                    "side": side,
                    "revision": context["refs"][side],
                    "verification": decision.model_dump(),
                }
            )
        else:
            if decision.verdict == "ACCEPT":
                reason = (
                    "Withheld: invalid location/evidence reference or duplicate candidate. "
                    + reason
                )
                limitations.append(
                    f"Candidate {finding_id} could not be published: {reason}"
                )
            withheld.append({**decision.model_dump(), "reason": reason})
    accepted.sort(key=lambda f: SEVERITY[f["severity"]])
    cap = context["policy"]["config"]["max_findings"]
    if len(accepted) > cap:
        limitations.append(
            f"Findings capped at {cap}; additional verified candidates are retained in artifacts."
        )
    enabled = {check["id"]: check for check in context["policy"]["checks"]}
    check_results = {}
    duplicate_checks = set()
    unknown_checks = set()
    for check in verification.checks:
        if (
            check.id == "spec-coverage"
            and check.id not in enabled
            and context["policy"].get("review_scope", {}).get("mode") == "without_spec"
        ):
            # The route owns applicability. A model must not reopen the omitted
            # spec check or replace it with a warning about a disabled check.
            continue
        if check.id not in enabled:
            unknown_checks.add(check.id)
        elif check.id in check_results:
            duplicate_checks.add(check.id)
        else:
            check_results[check.id] = check
    # A malformed coverage result must not discard independently verified
    # findings. Never choose an arbitrary duplicate or infer an unknown ID's
    # intended policy check: only the affected coverage remains unverified.
    for check_id in sorted(duplicate_checks):
        check_results[check_id] = CheckResult(
            id=check_id,
            status="UNVERIFIED",
            explanation="Verifier returned multiple results for this check; no single result could be established. Original results are retained in verification.json.",
        )
        limitations.append(
            f"Verifier returned duplicate results for policy check {check_id}; this check remains UNVERIFIED."
        )
        logger.warning("Duplicate verifier policy check id=%s; marking UNVERIFIED", check_id)
    if unknown_checks:
        ids = ", ".join(repr(check_id[:200]) for check_id in sorted(unknown_checks))
        limitations.append(
            f"Verifier returned unknown or disabled policy check IDs ({ids}); these extra results were ignored. Original results are retained in verification.json."
        )
        logger.warning("Ignoring unknown or disabled verifier policy checks ids=%s", ids)
    checks = []
    for check_id, definition in enabled.items():
        result = check_results.get(check_id) or CheckResult(
            id=check_id,
            status="UNVERIFIED",
            explanation="Verifier did not return this check.",
        )
        if result.status in {"PASS", "FAIL"} and not valid_evidence(result.evidence):
            result = CheckResult(
                id=check_id,
                status="UNVERIFIED",
                explanation="Verifier supplied no valid evidence references. "
                + result.explanation,
            )
        checks.append(
            {
                **result.model_dump(),
                "title": definition["title"],
                "severity": definition["severity"],
            }
        )
    visible = accepted[:cap]
    summary = (
        f"{len(visible)} verified code finding{'s' if len(visible) != 1 else ''} in the reviewed scope."
        if visible
        else "No verified code findings in the reviewed scope."
    )
    failed = sum(check["status"] == "FAIL" for check in checks)
    if failed:
        summary += f" {failed} policy check{'s' if failed != 1 else ''} failed."
    return {
        "summary": summary,
        "walkthrough": change_walkthrough(scoped_changes),
        "findings": accepted[:cap],
        "withheld": withheld,
        "checks": checks,
        "limitations": list(dict.fromkeys(limitations)),
        "refs": context["refs"],
        "mr_url": context["mr_url"],
        "project_url": context["project"]["web_url"],
        "sources": [
            {k: s[k] for k in ("id", "url", "kind")} for s in context["sources"]
        ],
        "policy_revision": context["policy"]["revision"],
        "jira": "disabled",
        "superseded": False,
    }


def clean(text: object) -> str:
    # Preserve Markdown, while preventing embedded HTML and accidental user pings.
    return html.escape(str(text), quote=False).replace("@", "@\u200b")


def render(run: dict, report: dict | None = None) -> str:
    marker = f"<!-- gitbard:review:{run['id']} -->"
    lines = [
        marker,
        "## GitBard review",
        "",
        f"**Status:** {clean(run['status'])} · **Run:** `{run['id'][:12]}`",
    ]
    if report:
        lines += [
            f"**Reviewed commit:** `{report['refs']['head']}`",
            "",
            clean(report["summary"]),
        ]
        if report["superseded"]:
            lines += [
                "",
                "**New commits were pushed during this run. This report covers the commit above; request `/review` again for the latest head.**",
            ]
        lines += ["", "### Findings"]
        if not report["findings"]:
            lines.append(
                "No verified code findings in the reviewed scope. Check the policy results and limitations below."
            )
        for finding in report["findings"]:
            revision = finding.get("revision") or report["refs"]["head"]
            url = f"{report['project_url']}/-/blob/{revision}/{quote(finding['path'], safe='/')}#L{finding['line']}"
            side_label = " (base revision)" if finding.get("side") == "base" else ""
            lines += [
                "",
                f"**{finding['severity']} — {clean(finding['title'])}**",
                f"[{clean(finding['path'])}:{finding['line']}]({url}){side_label}",
                clean(finding["explanation"]),
                f"**Suggested fix:** {clean(finding['recommendation'])}",
                "",
                "<details>",
                "<summary>Verification evidence</summary>",
                "",
            ]
            for item in finding["verification"]["evidence"]:
                lines.append(
                    f"- Evidence `{clean(item['source'])}`: {clean(item['detail'])}"
                )
            lines += ["", "</details>"]
        attention = [c for c in report["checks"] if c["status"] == "FAIL"]
        other = [c for c in report["checks"] if c["status"] != "FAIL"]
        lines += [
            "",
            "### Requirements and policy",
        ]

        def render_checks(checks):
            lines.extend(["", "| Check | Status | Priority |", "|---|---|---|"])
            for check in checks:
                lines.append(
                    f"| {clean(check['title']).replace('|', '/')} | {check['status']} | {check['severity']} |"
                )
            for check in checks:
                lines.extend(["", f"**{clean(check['title'])}:** {clean(check['explanation'])}"])
                if check["evidence"]:
                    lines.extend(["", "<details>", "<summary>Check evidence</summary>", ""])
                    for item in check["evidence"]:
                        lines.append(f"- `{clean(item['source'])}`: {clean(item['detail'])}")
                    lines.extend(["", "</details>"])

        if attention:
            render_checks(attention)
        else:
            lines += ["", "No demonstrated policy violations."]
        if other:
            lines += ["", "<details>", "<summary>Other checks and review coverage</summary>"]
            render_checks(other)
            lines += ["", "</details>"]
        if report["limitations"]:
            lines += [
                "",
                "### Coverage and limitations",
                *[f"- {clean(s)}" for s in report["limitations"]],
            ]
        lines += [
            "",
            "<details>",
            "<summary>Change walkthrough and evidence sources</summary>",
            "",
            *[f"- {clean(s)}" for s in report["walkthrough"]],
            "",
        ]
        for source in report["sources"]:
            lines.append(
                f"- [{clean(source['id'])}: {clean(source['kind'])}]({source['url']})"
            )
        lines += [
            f"- Policy revision: `{report['policy_revision']}`",
            "- Jira: disabled (no bot access)",
            "",
            "</details>",
        ]
    if run.get("error"):
        lines += [
            "",
            f"**Run error:** {clean(run['error'])}",
            "No successful review is implied by a failed or interrupted run.",
        ]
    lines += [
        "",
        "<details>",
        "<summary>Review stages</summary>",
        "",
        "| Stage | Status | Outcome |",
        "|---|---|---|",
    ]
    for stage in run.get("stages", []):
        lines.append(
            f"| {clean(stage['name'])} | {clean(stage['status'])} | {clean(stage.get('outcome', '')).replace('|', '/').replace(chr(10), ' ')} |"
        )
    lines += ["", "</details>"]
    body = "\n".join(lines)
    if len(body) > 60_000:
        # Do not silently cut a finding/check or publish broken Markdown.
        raise ValueError(
            "Review report exceeds 60 KB; retained locally, publication requires a smaller report"
        )
    return body
