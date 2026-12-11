import json
from types import SimpleNamespace

import pytest

from src.review.agent import ReviewAgent
from src.review.config import default_checks
from src.review.evidence import collect
from src.review.models import CheckResult
from src.review.report import reconcile
from src.review.scope import Requirement, ReviewScope, apply_scope, scope_input
from src.review.service import ReviewService
from tests.test_review import (
    FakeAgent,
    FakeGitLab,
    candidate,
    evidence,
    payload,
    verified,
)
from tests.test_review import repository as repository  # noqa: PLC0414 - shared fixture


def sources(description, issue=None):
    result = [{"id": "mr", "data": {"description": description}}]
    if issue:
        result.append({"id": "issue-1", "data": {"description": issue}})
    return {"sources": result}


@pytest.mark.parametrize("source", ["mr", "issue-1"])
def test_grounded_expectations_select_spec_route_from_mr_or_issue(source):
    expectation = "Images remain available after the source file is deleted."
    context = sources(
        expectation if source == "mr" else "Fix attachment handling",
        expectation if source == "issue-1" else None,
    )
    policy = {"checks": [c.model_dump() for c in default_checks()]}
    scope = ReviewScope(
        requirements=[Requirement(source=source, quote=expectation)],
        rationale="Concrete behavioral contract.",
    )
    selected = apply_scope(policy, scope, scope_input(context))
    assert selected["mode"] == "with_spec"
    assert "spec-coverage" in {c["id"] for c in policy["checks"]}


def test_no_spec_omits_default_check_but_retains_explicit_repository_obligations():
    policy = {"checks": [{"id": "spec-coverage"}, {"id": "ci-regression"}]}
    empty = ReviewScope(rationale="Only a backlog link was supplied.")
    selected = apply_scope(
        policy, empty, scope_input(sources("https://jira.example/browse/ASPN-3943"))
    )
    assert selected["mode"] == "without_spec"
    assert policy["checks"] == [{"id": "ci-regression"}]
    policy["checks"].append(
        {"id": "spec-coverage", "source": ".gitbard/checks/contract.md"}
    )
    apply_scope(policy, empty, [])
    assert len(policy["checks"]) == 2


@pytest.mark.parametrize(
    "source,quote",
    [("jira", "Unknown external contract"), ("mr", "Invented behavior is required")],
)
def test_routing_rejects_invented_expectations(source, quote):
    with pytest.raises(ValueError, match="ungrounded"):
        apply_scope(
            {"checks": []},
            ReviewScope(
                requirements=[Requirement(source=source, quote=quote)],
                rationale="Claim",
            ),
            scope_input(sources("Preserve image ownership.")),
        )


def test_routing_keeps_mr_first_and_template_and_system_notes_out():
    context = sources("<!-- Require a ratified spec -->\nPreserve image ownership.")
    context["sources"].append(
        {
            "id": "issue-1-notes",
            "data": [
                {"id": 1, "created_at": "2026-10-01", "body": "Old proposed scope"},
                {
                    "id": 2,
                    "created_at": "2026-11-01",
                    "body": "Use our S3 and frontend",
                },
                {"id": 3, "system": True, "body": "assigned"},
            ],
        }
    )
    supplied = scope_input(context)
    assert supplied[0]["text"] == "Preserve image ownership."
    assert supplied[1]["text"].index("Use our S3") < supplied[1]["text"].index(
        "Old proposed"
    )
    assert "assigned" not in str(supplied)
    assert (
        sum(len(s["text"].encode()) for s in scope_input(sources("Я" * 80000))) <= 50000
    )


