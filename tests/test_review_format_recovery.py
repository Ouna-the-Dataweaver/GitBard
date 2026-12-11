import json
import subprocess
from types import SimpleNamespace

import pytest

from src.review.agent import ReviewAgent
from src.review.format_recovery import atoms, eligible, validate_recovery
from src.review.models import Verification
from src.review.process import Cancelled


def malformed():
    # Same defect as !314: the root checks/limitations object starts inside
    # decisions and the decisions array is never closed.
    return '{"decisions": [{"finding_id": "F1", "verdict": "REJECT", "reason": "Not a bug", "evidence": []}, {"checks": [], "limitations": []}'


def corrected():
    return malformed().replace(', {"checks":', '], "checks":')


def event(content):
    return json.dumps({"type": "text", "part": {"text": content}})


def test_punctuation_recovery_preserves_exact_review_content():
    assert eligible(malformed())
    output = validate_recovery(malformed(), corrected(), Verification)
    assert output.decisions[0].verdict == "REJECT"
    assert output.decisions[0].reason == "Not a bug"
    assert atoms(malformed()) == atoms(corrected())


@pytest.mark.parametrize("content", [
    '{"decisions": [{"finding_id": "F1", "verdict": "APPROVE"}]}',
    'not JSON', '{"reason": "unfinished', '{"reason": "bad\\q"}',
    '{"reason": NaN}', '{"reason": "' + 'a' * 64000 + '"',
])
def test_incomplete_data_and_semantic_errors_are_not_repairable(content):
    assert not eligible(content)


@pytest.mark.parametrize("output", [
    corrected().replace('REJECT', 'ACCEPT'),
    corrected().replace('Not a bug', 'Looks fine'),
    '{"decisions": [], "checks": [], "limitations": []}',
    corrected() + ' trailing prose',
    malformed(),
])
def test_recovery_rejects_changed_values_or_invalid_json(output):
    with pytest.raises(ValueError):
        validate_recovery(malformed(), output, Verification)


def test_recovery_does_not_drop_duplicates_or_unknown_fields():
    for original, repaired in [
        ('{"checks": [], "checks": []', '{"checks": [], "checks": []}'),
        ('{"unknown": "value"', '{"unknown": "value"}'),
    ]:
        assert eligible(original)
        with pytest.raises(ValueError):
            validate_recovery(original, repaired, Verification)


@pytest.mark.parametrize("repair", ["valid", "changed", "timeout", "cancelled", "invalid", "tool"])
def test_adapter_retries_once_without_tools_and_retains_both_attempts(tmp_path, monkeypatch, repair):
    calls = []

    def process(args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            return subprocess.CompletedProcess(args, 0, event(malformed()), "")
        assert len(calls) == 2
        config = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
        assert config["permission"] == {"*": "deny", "skill": "deny"}
        assert config["agent"]["verify-format"]["tools"] == {"*": False, "skill": False}
        assert config["agent"]["verify-format"]["steps"] == 2
        assert 0 < kwargs["timeout"] <= 180
        if repair in {"timeout", "cancelled"}:
            error = TimeoutError("deadline") if repair == "timeout" else Cancelled("cancelled")
            error.stdout = 'partial output'
            error.stderr = 'trace'
            raise error
        output = corrected() if repair == "valid" else corrected().replace('REJECT', 'ACCEPT')
        if repair == "invalid":
            output = malformed()
        trace = event(output)
        if repair == "tool":
            trace = json.dumps({"type": "tool_use", "part": {"tool": "skill"}}) + '\n' + event(corrected())
        return subprocess.CompletedProcess(args, 0, trace, "")

    monkeypatch.setattr("src.review.agent.run_process", process)
    agent = ReviewAgent(SimpleNamespace(env={}, redact=lambda s: s), tmp_path)
    kwargs = dict(workspace=tmp_path, run_dir=tmp_path, policy={"config": {}}, request="/review")
    if repair == "valid":
        result = agent.run("verify", Verification, **kwargs)
        assert result.decisions[0].verdict == "REJECT"
        assert any('formatting-only recovery' in s for s in result.limitations)
        assert json.loads((tmp_path / 'verify.metadata.json').read_text())["format_recovered"]
    else:
        error_type = TimeoutError if repair == "timeout" else Cancelled if repair == "cancelled" else ValueError
        with pytest.raises(error_type):
            agent.run("verify", Verification, **kwargs)
    assert len(calls) == 2
    assert malformed() in json.loads((tmp_path / 'verify.events.jsonl').read_text())["part"]["text"]
    assert (tmp_path / 'verify-format.events.jsonl').exists()
    assert (tmp_path / 'verify.validation.json').exists()


def test_valid_json_with_invalid_verdict_does_not_start_recovery(tmp_path, monkeypatch):
    calls = []

    def process(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, event(corrected().replace('REJECT', 'APPROVE')), "")

    monkeypatch.setattr("src.review.agent.run_process", process)
    agent = ReviewAgent(SimpleNamespace(env={}, redact=lambda s: s), tmp_path)
    with pytest.raises(ValueError):
        agent.run("verify", Verification, workspace=tmp_path, run_dir=tmp_path,
                  policy={"config": {}}, request="/review")
    assert len(calls) == 1
