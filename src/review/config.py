from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import Field

from .models import StrictModel
from .process import run_process


class Check(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,60}$")
    title: str
    severity: Literal["High", "Medium", "Low"] = "Medium"
    instructions: str = Field(min_length=1, max_length=12000)
    paths: list[str] = Field(default_factory=lambda: ["**"])


def default_checks() -> list[Check]:
    directory = Path(__file__).resolve().parents[2] / "prompts" / "checks"
    checks = []
    for path in sorted(directory.glob("*.md")):
        # Old workers load this file lazily. Leave their prompt intact until
        # deployment; the new runtime explicitly opts into the scoped check.
        if path.name == "spec-coverage.md":
            path = directory.parent / "review-spec-coverage.md"
        checks.append(parse_check(path.read_text(), str(path)))
    return checks


def parse_check(content: str, path: str) -> Check:
    if not content.startswith("---\n") or "\n---\n" not in content[4:]:
        raise ValueError(f"Check requires YAML front matter: {path}")
    front, body = content[4:].split("\n---\n", 1)
    return Check.model_validate(
        {**(yaml.safe_load(front) or {}), "instructions": body.strip()}
    )


class ReviewConfig(StrictModel):
    version: Literal[1] = 1
    exclude: list[str] = Field(
        default_factory=lambda: ["**/node_modules/**", "**/vendor/**"]
    )
    instruction_files: list[str] = Field(default_factory=list, max_length=20)
    model: str | None = None
    verification_model: str | None = None
    max_findings: int = Field(default=8, ge=1, le=8)
    validation_seconds: int = Field(default=180, ge=0, le=600)
    check_overrides: dict[str, bool] = Field(default_factory=dict)
    preparation_commands: list[list[str]] = Field(default_factory=list, max_length=3)
    preparation_seconds: int = Field(default=180, ge=1, le=600)


def safe_path(path: str) -> str:
    value = PurePosixPath(path)
    if not path or value.is_absolute() or ".." in value.parts or "\\" in path:
        raise ValueError(f"Invalid repository path: {path}")
    return str(value)


def matches(path: str, patterns: list[str]) -> bool:
    return any(
        fnmatch.fnmatchcase(path, p)
        or (p.startswith("**/") and fnmatch.fnmatchcase(path, p[3:]))
        for p in patterns
    )


def git_text(
    workspace: Path, sha: str, path: str, *, required: bool = False
) -> str | None:
    path = safe_path(path)
    result = run_process(
        ["git", "show", f"{sha}:{path}"],
        cwd=workspace,
        env={
            "PATH": os.environ.get("PATH", ""),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
        max_bytes=200_000,
    )
    if result.returncode:
        if required:
            raise ValueError(
                f"Configured instruction file is missing at policy revision: {path}"
            )
        return None
    return result.stdout


def load_policy(workspace: Path, sha: str, changed_paths: list[str]) -> dict:
    """Read policy at the pinned target revision, never from the proposed patch."""
    raw = git_text(workspace, sha, ".gitbard/config.yaml")
    config = ReviewConfig.model_validate(yaml.safe_load(raw) if raw is not None else {})
    if any(
        not command or any(not argument for argument in command)
        for command in config.preparation_commands
    ):
        raise ValueError(
            "Preparation commands must contain a program and nonempty arguments"
        )
    paths = [p for p in changed_paths if not matches(p, config.exclude)]
    instruction_paths = {"AGENTS.md", ".gitbard/instructions.md"}
    for path in paths:
        for parent in PurePosixPath(safe_path(path)).parents:
            instruction_paths.add(str(parent / "AGENTS.md"))
    instruction_paths.update(safe_path(p) for p in config.instruction_files)
    instructions = []
    for path in sorted(instruction_paths):
        content = git_text(
            workspace, sha, path, required=path in config.instruction_files
        )
        if content:
            instructions.append(
                {
                    "path": path,
                    "content": content,
                    "scope": str(PurePosixPath(path).parent)
                    if path.endswith("AGENTS.md")
                    else "repository",
                }
            )
    checks = {c.id: c.model_dump() for c in default_checks()}
    listing = run_process(
        ["git", "ls-tree", "-r", "--name-only", sha, "--", ".gitbard/checks"],
        cwd=workspace,
        env={
            "PATH": os.environ.get("PATH", ""),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
    )
    if listing.returncode:
        raise ValueError("Cannot read policy tree")
    custom_ids = set()
    for path in listing.stdout.splitlines():
        if not path.endswith(".md"):
            continue
        content = git_text(workspace, sha, path, required=True)
        check = parse_check(content, path)
        if check.id in custom_ids:
            raise ValueError(f"Duplicate repository check id: {check.id}")
        custom_ids.add(check.id)
        checks.pop(check.id, None)
        if matches_any(paths, check.paths):
            checks[check.id] = {**check.model_dump(), "source": path}
    unknown = set(config.check_overrides) - set(checks) - custom_ids
    if unknown:
        raise ValueError(f"Unknown check overrides: {', '.join(sorted(unknown))}")
    checks = [v for k, v in checks.items() if config.check_overrides.get(k, True)]
    if len(checks) > 30:
        raise ValueError("At most 30 review checks are supported")
    policy = {
        "revision": sha,
        "config": config.model_dump(),
        "instructions": instructions,
        "checks": checks,
        "paths": paths,
    }
    if len(json.dumps(policy)) > 150_000:
        raise ValueError(
            "Repository review instructions exceed 150 KB; scope them more narrowly"
        )
    return policy


def matches_any(paths: list[str], patterns: list[str]) -> bool:
    return any(matches(path, patterns) for path in paths)
