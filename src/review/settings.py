"""Resolve only non-secret execution settings, shared by runtime and inspection."""

import os
from collections.abc import Mapping

from src.opencode_command import DEFAULT_OPENCODE_MODEL


def step_limit(role: str, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    name, default = (
        ("GITBARD_REVIEW_MAX_STEPS", "50")
        if role == "detect"
        else ("GITBARD_VERIFICATION_MAX_STEPS", "50")
    )
    value = int(env.get(name, default))
    if not 2 <= value <= 60:
        raise ValueError(f"{name} must be between 2 and 60")
    return value


def effective_settings(config: dict, env: Mapping[str, str] | None = None) -> dict:
    env = os.environ if env is None else env
    default = (
        env.get("GITBARD_REVIEW_MODEL")
        or env.get("OPENCODE_MODEL")
        or DEFAULT_OPENCODE_MODEL
    )
    detect = config.get("model") or default
    verify = (
        config.get("verification_model")
        or env.get("GITBARD_VERIFICATION_MODEL")
        or config.get("model")
        or default
    )
    return {
        "models": {"detect": detect, "verify": verify},
        "max_steps": {role: step_limit(role, env) for role in ("detect", "verify")},
        "run_timeout_seconds": int(env.get("GITBARD_RUN_TIMEOUT_SECONDS", "2700")),
        "agent_timeout_seconds": int(env.get("GITBARD_AGENT_TIMEOUT_SECONDS", "1200")),
        "format_repair_timeout_seconds": 180,
        "step_recovery_steps": 10,
        "step_recovery_timeout_seconds": 300,
        "validation_seconds": {
            "detect": 0,
            "verify": 0,
        },
        "preparation_seconds": min(
            config.get("preparation_seconds", 180),
            int(env.get("GITBARD_PREPARATION_MAX_SECONDS", "600")),
        ),
        "max_findings": config.get("max_findings", 8),
    }
