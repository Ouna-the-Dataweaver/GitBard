import json
import subprocess

import pytest

from scripts.describe_review import main
from src.review.agent import ReviewAgent
from src.review.config import load_policy
from src.review.definition import STAGES, StageSequence
from src.review.gitlab import BotGitLab
from src.review.inspection import (
    describe_pipeline,
    describe_run,
    render_mermaid,
    render_text,
)
from src.review.models import Draft
from src.review.service import ReviewService
from src.review.settings import effective_settings
from tests.test_review import FakeAgent, FakeGitLab, git, payload
from tests.test_review import (
    repository as repository,  # noqa: PLC0414 - shared pytest fixture
)


def test_defaults_and_repository_resolution_use_pinned_policy(repository):
    defaults = describe_pipeline(env={})
    assert defaults["policy_resolved"] is False
    assert (
        next(s for s in defaults["stages"] if s["id"] == "prepare")["enabled"] is None
    )
    assert len(defaults["checks"]) == 8
    assert defaults["settings"]["max_steps"] == {"detect": 50, "verify": 50}
    assert defaults["settings"]["step_recovery_steps"] == 10
    repo, base, _ = repository
    # The head disables red-green, but the specified trusted revision does not.
    policy = load_policy(repo, base, ["calc.py"])
    description = describe_pipeline(policy, env={})
    assert description["policy"]["revision"] == base
    assert description["settings"]["max_findings"] == 3
    assert (
        next(s for s in description["stages"] if s["id"] == "prepare")["enabled"]
        is False
    )
    assert "red-green" in {c["id"] for c in description["checks"]}
    assert "skip" in render_text(description)


def test_effective_settings_model_precedence_and_budgets():
    env = {
        "OPENCODE_MODEL": "fallback/model",
        "GITBARD_REVIEW_MODEL": "investigator/model",
        "GITBARD_VERIFICATION_MODEL": "verifier/model",
        "GITBARD_VALIDATION_MAX_SECONDS": "20",
        "GITBARD_PREPARATION_MAX_SECONDS": "10",
        "GITBARD_REVIEW_MAX_STEPS": "7",
    }
    settings = effective_settings(
        {"model": "repository/model", "validation_seconds": 100}, env
    )
    assert settings["models"] == {
        "detect": "repository/model",
        "verify": "verifier/model",
    }
    assert settings["max_steps"]["detect"] == 7
    assert settings["validation_seconds"] == {"detect": 0, "verify": 0}
    assert settings["preparation_seconds"] == 10
    assert (
        effective_settings({"verification_model": "repo/verifier"}, env)["models"][
            "verify"
        ]
        == "repo/verifier"
    )


