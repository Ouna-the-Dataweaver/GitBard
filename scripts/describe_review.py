"""Inspect /review without starting a worker, running agents or contacting GitLab."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import dotenv_values

from src.review.config import load_policy
from src.review.inspection import (
    describe_pipeline,
    describe_run,
    render_mermaid,
    render_text,
)
from src.review.security import redact_token, redact_value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("text", "json", "mermaid"), default="text")
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--repo",
        type=Path,
        help="Local target repository; requires --revision and --changed-path",
    )
    source.add_argument("--run", help="Saved run ID, or latest")
    parser.add_argument(
        "--revision", help="Trusted target revision, resolved to a commit SHA"
    )
    parser.add_argument(
        "--changed-path",
        action="append",
        dest="paths",
        help="Repeat for each canonical changed path",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        help="Run storage (default: GITBARD_STATE_DIR or .gitbard-data)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        help="Explicit service env file; existing environment takes precedence",
    )
    args = parser.parse_args(argv)
    if args.repo and (not args.revision or not args.paths):
        parser.error("--repo requires --revision and at least one --changed-path")
    if not args.repo and (args.revision or args.paths):
        parser.error("--revision and --changed-path require --repo")
    if args.state_dir and not args.run:
        parser.error("--state-dir requires --run")
    try:
        env = dict(os.environ)
        file_env = {}
        if args.env_file:
            if not args.env_file.is_file():
                raise ValueError("Environment file does not exist")
            file_env = {
                k: v for k, v in dotenv_values(args.env_file).items() if v is not None
            }
            env = {**file_env, **env}
        if args.run:
            directory = args.state_dir or Path(
                env.get("GITBARD_STATE_DIR") or ROOT / ".gitbard-data"
            )
            document = describe_run(directory, args.run)
        elif args.repo:
            result = subprocess.run(
                [
                    "git",
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    args.revision + "^{commit}",
                ],
                cwd=args.repo,
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode:
                raise ValueError("Cannot resolve target revision to a local commit")
            document = describe_pipeline(
                load_policy(args.repo, result.stdout.strip(), args.paths), env=env
            )
        else:
            document = describe_pipeline(env=env)
        for key, value in [*file_env.items(), *env.items()]:
            if value and (
                key == "GITLAB_PAT"
                or any(
                    word in key.upper()
                    for word in ("TOKEN", "SECRET", "PASSWORD", "API_KEY")
                )
            ):
                document = redact_value(
                    document, lambda text, token=value: redact_token(text, token)
                )
        output = (
            json.dumps(document, indent=2, ensure_ascii=False) + "\n"
            if args.format == "json"
            else render_mermaid(document)
            if args.format == "mermaid"
            else render_text(document)
        )
        print(output, end="")
        return 0
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as exc:
        # Do not echo arbitrary stored content or configuration values on errors.
        print(
            f"Cannot inspect /review ({type(exc).__name__}). Check the paths, revision, configuration and saved artifacts.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
