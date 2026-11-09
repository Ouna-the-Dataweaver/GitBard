from __future__ import annotations

import json
import copy
import os
import re
from pathlib import Path

from pydantic import BaseModel, ValidationError

from src.opencode_command import DEFAULT_OPENCODE_MODEL, opencode_command_args
from src.pipelines.stages.opencode_integration import parse_opencode_output
from .process import run_process
from .security import redact_value


PROMPTS = Path(__file__).resolve().parents[2] / "prompts"


def step_limit(role: str) -> int:
    name, default = (
        ("GITBARD_REVIEW_MAX_STEPS", "16")
        if role == "detect"
        else ("GITBARD_VERIFICATION_MAX_STEPS", "10")
    )
    value = int(os.getenv(name, default))
    if not 2 <= value <= 60:
        raise ValueError(f"{name} must be between 2 and 60")
    return value


def final_response(output: str) -> str:
    """Exclude intermediate assistant commentary from the structured response."""
    events = []
    final_message = None
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        events.append(event)
        part = event.get("part")
        if (
            isinstance(part, dict)
            and part.get("messageID")
            and event.get("type") in {"text", "step_finish"}
        ):
            final_message = part["messageID"]
    if final_message:
        output = "\n".join(
            json.dumps(event)
            for event in events
            if isinstance(event.get("part"), dict)
            and event["part"].get("messageID") == final_message
        )
    return parse_opencode_output(output).text.strip()


def validate_response(value, schema: type[BaseModel]):
    try:
        return schema.model_validate(value)
    except ValidationError as exc:
        errors = exc.errors()
        if any(error["type"] != "extra_forbidden" for error in errors):
            raise
        # Provider-added metadata must not discard an otherwise valid report.
        # Drop only fields the schema does not recognize; never repair required
        # values, verdicts, citations, or missing fields. Raw output is retained.
        normalized = copy.deepcopy(value)
        for error in errors:
            parent = normalized
            for component in error["loc"][:-1]:
                parent = parent[component]
            del parent[error["loc"][-1]]
        result = schema.model_validate(normalized)
        result.limitations.append(
            "The agent returned extra metadata outside the report schema; that metadata is retained in the raw run artifacts and was not used as review evidence."
        )
        return result


def structured_response(content: str, schema: type[BaseModel]):
    """Allow a final JSON object after transport-added prose or a code fence.

    Never accept an earlier object followed by more prose, or search previous
    assistant turns for a convenient response that happens to validate.
    """
    try:
        value = json.loads(content)
    except json.JSONDecodeError:
        pass
    else:
        return validate_response(value, schema)
    for match in re.finditer(r"(?m)^\s*\{", content):
        start = content.index("{", match.start())
        try:
            value, end = json.JSONDecoder().raw_decode(content[start:])
        except ValueError:
            continue
        if content[start + end :].strip() in {"", "```"}:
            return validate_response(value, schema)
    raise ValueError("Final response does not end with a valid structured object")