@pytest.mark.parametrize("prepare", [False, True])
def test_executed_definition_and_saved_settings_match_inspection(
    repository, tmp_path, monkeypatch, prepare
):
    repo, base, head = repository
    if prepare:
        (repo / ".gitbard/config.yaml").write_text(
            json.dumps(
                {
                    "version": 1,
                    "preparation_commands": [["git", "status", "--porcelain"]],
                }
            )
        )
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "trusted preparation")
        base = head = git(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("GITBARD_REVIEW_MODEL", "original/model")
    bot = FakeGitLab(repo, base, head)
    manager = ReviewService(
        tmp_path / "state",
        gitlab_factory=lambda *_: bot,
        agent_factory=lambda *_: FakeAgent(),
    )
    run, _ = manager.store.enqueue(payload())
    manager.execute(manager.store.claim())
    actual = manager.store.get(run["id"])
    assert actual["status"] == "completed"
    assert [s["id"] for s in actual["stages"]] == [s.id for s in STAGES]
    original_row = dict(actual)
    monkeypatch.setenv("GITBARD_REVIEW_MODEL", "new/model")
    description = describe_run(manager.store.directory, "latest")
    assert description["settings"]["models"]["detect"] == "original/model"
    assert description["policy"]["revision"] == base
    statuses = {s["id"]: s["status"] for s in description["stages"]}
    assert statuses["prepare"] == ("completed" if prepare else "skipped")
    assert statuses["reconcile"] == "completed"
    context = json.loads(
        (manager.store.directory / "runs" / run["id"] / "context.json").read_text()
    )
    assert description["settings"] == context["policy"]["runtime"]
    assert manager.store.get(run["id"]) == original_row


def test_early_failure_and_legacy_runs_do_not_invent_execution(
    repository, tmp_path, monkeypatch
):
    repo, base, head = repository
    bot = FakeGitLab(repo, base, head)

    def fail_identity():
        raise RuntimeError("Wrong account")

    bot.verify_identity = fail_identity
    manager = ReviewService(tmp_path / "state", gitlab_factory=lambda *_: bot)
    run, _ = manager.store.enqueue(payload())
    manager.execute(manager.store.claim())
    current = describe_run(manager.store.directory, run["id"])
    assert current["stages"][0]["status"] == "failed"
    assert all(s["status"] == "not reached" for s in current["stages"][1:])
    assert current["policy_resolved"] is False
    assert "models" not in current["settings"]
    directory = manager.store.directory / "runs" / run["id"]
    (directory / "pipeline.json").unlink()
    (directory / "detect.metadata.json").write_text(
        json.dumps({"model": "historical/model", "step_limit": 9})
    )
    monkeypatch.setenv("GITBARD_REVIEW_MODEL", "today/model")
    legacy = describe_run(manager.store.directory, run["id"])
    assert len(legacy["stages"]) == 1
    assert legacy["settings"] is None
    assert legacy["observed_agents"]["detect"]["model"] == "historical/model"
    assert "today/model" not in json.dumps(legacy)


def test_cli_read_only_outputs_and_invalid_arguments(repository, tmp_path, capsys):
    assert main(["--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["pipeline"] == "/review"
    nonexistent = tmp_path / "missing-state"
    assert main(["--run", "latest", "--state-dir", str(nonexistent)]) == 2
    assert not nonexistent.exists()
    capsys.readouterr()
    with pytest.raises(SystemExit):
        main(["--repo", str(tmp_path)])
    capsys.readouterr()
    repo, base, head = repository
    assert (
        main(
            [
                "--repo",
                str(repo),
                "--revision",
                base,
                "--changed-path",
                "calc.py",
                "--format",
                "json",
            ]
        )
        == 0
    )
    document = json.loads(capsys.readouterr().out)
    assert document["policy"]["revision"] == base
    assert "red-green" in {c["id"] for c in document["checks"]}
    assert git(repo, "rev-parse", "HEAD") == head
    assert not git(repo, "status", "--porcelain")
    with pytest.raises(ValueError, match="Run must"):
        describe_run(tmp_path, "../../etc/passwd")


def test_mermaid_has_conditional_branch_and_escapes_labels():
    document = describe_pipeline(env={})
    document["stages"][0]["name"] = 'Bad"] --> injected["<script>\n'
    mermaid = render_mermaid(document)
    assert "-->|yes|" in mermaid and "-->|no: skip|" in mermaid
    assert 'Bad"] --> injected' not in mermaid
    assert "<script>" not in mermaid
    assert "#34;" in mermaid


def test_sequence_refuses_drift_and_omitted_stages():
    sequence = StageSequence()
    with pytest.raises(RuntimeError, match="order"):
        sequence.take("verify")
    sequence.take("identity")
    with pytest.raises(RuntimeError, match="complete"):
        sequence.finish()


def test_cli_environment_is_explicit_and_credentials_are_redacted(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("GITBARD_REVIEW_MODEL", raising=False)
    secret = "synthetic-secret-for-inspection"
    env = tmp_path / ".env"
    env.write_text(f"GITBARD_REVIEW_MODEL={secret}\nGITBARD_GITLAB_TOKEN={secret}\n")
    assert main(["--env-file", str(env), "--format", "json"]) == 0
    output = capsys.readouterr().out
    assert secret not in output
    assert json.loads(output)["settings"]["models"]["detect"] == "[REDACTED]"
    monkeypatch.setenv("GITBARD_REVIEW_MODEL", "environment/model")
    assert main(["--env-file", str(env), "--format", "json"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["settings"]["models"]["detect"]
        == "environment/model"
    )


def test_agent_uses_retained_settings_instead_of_changed_environment(
    tmp_path, monkeypatch
):
    runtime = effective_settings(
        {}, {"GITBARD_REVIEW_MODEL": "retained/model", "GITBARD_REVIEW_MAX_STEPS": "6"}
    )
    monkeypatch.setenv("GITBARD_REVIEW_MODEL", "changed/model")
    monkeypatch.setenv("GITBARD_REVIEW_MAX_STEPS", "20")
    monkeypatch.setenv("GITBARD_AGENT_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example.invalid")
    monkeypatch.setenv("GITBARD_GITLAB_TOKEN", "fixture-secret")
    captured = {}

    def process(args, **kwargs):
        captured.update(args=args, **kwargs)
        return subprocess.CompletedProcess(
            args,
            0,
            json.dumps({"type": "text", "part": {"text": '{"summary":"Done"}'}}),
            "",
        )

    monkeypatch.setattr("src.review.agent.run_process", process)
    agent = ReviewAgent(BotGitLab(tmp_path), tmp_path)
    agent.run(
        "detect",
        Draft,
        workspace=tmp_path,
        run_dir=tmp_path,
        policy={"config": {}, "runtime": runtime},
        request="/review",
    )
    args = captured["args"]
    assert args[args.index("--model") + 1] == "retained/model"
    assert captured["timeout"] == 1200
    configuration = json.loads(captured["env"]["OPENCODE_CONFIG_CONTENT"])
    assert configuration["agent"]["detect"]["steps"] == 6
    assert (
        json.loads((tmp_path / "detect.metadata.json").read_text())["step_limit"] == 6
    )
