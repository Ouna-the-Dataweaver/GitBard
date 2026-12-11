import json
import subprocess

import pytest

from src.review.agent import ReviewAgent
from src.review.evidence import collect
from src.review.evidence_packet import write_evidence_packet
from src.review.models import Draft, Verification
from src.review.report import reconcile, render
from src.review.service import ReviewService
from tests.test_review import (
    FakeAgent, FakeGitLab, candidate, evidence, payload, verified,
    repository as repository,
)


def read(directory, entry):
    return json.loads((directory / entry["file"]).read_text())


def test_packet_keeps_full_issue_diff_and_policy_but_compacts_ci(tmp_path):
    description = "Начало\n" + "body\n" * 15000 + "final acceptance case"
    context = {
        "refs": {"head": "a" * 40}, "mr_url": "https://gitlab.test/mr/1",
        "limitations": ["One actual collection gap"],
        "ci_limitations": ["Test report unavailable"],
        "sources": [
            {"id": "issue-1", "kind": "specification", "url": "issue/1",
             "data": {"description": description}},
            {"id": "ci-jobs", "kind": "jobs", "url": "pipeline/1", "data": [
                {"id": 42, "name": "test", "status": "failed", "allow_failure": False,
                 "failure_reason": "script_failure", "runner": {"metadata": "noise" * 20000},
                 "user": {"bio": "noise"}, "commit": {"message": "noise"}},
            ]},
            {"id": "ci-tests", "kind": "tests", "url": "pipeline/1",
             "data": {"total": {"count": 5}, "test_suites": [{"name": "unit"}]}},
        ],
        "changes": [{"new_path": "../../odd/name.py", "old_path": "before.py",
                     "diff": "+ a\n" * 2000, "too_large": False}],
        "policy": {"revision": "b" * 40, "paths": ["example.py"], "checks": [],
                   "instructions": [{"path": "AGENTS.md", "scope": ".", "content": "Pinned rule"}]},
    }
    raw = json.dumps(context)
    (tmp_path / "context.json").write_text(raw)
    write_evidence_packet(tmp_path, context)
    index = json.loads((tmp_path / "evidence/index.json").read_text())
    assert read(tmp_path, index["sources"][0])["data"]["description"] == description
    jobs = read(tmp_path, index["sources"][1])["data"]
    assert jobs == [{"id": 42, "name": "test", "status": "failed",
                     "allow_failure": False, "failure_reason": "script_failure"}]
    assert read(tmp_path, index["sources"][2])["data"] == context["sources"][2]["data"]
    assert read(tmp_path, index["changes"][0]) == context["changes"][0]
    assert read(tmp_path, index["policy"]["instructions"][0])["content"] == "Pinned rule"
    assert index["limitations"] == ["One actual collection gap"]
    assert index["ci_collection_notes"] == ["Test report unavailable"]
    assert len((tmp_path / "evidence/index.json").read_bytes()) < 6000
    assert (tmp_path / "context.json").read_text() == raw


@pytest.mark.parametrize("mode", ["missing", "error", "truncated"])
def test_optional_ci_failures_do_not_become_review_limitations(repository, mode):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    original = bot.pages

    def pages(endpoint, limitations, max_pages=10):
        if endpoint.endswith("/pipelines"):
            if mode == "error":
                raise RuntimeError("CI unavailable")
            if mode == "truncated":
                limitations.append("CI pagination cap reached")
            return []
        return original(endpoint, limitations, max_pages)

    bot.pages = pages
    context = collect(bot, 9, 42)
    assert context["ci_limitations"]
    assert not any("CI" in item for item in context["limitations"])


