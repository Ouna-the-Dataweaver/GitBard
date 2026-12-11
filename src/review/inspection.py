"""Read-only pipeline descriptions. Never initialize a worker or contact GitLab."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .config import ReviewConfig, default_checks
from .definition import describe_stages
from .settings import effective_settings


def policy_summary(policy: dict) -> dict:
    config = policy["config"]
    return {
        "revision": policy.get("revision"),
        "paths": policy.get("paths"),
        "exclude": config.get("exclude", []),
        "instruction_files": [item["path"] for item in policy.get("instructions", [])],
        "preparation_command_count": len(config.get("preparation_commands", [])),
        "check_overrides": config.get("check_overrides", {}),
    }


def check_summary(checks: list[dict]) -> list[dict]:
    return [
        {
            key: check[key]
            for key in ("id", "title", "severity", "paths", "source")
            if key in check
        }
        for check in checks
    ]


def describe_pipeline(policy: dict | None = None, *, env=None, settings=None) -> dict:
    config = policy["config"] if policy is not None else ReviewConfig().model_dump()
    checks = (
        policy["checks"]
        if policy is not None
        else [c.model_dump() for c in default_checks()]
    )
    return {
        "schema_version": 1,
        "pipeline": "/review",
        "source": "repository" if policy is not None else "defaults",
        "policy_resolved": policy is not None,
        "review_scope": policy.get("review_scope") if policy else None,
        "stages": describe_stages(policy),
        "settings": settings
        if settings is not None
        else effective_settings(config, env),
        "policy": policy_summary(policy) if policy is not None else None,
        "checks": check_summary(checks),
        "notes": [
            "Webhook validation and delivery deduplication precede the durable queue; one worker drains it.",
            "Failure/cancellation stops remaining stages; artifacts are retained and the temporary checkout is removed.",
            "Agents have scoped read-only tools; configured preparation commands are host-owned and bounded. Scope selection is one tool-free call (at most 90 seconds).",
        ]
        + (
            []
            if policy is not None
            else [
                "Repository policy and changed paths are unresolved. Models, budgets and checks shown are defaults for the supplied environment; preparation is conditional.",
            ]
        ),
    }


def _read_json(path: Path):
    if not path.exists():
        return None
    return json.loads(path.read_text())


def describe_run(state_dir: Path, run_id: str) -> dict:
    """Read historical artifacts and SQLite without recovery, migration or writes."""
    if run_id != "latest" and not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("Run must be 'latest' or a full 32-character run ID")
    database = state_dir.resolve() / "runs.sqlite3"
    if not database.is_file():
        raise ValueError(f"No review database at {database}")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        columns = "id, project, iid, status, created_at, stages, report"
        row = (
            conn.execute(
                f"SELECT {columns} FROM runs ORDER BY created_at DESC, id DESC LIMIT 1"
            ).fetchone()
            if run_id == "latest"
            else conn.execute(
                f"SELECT {columns} FROM runs WHERE id=?", (run_id,)
            ).fetchone()
        )
    if row is None:
        raise ValueError(f"Review run not found: {run_id}")
    run = dict(row)
    recorded = json.loads(run.pop("stages"))
    raw_report = run.pop("report")
    report = json.loads(raw_report) if raw_report else None
    directory = database.parent / "runs" / run["id"]
    document = _read_json(directory / "pipeline.json")
    policy = _read_json(directory / "policy.json")
    if policy is None:
        context = _read_json(directory / "context.json")
        policy = context.get("policy") if context else None
    if document is not None:
        if document.get("schema_version") != 1:
            raise ValueError("Unsupported saved pipeline description version")
        # Match stable IDs; the snapshot, rather than today's catalog, defines the graph.
        actual = {s.get("id", s["name"]): s for s in recorded}
        for stage in document["stages"]:
            observed = actual.get(stage["id"]) or actual.get(stage["name"])
            stage["status"] = (
                observed["status"]
                if observed
                else (
                    "pending"
                    if run["status"] in {"queued", "running", "publishing"}
                    else "not reached"
                )
            )
            if observed:
                for key in ("started_at", "finished_at", "outcome"):
                    if key in observed:
                        stage[key] = observed[key]
    else:
        # Older runs did not record full definitions or host settings. Do not
        # retrofit today's stages, infer skipped work, or resolve today's env.
        document = {
            "schema_version": 1,
            "pipeline": "/review",
            "policy_resolved": policy is not None,
            "stages": [
                {"id": f"recorded_{i}", "description": "", "enabled": None, **stage}
                for i, stage in enumerate(recorded)
            ],
            "settings": None,
            "policy": policy_summary(policy) if policy else None,
            "checks": check_summary(policy["checks"]) if policy else [],
            "notes": [
                "Legacy run: only recorded stages are shown. Full stage definition, skipped steps and host settings were not retained; they remain unknown."
            ],
        }
    document["source"] = "saved_run"
    document["run"] = run
    document["observed_agents"] = {}
    for role in ("detect", "verify"):
        metadata = _read_json(directory / f"{role}.metadata.json")
        if metadata is not None:
            document["observed_agents"][role] = {
                key: metadata[key]
                for key in ("model", "step_limit", "validation_seconds", "step_recovery")
                if key in metadata
            }
    if report:
        document["refs"] = report.get("refs")
        document["superseded"] = report.get("superseded")
        results = {c["id"]: c["status"] for c in report.get("checks", [])}
        for check in document["checks"]:
            check["status"] = results.get(check["id"], "not recorded")
    return document


def render_text(document: dict) -> str:
    lines = [f"{document['pipeline']} — {document['source']}"]
    if scope := document.get("review_scope"):
        lines.append(f"Review route: {scope['mode']} — {scope['rationale']}")
    if run := document.get("run"):
        lines.append(
            f"Run {run['id']} · project {run['project']} !{run['iid']} · {run['status']}"
        )
    for index, stage in enumerate(document["stages"], 1):
        status = stage.get("status") or (
            "conditional"
            if stage.get("enabled") is None
            else "enabled"
            if stage["enabled"]
            else "skip"
        )
        lines.append(f"{index:2}. {stage['name']} [{status}]")
        if stage.get("condition"):
            lines.append(f"    when policy.{stage['condition']} is nonempty")
        if stage.get("description"):
            lines.append(f"    {stage['description']}")
        if stage.get("outcome"):
            lines.append(f"    Outcome: {stage['outcome']}")
    lines.append(
        "\nSettings: "
        + (
            json.dumps(document["settings"], indent=2)
            if document.get("settings")
            else "unknown (not retained)"
        )
    )
    if document.get("observed_agents"):
        lines.append(
            "Observed agent settings: "
            + json.dumps(document["observed_agents"], indent=2)
        )
    if document.get("policy"):
        lines.append("Policy: " + json.dumps(document["policy"], indent=2))
    lines.append(
        "\nChecks (resolved policy):"
        if document["policy_resolved"]
        else "\nChecks (defaults; repository policy unresolved):"
    )
    for check in document["checks"]:
        lines.append(
            f"- {check['id']} ({check['severity']})"
            + (f": {check['status']}" if "status" in check else "")
        )
    lines.extend("\nNote: " + note for note in document["notes"])
    return "\n".join(lines) + "\n"


def _mermaid_label(text: str) -> str:
    # Mermaid numeric entities keep labels from becoming diagram syntax or HTML.
    return "".join(c if c.isalnum() or c in " .,:/-_" else f"#{ord(c)};" for c in text)


def render_mermaid(document: dict) -> str:
    lines = ["flowchart TD"]
    if run := document.get("run"):
        heading = f"/review run {run['id'][:12]}: {run['status']}"
    else:
        heading = "/review: " + document["source"]
    lines.append(f'  start["{_mermaid_label(heading)}"]')
    previous = "start"
    for index, stage in enumerate(document["stages"]):
        node = f"s{index}"
        status = stage.get("status") or (
            "skip" if stage.get("enabled") is False else None
        )
        label = stage["name"] + (f" ({status})" if status else "")
        if stage.get("role") and document.get("settings"):
            model = document["settings"].get("models", {}).get(stage["role"])
            if model:
                label += " / " + model
        lines.append(f'  {node}["{_mermaid_label(label)}"]')
        if stage.get("condition"):
            condition = f"c{index}"
            join = f"j{index}"
            lines.extend(
                [
                    f'  {condition}{{"{_mermaid_label(stage["condition"])}?"}}',
                    f"  {previous} --> {condition}",
                    f"  {condition} -->|yes| {node}",
                    f'  {join}((" "))',
                    f"  {condition} -->|no: skip| {join}",
                    f"  {node} --> {join}",
                ]
            )
            previous = join
        else:
            lines.append(f"  {previous} --> {node}")
            previous = node
        if stage.get("enabled") is False or status == "skipped":
            lines.append(f"  class {node} skipped")
        elif status in {"failed", "cancelled", "interrupted"}:
            lines.append(f"  class {node} failed")
        elif status == "completed":
            lines.append(f"  class {node} completed")
    # The final node describes the view, not an invented terminal result.
    ending = (
        "End of recorded stages"
        if document.get("run")
        else "Complete; retain artifacts and remove checkout"
    )
    lines.extend(
        [
            f'  finish["{ending}"]',
            f"  {previous} --> finish",
            "  classDef skipped stroke-dasharray: 5 5",
            "  classDef completed stroke:#39834b,stroke-width:2px",
            "  classDef failed stroke:#b74736,stroke-width:2px",
        ]
    )
    for note in document["notes"]:
        lines.append("%% " + note.replace("\n", " "))
    return "\n".join(lines) + "\n"
