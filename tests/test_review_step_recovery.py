import json
import subprocess
from types import SimpleNamespace

import pytest

from src.review.agent import ReviewAgent, turn_usage
from src.review.models import Draft, Verification
from src.review.process import Cancelled
from src.review.settings import effective_settings


def stream(content, turns=50, session="ses_fixture", prefix="initial"):
    events = [
        {
            "type": "step_start",
            "sessionID": session,
            "part": {"messageID": f"{prefix}-{i}"},
        }
        for i in range(turns)
    ]
    events.append(
        {
            "type": "text",
            "sessionID": session,
            "part": {"messageID": f"{prefix}-{turns - 1}", "text": content},
        }
    )
    return "\n".join(json.dumps(e) for e in events)


def run_agent(tmp_path, role="verify", **kwargs):
    agent = ReviewAgent(
        SimpleNamespace(
            env={}, redact=lambda s: s.replace("secret-token", "[REDACTED]")
        ),
        tmp_path,
        cancelled=kwargs.pop("cancelled", lambda: False),
    )
    return agent.run(
        role,
        Draft if role == "detect" else Verification,
        workspace=tmp_path,
        run_dir=tmp_path,
        policy={"config": {}, "runtime": effective_settings({}, {})},
        request="/review",
        **kwargs,
    )


@pytest.mark.parametrize("role", ["detect", "verify"])
@pytest.mark.parametrize("initial_valid", [True, False])
def test_cap_resumes_same_session_once_and_keeps_both_traces(
    tmp_path, monkeypatch, role, initial_valid
):
    calls = []
    initial = {
        "summary": "Partial",
        "checks": [
            {"id": "docs", "status": "UNVERIFIED", "explanation": "Not inspected"}
        ],
    }
    complete = {
        "summary": "Done",
        "checks": [
            {
                "id": "docs",
                "status": "PASS",
                "explanation": "Inspected",
                "evidence": [
                    {
                        "source": "repo:README.md",
                        "detail": "Lines 1-4 match implementation",
                    }
                ],
            }
        ],
    }
    if role == "verify":
        initial.pop("summary")
        complete.pop("summary")

    def process(args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            assert (
                json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])["agent"][role][
                    "steps"
                ]
                == 50
            )
            content = (
                json.dumps(initial)
                if initial_valid
                else "Turn limit reached; inspection unfinished."
            )
            return subprocess.CompletedProcess(
                args, 0, stream(content), "initial secret-token"
            )
        assert len(calls) == 2
        assert args[args.index("--session") + 1] == "ses_fixture"
        config = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
        agent = config["agent"][f"{role}-recovery"]
        assert agent["steps"] == 10
        assert agent["tools"]["*"] is False
        assert agent["tools"]["gitbard_*"] is True
        assert "Dynamic validation allowance is now 0 seconds" in agent["prompt"]
        assert "complete replacement JSON" in agent["prompt"]
        assert 0 < kwargs["timeout"] <= 300
        # Exhausting recovery itself must not initiate another continuation.
        return subprocess.CompletedProcess(
            args,
            0,
            stream(json.dumps(complete), 10, prefix="recovery"),
            "recovery secret-token",
        )

    monkeypatch.setattr("src.review.agent.run_process", process)
    result = run_agent(tmp_path, role)
    assert result.checks[0].status == "PASS"
    assert len(calls) == 2
    assert "one recovery continuation" in " ".join(result.limitations)
    metadata = json.loads((tmp_path / f"{role}.metadata.json").read_text())
    assert metadata["step_recovery"]["initial_turns"] == 50
    assert metadata["step_recovery"]["recovery_turns"] == 10
    assert turn_usage((tmp_path / f"{role}.events.jsonl").read_text())[0] == 60
    assert (tmp_path / f"{role}-initial.events.jsonl").exists()
    for p in tmp_path.glob("*.log"):
        assert "secret-token" not in p.read_text()


@pytest.mark.parametrize("content", ["{}", '{"limitations":["step limit reached"]}'])
def test_finishing_before_cap_does_not_retry_even_if_model_claims_limit(
    tmp_path, monkeypatch, content
):
    calls = []

    def process(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stream(content, 3), "")

    monkeypatch.setattr("src.review.agent.run_process", process)
    run_agent(tmp_path)
    assert len(calls) == 1
    assert not (tmp_path / "verify-recovery.json").exists()