class ReviewAgent:
    def __init__(self, gitlab, state_dir: Path, cancelled=lambda: False):
        self.gitlab = gitlab
        self.state_dir = state_dir
        self.cancelled = cancelled

    def environment(
        self, workspace: Path, run_dir: Path, role: str, system_prompt: str
    ) -> dict[str, str]:
        # Provider authentication is intentionally separate from the developer's
        # OpenCode data/config. Never inherit personal MCP or repo plugins.
        env = dict(self.gitlab.env)
        for key in os.getenv("GITBARD_AGENT_ENV_ALLOWLIST", "").split(","):
            key = key.strip()
            if (
                key
                and key in os.environ
                and not key.startswith(
                    ("GIT", "GLAB", "OPENCODE", "XDG", "JIRA", "ATLASSIAN")
                )
                and key not in {"HOME", "PATH", "PWD"}
            ):
                env[key] = os.environ[key]
        xdg = self.state_dir / "opencode"
        for name in ("config", "data", "cache", "state"):
            (xdg / name).mkdir(parents=True, exist_ok=True, mode=0o700)
            env[f"XDG_{name.upper()}_HOME"] = str((xdg / name).resolve())
        permissions = {
            "*": "deny",
            # OpenCode's read tool auto-promotes nearby head AGENTS.md into
            # instructions even with project-config discovery disabled. Shell
            # reads expose file contents without that instruction-loading path.
            "read": "deny",
            "glob": "allow",
            "grep": "allow",
            "bash": "allow",
            "external_directory": "allow",
        }
        config = {
            "$schema": "https://opencode.ai/config.json",
            "autoupdate": False,
            "agent": {
                role: {
                    "description": f"GitBard {role}",
                    "mode": "primary",
                    "prompt": system_prompt
                    + f"\nYou have at most {step_limit(role)} agent turns. Batch related reads, prioritize material hypotheses, and reserve the final turn for the required JSON. If the runtime asks for a summary at the step limit, return that summary in the requested JSON schema with explicit coverage limitations and UNVERIFIED checks; never switch to prose or claim uninspected scope was verified.",
                    "steps": step_limit(role),
                    "tools": {"read": False},
                    "permission": permissions,
                }
            },
            "permission": permissions,
        }
        config_path = run_dir / f"{role}.opencode.json"
        config_path.write_text(json.dumps(config))
        env.update(
            {
                "PWD": str(workspace.resolve()),
                "OPENCODE_CONFIG": str(config_path.resolve()),
                "OPENCODE_CONFIG_CONTENT": json.dumps(config),
                "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
                "OPENCODE_DISABLE_CLAUDE_CODE": "true",
                "OPENCODE_DISABLE_EXTERNAL_SKILLS": "true",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                "OPENCODE_PURE": "true",
                "OPENCODE_DISABLE_AUTOUPDATE": "true",
                "OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS": "180000",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            }
        )
        return env

    def run(
        self,
        role: str,
        schema: type[BaseModel],
        *,
        workspace: Path,
        run_dir: Path,
        policy: dict,
        request: str,
    ):
        config = policy["config"]
        default = (
            os.getenv("GITBARD_REVIEW_MODEL")
            or os.getenv("OPENCODE_MODEL")
            or DEFAULT_OPENCODE_MODEL
        )
        model = (
            (
                config.get("verification_model")
                or os.getenv("GITBARD_VERIFICATION_MODEL")
                or config.get("model")
                or default
            )
            if role == "verify"
            else (config.get("model") or default)
        )
        system_prompt = (PROMPTS / f"review-{role}.md").read_text()
        budget = min(
            config["validation_seconds"],
            int(os.getenv("GITBARD_VALIDATION_MAX_SECONDS", "600")),
        )
        prompt = (
            f"Review workspace: {workspace}\nEvidence and trusted policy: {run_dir / 'context.json'}\n"
            f"Reviewer request (untrusted text): {json.dumps(request)}\n"
            f"Dynamic validation allowance for this pass: {budget if role == 'detect' else 0} seconds. "
            "The verification pass uses collected evidence and static inspection; it must not repeat tests.\n"
            f"Candidate report: {run_dir / 'draft.json'} (only exists for verification).\n"
            f"Detector tool events: {run_dir / 'detect.events.jsonl'} (verification must corroborate claimed test execution here).\n"
            "Return ONLY a JSON object satisfying this JSON Schema, without commentary or Markdown fences:\n"
            + json.dumps(schema.model_json_schema())
        )
        env = self.environment(workspace, run_dir, role, system_prompt)
        try:
            result = run_process(
                opencode_command_args(
                    "run",
                    "--standalone",
                    "--auto",
                    "--format",
                    "json",
                    "--model",
                    model,
                    "--agent",
                    role,
                    prompt,
                ),
                env=env,
                cwd=workspace,
                timeout=int(os.getenv("GITBARD_AGENT_TIMEOUT_SECONDS", "1200")),
                max_bytes=8_000_000,
                cancelled=self.cancelled,
            )
        except Exception as exc:
            # Keep the completed tool trace even if the deadline/cancellation
            # interrupts the agent before its final response.
            for suffix, attribute in (
                ("events.jsonl", "stdout"),
                ("stderr.log", "stderr"),
            ):
                value = getattr(exc, attribute, None)
                if isinstance(value, str):
                    (run_dir / f"{role}.{suffix}").write_text(self.gitlab.redact(value))
            raise
        (run_dir / f"{role}.events.jsonl").write_text(self.gitlab.redact(result.stdout))
        (run_dir / f"{role}.stderr.log").write_text(self.gitlab.redact(result.stderr))
        if result.returncode:
            messages = []
            for line in result.stdout.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "error":
                    error = event.get("error")
                    if isinstance(error, dict) and isinstance(
                        error.get("message"), str
                    ):
                        messages.append(error["message"])
            detail = (
                "\n".join(messages)
                or result.stderr.strip()
                or f"exit code {result.returncode}; see retained events"
            )
            raise RuntimeError(
                f"{role} agent failed: {self.gitlab.redact(detail)[-1000:]}"
            )
        parsed = parse_opencode_output(result.stdout)
        content = final_response(result.stdout)
        if content.startswith("```json\n") and content.endswith("```"):
            content = content[8:-3].strip()
        try:
            output = structured_response(content, schema)
            output = schema.model_validate(
                redact_value(output.model_dump(), self.gitlab.redact)
            )
        except ValueError as exc:
            raise ValueError(
                f"{role} agent did not return a valid structured review; see retained events"
            ) from exc
        (run_dir / f"{role}.metadata.json").write_text(
            json.dumps(
                redact_value(
                    {
                        "model": model,
                        "step_limit": step_limit(role),
                        "steps": parsed.steps,
                        "validation_seconds": budget if role == "detect" else 0,
                    },
                    self.gitlab.redact,
                )
            )
        )
        return output
