import base64
import json
import sys

import pytest
from fastapi.testclient import TestClient

import app
from src.review.agent import ReviewAgent
from src.review.config import load_policy
from src.review.gitlab import BotGitLab
from src.review.models import Draft
from src.review.report import reconcile, render
from src.review.security import redact_token
from src.review.service import ReviewService
from tests.test_review import (
    FakeAgent,
    FakeGitLab,
    candidate,
    evidence,
    git,
    payload,
    verified,
)
from tests.test_review import repository as repository


@pytest.mark.parametrize("side", [None, "base"])
def test_deleted_file_finding_keeps_base_location_and_surviving_caller(
    repository, side
):
    repo, _, _ = repository
    (repo / "caller.py").write_text("from calc import divide\n")
    git(repo, "add", "caller.py")
    git(repo, "commit", "-qm", "surviving caller")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "rm", "calc.py")
    git(repo, "commit", "-qm", "delete required module")
    head = git(repo, "rev-parse", "HEAD")
    context = evidence(repo, base, head)
    context["policy"] = load_policy(repo, base, ["calc.py"])
    context["changes"] = [
        {"old_path": "calc.py", "new_path": "calc.py", "deleted_file": True}
    ]
    draft = candidate()
    draft.findings[0].side = side
    draft.findings[0].line = 1
    draft.findings[0].evidence[0].source = "repo-base:calc.py"
    verification = verified()
    verification.checks = []
    verification.decisions[0].evidence[0].source = "repo:caller.py"
    report = reconcile(draft, verification, context, repo)
    assert len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["side"] == "base" and finding["revision"] == base
    body = render({"id": "test", "status": "completed"}, report)
    assert f"/-/blob/{base}/calc.py#L1" in body
    assert "(base revision)" in body
    assert f"/-/blob/{head}/calc.py" not in body
    assert report["walkthrough"] == ["Deleted calc.py"]
    # Explicit head locations, nonexistent base lines, and unrelated base files
    # must not sneak through the deletion support.
    draft.findings[0].side = "head"
    assert not reconcile(draft, verification, context, repo)["findings"]
    draft.findings[0].side = "base"
    draft.findings[0].line = 999
    assert not reconcile(draft, verification, context, repo)["findings"]
    draft.findings[0].path = "AGENTS.md"
    draft.findings[0].line = 1
    assert not reconcile(draft, verification, context, repo)["findings"]
    draft.findings[0].path = "calc.py"
    draft.findings[0].evidence[0].source = "repo-base:missing.py"
    assert not reconcile(draft, verification, context, repo)["findings"]


def test_rename_accepts_old_side_only_for_the_canonical_old_path(repository):
    repo, _, base = repository
    git(repo, "mv", "calc.py", "arithmetic.py")
    git(repo, "commit", "-qm", "rename")
    head = git(repo, "rev-parse", "HEAD")
    context = evidence(repo, base, head)
    context["policy"] = load_policy(repo, base, ["arithmetic.py"])
    context["changes"] = [
        {"old_path": "calc.py", "new_path": "arithmetic.py", "renamed_file": True}
    ]
    draft, verification = candidate(), verified()
    verification.checks = []
    draft.findings[0].side = "base"
    draft.findings[0].evidence[0].source = "repo-base:calc.py"
    verification.decisions[0].evidence[0].source = "repo:arithmetic.py"
    report = reconcile(draft, verification, context, repo)
    assert report["findings"][0]["revision"] == base
    assert report["walkthrough"] == ["Renamed calc.py to arithmetic.py"]


@pytest.mark.parametrize("outcome", ["REJECT", "UNVERIFIED", "invalid_location"])
def test_unverified_narrative_never_survives_reconciliation(repository, outcome):
    repo, base, head = repository
    draft, verification = candidate(), verified()
    poison = "Critical: division is broken and must block merge."
    draft.summary = poison
    draft.walkthrough = [poison]
    draft.limitations = [poison]
    verification.limitations = ["No dynamic reproduction was performed."]
    if outcome == "invalid_location":
        draft.findings[0].line = 999
    else:
        verification.decisions[0].verdict = outcome
        verification.decisions[0].reason = "The claimed failure is not established."
    context = evidence(repo, base, head)
    context["changes"] = [{"old_path": "calc.py", "new_path": "calc.py"}]
    report = reconcile(draft, verification, context, repo)
    assert report["summary"].startswith("No verified code findings")
    assert report["walkthrough"] == ["Modified calc.py"]
    assert poison not in json.dumps(report)
    assert "No dynamic reproduction was performed." in report["limitations"]


