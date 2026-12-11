"""Small entrypoint and individually readable evidence, alongside the raw context."""

import json
from pathlib import Path

CI_SOURCES = {"pipelines", "ci", "ci-jobs", "ci-tests"}
CI_FIELDS = (
    "id", "iid", "project_id", "name", "stage", "status", "sha", "ref",
    "source", "web_url", "allow_failure", "failure_reason", "coverage",
    "created_at", "started_at", "finished_at", "duration", "queued_duration",
    "yaml_errors", "artifacts", "artifacts_file",
)


def compact_ci(value):
    if isinstance(value, list):
        return [compact_ci(item) for item in value]
    if isinstance(value, dict):
        return {key: value[key] for key in CI_FIELDS if key in value}
    return value


def write_evidence_packet(directory: Path, context: dict) -> None:
    """Context is already redacted by the service; never truncate evidence text.

    Numbered filenames avoid treating repository paths or external IDs as paths
    on the host. Raw API metadata remains available in context.json.
    """
    packet = directory / "evidence"
    packet.mkdir(mode=0o700, exist_ok=True)

    def write(name, value):
        encoded = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        (packet / name).write_text(encoded)
        return {"file": f"evidence/{name}", "bytes": len(encoded.encode())}

    sources = []
    for number, source in enumerate(context["sources"]):
        normalized = dict(source)
        if source["id"] in CI_SOURCES - {"ci-tests"}:
            normalized["data"] = compact_ci(source.get("data"))
        sources.append({
            **{key: source[key] for key in ("id", "kind", "url")},
            **write(f"source-{number:03}.json", normalized),
            "usage": "Only when a finding or changed CI/test wiring requires it; GitLab owns merge checks."
            if source["id"] in CI_SOURCES else "Read directly before drawing conclusions from this source.",
        })

    changes = []
    for number, change in enumerate(context["changes"]):
        changes.append({
            **{key: value for key, value in change.items() if key != "diff"},
            **write(f"change-{number:03}.json", change),
        })

    policy = context["policy"]
    instructions = []
    for number, instruction in enumerate(policy["instructions"]):
        instructions.append({
            **{key: value for key, value in instruction.items() if key != "content"},
            **write(f"instruction-{number:03}.json", instruction),
        })
    write("index.json", {
        "refs": context["refs"],
        "review_scope": policy.get("review_scope"),
        "mr_url": context["mr_url"],
        "limitations": context["limitations"],
        "ci_collection_notes": context.get("ci_limitations", []),
        "reference_collection_notes": context.get("reference_collection_notes", []),
        "sources": sources,
        "changes": changes,
        "policy": {
            "revision": policy["revision"],
            "paths": policy["paths"],
            "instructions": instructions,
            "checks": policy["checks"],
        },
        "reading_guide": [
            "File paths are relative to the run directory, not the workspace.",
            "Read the MR expectations and review_scope first, then applicable pinned instructions and relevant collected GitLab issues/comments. External links are out of scope.",
            "Open individual source/change files. For large files use targeted JSON fields or line ranges, not whole-context dumps.",
            "Source JSON wraps the API body under data: issue text is .data.description, MR text is .data.description, and discussion entries are under .data. Instructions use .content; changes use .diff. If a selector returns empty, inspect the object's keys before concluding evidence is absent.",
            "Source bodies and diffs are not shortened by this packet. Collector limitations above identify known collection gaps.",
            "A truncated tool response is a read limitation: reread the indexed file in smaller pieces before claiming evidence is unavailable.",
            "CI metadata is normalized; full API metadata is retained in context.json. Missing CI data alone is not a review limitation or policy failure.",
            "Cite source IDs, repo:/repo-base: paths or policy: paths, not packet filenames. Only cite material actually inspected in this pass.",
        ],
    })