def test_service_provides_redacted_packet_before_both_passes(repository, tmp_path):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)
    bot.redact = lambda text: text.replace("sensitive-text", "[REDACTED]")
    original = bot.request

    def request(endpoint, **kwargs):
        result = original(endpoint, **kwargs)
        if endpoint.endswith("/merge_requests/42"):
            result["description"] = "sensitive-text"
        return result

    bot.request = request
    roles = []

    class Agent(FakeAgent):
        def run(self, role, schema, **kwargs):
            roles.append(role)
            directory = kwargs["run_dir"]
            index = json.loads((directory / "evidence/index.json").read_text())
            mr = next(s for s in index["sources"] if s["id"] == "mr")
            assert read(directory, mr)["data"]["description"] == "[REDACTED]"
            assert index["policy"]["revision"] == base
            assert read(directory, index["changes"][0])["diff"]
            (directory / f"{role}.metadata.json").write_text(json.dumps({
                "model": "test/model", "step_recovery": {"notice": f"{role} recovery was required"},
            }))
            return super().run(role, schema, **kwargs)

    service = ReviewService(tmp_path / "state", gitlab_factory=lambda *_: bot,
                            agent_factory=lambda *_: Agent())
    queued, _ = service.store.enqueue(payload())
    service.execute(service.store.claim())
    assert service.store.get(queued["id"])["status"] == "completed"
    assert roles == ["detect", "verify"]
    report = service.store.get(queued["id"])["report"]
    assert "detect recovery was required" in report["limitations"]
    assert "verify recovery was required" in report["limitations"]
    assert "detect recovery was required" in bot.notes[0]["body"]


def test_agent_receives_unambiguous_pass_specific_instructions(tmp_path, monkeypatch):
    from types import SimpleNamespace

    prompts = []

    def run(args, **kwargs):
        prompts.append(args[-1])
        value = {"summary": "Inspected"} if len(prompts) == 1 else {"decisions": []}
        return subprocess.CompletedProcess(args, 0, json.dumps({
            "type": "text", "part": {"text": json.dumps(value)},
        }), "")

    monkeypatch.setattr("src.review.agent.run_process", run)
    agent = ReviewAgent(SimpleNamespace(env={}, redact=lambda s: s), tmp_path)
    for role, schema in (("detect", Draft), ("verify", Verification)):
        agent.run(role, schema, workspace=tmp_path, run_dir=tmp_path,
                  policy={"config": {"validation_seconds": 42}}, request="/review")
    assert "DETECTION pass" in prompts[0] and "no shell or dynamic validation tool" in prompts[0]
    assert "VERIFICATION pass" not in prompts[0]
    assert "detect.events.jsonl" not in prompts[0]
    assert "VERIFICATION pass" in prompts[1] and "0 seconds" in prompts[1]
    assert "detect.events.jsonl" in prompts[1] and "draft.json" in prompts[1]
    assert all("evidence/index.json" in p for p in prompts)


def test_report_keeps_unresolved_checks_in_coverage_details(repository):
    repo, base, head = repository
    report = reconcile(candidate(), verified(), evidence(repo, base, head), repo)
    report["checks"] = [
        {"id": "custom", "title": "Concrete violation", "status": "FAIL",
         "severity": "High", "explanation": "A required path divides by zero.", "evidence": []},
        {"id": "red-green", "title": "Baseline", "status": "NOT APPLICABLE",
         "severity": "High", "explanation": "No explicit baseline policy.", "evidence": []},
        {"id": "ci-regression", "title": "Behavioral coverage", "status": "UNVERIFIED",
         "severity": "High", "explanation": "Failure-path assertions not inspected.",
         "evidence": [{"source": "repo:calc.py", "detail": "Inspection note"}]},
    ]
    body = render({"id": "abc", "status": "completed", "stages": []}, report)
    collapsed = body.index("<summary>Other checks and review coverage</summary>")
    assert "remain unverified" not in report["summary"]
    assert body.index("A required path divides by zero.") < collapsed
    assert body.index("Failure-path assertions not inspected.") > collapsed
    assert body.index("No explicit baseline policy.") > collapsed
    assert "Verification evidence</summary>" in body
    assert "Every call evaluates a / 0." in body
    assert body.count("<details>") == body.count("</details>")