def test_bot_token_is_redacted_before_database_and_api_publication(
    repository, tmp_path, monkeypatch
):
    repo, base, head = repository
    token = "synthetic-token-review-regression"
    basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", token)
    monkeypatch.delenv("GITBARD_ADMIN_TOKEN", raising=False)
    bot = FakeGitLab(repo, base, head)
    bot.redact = lambda text: redact_token(text, token)

    class LeakyAgent(FakeAgent):
        def run(self, role, schema, **kwargs):
            result = super().run(role, schema, **kwargs)
            if role == "detect":
                result.findings[0].recommendation += " " + token
            else:
                result.decisions[0].reason += " " + token
                result.limitations = ["Diagnostic " + basic]
            return result

    manager = ReviewService(
        tmp_path / "state",
        gitlab_factory=lambda *_: bot,
        agent_factory=lambda *_: LeakyAgent(),
    )
    run, _ = manager.store.enqueue(payload())
    manager.execute(manager.store.claim())
    final = manager.store.get(run["id"])
    assert final["status"] == "completed" and len(final["report"]["findings"]) == 1
    with manager.store.connect() as conn:
        stored = conn.execute(
            "SELECT report FROM runs WHERE id=?", (run["id"],)
        ).fetchone()[0]
    directory = manager.store.directory / "runs" / run["id"]
    monkeypatch.setattr(app.app.state, "reviews", manager, raising=False)
    client = TestClient(app.app)
    api = client.get("/api/reviews/" + run["id"])
    assert api.status_code == 200
    for value in [
        stored,
        api.text,
        (directory / "report.json").read_text(),
        (directory / "draft.json").read_text(),
        (directory / "verification.json").read_text(),
        bot.notes[0]["body"],
    ]:
        assert token not in value and basic not in value
        assert "[REDACTED]" in value


def test_api_defensively_redacts_historical_reports(tmp_path, monkeypatch):
    token = "synthetic-old-report-token"
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", token)
    monkeypatch.delenv("GITBARD_ADMIN_TOKEN", raising=False)
    manager = ReviewService(tmp_path)
    run, _ = manager.store.enqueue(payload())
    manager.store.update(
        run["id"], report={"summary": token}, stages=[{"outcome": token}]
    )
    directory = tmp_path / "runs" / run["id"]
    directory.mkdir(parents=True)
    (directory / "report.md").write_text(token)
    monkeypatch.setattr(app.app.state, "reviews", manager, raising=False)
    client = TestClient(app.app)
    for endpoint in [
        "/api/reviews",
        f"/api/reviews/{run['id']}",
        f"/api/reviews/{run['id']}/report",
    ]:
        response = client.get(endpoint)
        assert response.status_code == 200 and token not in response.text
        assert "[REDACTED]" in response.text


def test_agent_return_and_tool_metadata_are_sanitized(tmp_path, monkeypatch):
    token = "synthetic-agent-output-token"
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example")
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", token)
    script = tmp_path / "agent.py"
    events = [
        {
            "type": "tool_use",
            "part": {
                "type": "tool",
                "tool": "bash",
                "state": {"status": "completed", "title": token},
            },
        },
        {"type": "text", "part": {"text": json.dumps({"summary": token})}},
    ]
    script.write_text("print(" + repr("\n".join(json.dumps(e) for e in events)) + ")\n")
    monkeypatch.setenv("OPENCODE_COMMAND", f"{sys.executable} {script}")
    result = ReviewAgent(BotGitLab(tmp_path), tmp_path).run(
        "detect",
        Draft,
        workspace=tmp_path,
        run_dir=tmp_path,
        policy={"config": {"validation_seconds": 0}},
        request="/review",
    )
    assert result.summary == "[REDACTED]"
    for suffix in ["metadata.json", "events.jsonl"]:
        assert token not in (tmp_path / f"detect.{suffix}").read_text()