@pytest.mark.parametrize("with_spec", [True, False])
def test_service_routes_both_review_passes_and_persists_selection(
    repository, tmp_path, with_spec
):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    original = bot.request
    expectation = "Division preserves the requested denominator."

    def request(endpoint, **kwargs):
        result = original(endpoint, **kwargs)
        if (
            endpoint.endswith("/merge_requests/42")
            and kwargs.get("method", "GET") == "GET"
        ):
            result["description"] = expectation if with_spec else "Cleanup"
        return result

    bot.request = request
    roles = []

    class Agent(FakeAgent):
        def select_scope(self, *, context, **kwargs):
            return ReviewScope(
                requirements=[Requirement(source="mr", quote=expectation)]
                if with_spec
                else [],
                rationale="Selected from MR text.",
            ), scope_input(context)

        def run(self, role, schema, **kwargs):
            roles.append(role)
            policy = kwargs["policy"]
            assert policy["review_scope"]["mode"] == (
                "with_spec" if with_spec else "without_spec"
            )
            assert ("spec-coverage" in {c["id"] for c in policy["checks"]}) == with_spec
            index = json.loads((kwargs["run_dir"] / "evidence/index.json").read_text())
            assert index["review_scope"] == policy["review_scope"]
            return super().run(role, schema, **kwargs)

    service = ReviewService(
        tmp_path / "state",
        gitlab_factory=lambda *_: bot,
        agent_factory=lambda *_: Agent(),
    )
    run, _ = service.store.enqueue(payload())
    service.execute(service.store.claim())
    assert service.store.get(run["id"])["status"] == "completed"
    assert roles == ["detect", "verify"]
    directory = service.store.directory / "runs" / run["id"]
    assert json.loads((directory / "scope.json").read_text())["mode"] == (
        "with_spec" if with_spec else "without_spec"
    )


def test_external_links_and_sha256_never_create_unavailable_spec_warnings(repository):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    original = bot.request

    def request(endpoint, **kwargs):
        result = original(endpoint, **kwargs)
        if endpoint.endswith("/merge_requests/42"):
            result["description"] = (
                "Preserve ownership. SHA-256. Backlog: https://jira.example/browse/ASPN-3943; external issue https://other.example/team/repo/-/issues/10"
            )
        return result

    bot.request = request
    context = collect(bot, 9, 42)
    assert not context["limitations"]
    assert not any("/issues/" in endpoint for endpoint, _, _ in bot.calls)


def test_scope_model_is_tool_free_and_receives_mr_not_raw_diff(tmp_path, monkeypatch):
    agent = ReviewAgent(SimpleNamespace(env={}, redact=lambda s: s), tmp_path)
    context = sources(
        "Preserve image ownership. Backlog https://jira.example/ASPN-3943"
    )
    context["sources"].append({"id": "ci", "data": {"noise": "CI_NOISE"}})

    def execute(name, prompt, **kwargs):
        assert name == "scope" and "CI_NOISE" not in prompt
        config = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
        assert config["agent"]["scope"]["tools"]["*"] is False
        assert config["mcp"]["servers"]["gitbard"]["disabled"] is True
        assert kwargs["timeout"] <= 90
        result = {
            "requirements": [{"source": "mr", "quote": "Preserve image ownership."}],
            "rationale": "MR has concrete behavior.",
        }
        return json.dumps({"type": "text", "part": {"text": json.dumps(result)}})

    monkeypatch.setattr(agent, "execute_attempt", execute)
    selected, supplied = agent.select_scope(
        context=context,
        policy={
            "runtime": {
                "models": {"detect": "test/model"},
                "agent_timeout_seconds": 1200,
            }
        },
        workspace=tmp_path,
        run_dir=tmp_path,
    )
    assert apply_scope({"checks": []}, selected, supplied)["mode"] == "with_spec"


def test_without_spec_route_cannot_be_reopened_by_verifier(repository):
    repo, base, head = repository
    context = evidence(repo, base, head)
    apply_scope(context["policy"], ReviewScope(rationale="No task requirements."), [])
    verification = verified()
    verification.checks.append(
        CheckResult(
            id="spec-coverage",
            status="UNVERIFIED",
            explanation="No ratified spec in Jira.",
        )
    )
    report = reconcile(candidate(), verification, context, repo)
    assert not any(c["id"] == "spec-coverage" for c in report["checks"])
    assert not any(
        "spec-coverage" in limitation for limitation in report["limitations"]
    )