@pytest.mark.parametrize("recovered", ["not JSON", "{}"])
def test_invalid_or_incomplete_recovery_retains_valid_initial_result(
    tmp_path, monkeypatch, recovered
):
    initial = {
        "decisions": [
            {
                "finding_id": "F1",
                "verdict": "UNVERIFIED",
                "reason": "Pending inspection",
            }
        ],
        "limitations": [f"Gap {i}" for i in range(20)],
    }
    outputs = iter(
        [stream(json.dumps(initial)), stream(recovered, 10, prefix="recovery")]
    )
    monkeypatch.setattr(
        "src.review.agent.run_process",
        lambda args, **kw: subprocess.CompletedProcess(args, 0, next(outputs), ""),
    )
    result = run_agent(tmp_path)
    assert result.decisions[0].verdict == "UNVERIFIED"
    assert all(f"Gap {i}" in " ".join(result.limitations) for i in range(20))
    assert "initial partial result is retained" in " ".join(result.limitations)


@pytest.mark.parametrize("reason", ["missing session", "deadline", "ambiguous session"])
def test_recovery_skips_without_session_or_remaining_time(
    tmp_path, monkeypatch, reason
):
    trace = stream("{}", session=None if reason == "missing session" else "ses_fixture")
    if reason == "ambiguous session":
        trace += "\n" + json.dumps(
            {"type": "text", "sessionID": "ses_other", "part": {"text": ""}}
        )
    if reason == "deadline":
        times = iter([0, 1201])
        monkeypatch.setattr("src.review.agent.time.monotonic", lambda: next(times))
    calls = []

    def process(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, trace, "")

    monkeypatch.setattr("src.review.agent.run_process", process)
    result = run_agent(tmp_path)
    assert len(calls) == 1
    assert "recovery was skipped" in " ".join(result.limitations)


@pytest.mark.parametrize("failure", ["timeout", "cancel", "provider", "invalid"])
def test_failed_recovery_is_bounded_and_retains_partial_artifacts(
    tmp_path, monkeypatch, failure
):
    calls = []
    cancelled = lambda: False

    def process(args, **kwargs):
        calls.append(args)
        assert kwargs["cancelled"] is cancelled
        if len(calls) == 1:
            return subprocess.CompletedProcess(args, 0, stream("Unfinished"), "")
        assert len(calls) == 2
        if failure in {"timeout", "cancel"}:
            error = (
                TimeoutError("deadline")
                if failure == "timeout"
                else Cancelled("cancelled")
            )
            error.stdout = stream("partial secret-token", 1, prefix="recovery")
            error.stderr = "partial stderr"
            raise error
        if failure == "provider":
            return subprocess.CompletedProcess(
                args, 1, "", "provider unavailable secret-token"
            )
        return subprocess.CompletedProcess(
            args, 0, stream("still not JSON", 10, prefix="recovery"), ""
        )

    monkeypatch.setattr("src.review.agent.run_process", process)
    error = {
        "timeout": TimeoutError,
        "cancel": Cancelled,
        "provider": RuntimeError,
        "invalid": ValueError,
    }[failure]
    with pytest.raises(error):
        run_agent(tmp_path, cancelled=cancelled)
    assert len(calls) == 2
    assert (tmp_path / "verify-initial.events.jsonl").exists()
    assert (tmp_path / "verify-recovery.events.jsonl").exists()
    for p in tmp_path.glob("*.json*"):
        assert "secret-token" not in p.read_text()


def test_recovery_uses_only_remaining_deadline(tmp_path, monkeypatch):
    times = iter([0, 1190])
    monkeypatch.setattr("src.review.agent.time.monotonic", lambda: next(times))
    calls = []

    def process(args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return subprocess.CompletedProcess(args, 0, stream("{}"), "")
        assert kwargs["timeout"] == 10
        return subprocess.CompletedProcess(
            args, 0, stream("{}", 1, prefix="recovery"), ""
        )

    monkeypatch.setattr("src.review.agent.run_process", process)
    run_agent(tmp_path)
    assert len(calls) == 2


def test_turn_count_deduplicates_runtime_events_and_ignores_tool_counts():
    trace = stream("{}", 2)
    assert turn_usage(trace + "\n" + trace + '\n{"type":"tool_use"}\nnull\nnoise') == (
        2,
        "ses_fixture",
    )
