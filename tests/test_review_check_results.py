import json
import logging

import pytest

from src.review.models import CheckResult
from src.review.report import reconcile, render
from src.review.service import ReviewService
from tests.test_review import (
    FakeAgent,
    FakeGitLab,
    candidate,
    evidence,
    payload,
    verified,
)
from tests.test_review import (
    repository as repository,  # noqa: PLC0414 -- shared pytest fixture
)


def result(check_id, status="PASS", explanation="Inspected the pinned MR evidence."):
    return CheckResult(
        id=check_id,
        status=status,
        explanation=explanation,
        evidence=[{"source": "mr", "detail": "Pinned MR evidence."}],
    )


@pytest.mark.parametrize(
    "statuses",
    [
        ("PASS", "PASS"),
        ("PASS", "FAIL"),
        ("FAIL", "PASS"),
        ("FAIL", "FAIL"),
        ("NOT APPLICABLE", "NOT APPLICABLE"),
        ("UNVERIFIED", "PASS"),
    ],
)
def test_duplicate_checks_only_degrade_affected_coverage(repository, caplog, statuses):
    repo, base, head = repository
    context = evidence(repo, base, head)
    verification = verified()
    verification.checks = [
        result("ci-regression"),
        *[result("prompt-label", status) for status in statuses],
    ]
    original = verification.model_dump()
    with caplog.at_level(logging.WARNING):
        report = reconcile(candidate(), verification, context, repo)
    checks = {check["id"]: check for check in report["checks"]}
    assert len(report["findings"]) == 1
    assert checks["prompt-label"]["status"] == "UNVERIFIED"
    assert checks["prompt-label"]["evidence"] == []
    assert checks["ci-regression"]["status"] == "PASS"
    assert checks["red-green"]["status"] == "UNVERIFIED"
    assert len(checks) == len(report["checks"]) == len(context["policy"]["checks"])
    assert any(
        "duplicate" in item and "prompt-label" in item for item in report["limitations"]
    )
    assert "Duplicate verifier policy check id=prompt-label" in caplog.text
    assert verification.model_dump() == original
    body = render({"id": "review", "status": "completed"}, report)
    assert "Division always fails" in body
    assert "**Status:** completed" in body
    assert "UNVERIFIED" in body


def test_unknown_or_disabled_check_does_not_replace_missing_enabled_check(
    repository, caplog
):
    repo, base, head = repository
    context = evidence(repo, base, head)
    context["policy"]["checks"] = [
        c for c in context["policy"]["checks"] if c["id"] != "prompt-label"
    ]
    verification = verified()
    verification.checks = [
        result("ci-regression"),
        result("red-grean"),
        result("prompt-label"),
    ]
    with caplog.at_level(logging.WARNING):
        report = reconcile(candidate(), verification, context, repo)
    checks = {check["id"]: check for check in report["checks"]}
    assert len(report["findings"]) == 1
    assert checks["ci-regression"]["status"] == "PASS"
    assert checks["red-green"]["status"] == "UNVERIFIED"
    assert "prompt-label" not in checks
    assert "red-grean" not in checks
    assert any(
        "unknown or disabled" in item and "red-grean" in item and "prompt-label" in item
        for item in report["limitations"]
    )
    assert "Ignoring unknown or disabled verifier policy checks" in caplog.text


def test_full_review_publishes_findings_despite_malformed_check_ids(
    repository, tmp_path
):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)

    class Agent(FakeAgent):
        def run(self, role, schema, **kwargs):
            value = super().run(role, schema, **kwargs)
            if role == "verify":
                value.checks = [
                    result("ci-regression"),
                    result(
                        "prompt-label", "NOT APPLICABLE", "No managed prompt changed."
                    ),
                    result(
                        "prompt-label",
                        "NOT APPLICABLE",
                        "Duplicate resolved: see the primary entry.",
                    ),
                    result("red-grean"),
                ]
            return value

    service = ReviewService(
        tmp_path / "state",
        gitlab_factory=lambda *_: bot,
        agent_factory=lambda *_: Agent(),
    )
    queued, _ = service.store.enqueue(payload())
    service.execute(service.store.claim())
    run = service.store.get(queued["id"])
    assert run["status"] == "completed"
    assert run["error"] is None
    assert all(stage["status"] in {"completed", "skipped"} for stage in run["stages"])
    assert "**Status:** completed" in bot.notes[0]["body"]
    assert "Division always fails" in bot.notes[0]["body"]
    assert "duplicate results" in bot.notes[0]["body"]
    checks = {check["id"]: check for check in run["report"]["checks"]}
    assert checks["prompt-label"]["status"] == "UNVERIFIED"
    assert checks["ci-regression"]["status"] == "PASS"
    directory = service.store.directory / "runs" / queued["id"]
    retained = json.loads((directory / "verification.json").read_text())
    assert len([c for c in retained["checks"] if c["id"] == "prompt-label"]) == 2
