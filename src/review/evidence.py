from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .gitlab import BotGitLab, project_key
from .process import Cancelled

SHA = re.compile(r"^[a-f0-9]{40,64}$")


def collect(gitlab: BotGitLab, project_id: int, iid: int) -> dict:
    root = f"projects/{project_id}"
    mr_root = f"{root}/merge_requests/{iid}"
    project = gitlab.request(root)
    mr = gitlab.request(mr_root)
    head = mr.get("sha") or (mr.get("diff_refs") or {}).get("head_sha")
    if not head or not SHA.fullmatch(head):
        raise ValueError("GitLab has not provided a reviewable head revision")
    limitations: list[str] = []
    ci_limitations: list[str] = []
    reference_notes: list[str] = []
    versions = gitlab.pages(f"{mr_root}/versions", limitations)
    version = next((v for v in versions if v.get("head_commit_sha") == head), None)
    if not version:
        raise ValueError(
            "No canonical MR diff version matches the selected head; retry after GitLab prepares it"
        )
    diff = gitlab.request(f"{mr_root}/versions/{version['id']}")
    refs = {
        key: diff.get(field)
        for key, field in [
            ("head", "head_commit_sha"),
            ("base", "base_commit_sha"),
            ("start", "start_commit_sha"),
        ]
    }
    if refs["head"] != head or not all(
        isinstance(v, str) and SHA.fullmatch(v) for v in refs.values()
    ):
        raise ValueError("Inconsistent canonical diff revisions")
    changes = diff.get("diffs") or []
    if diff.get("overflow") or diff.get("state") in {"overflow", "without_files"}:
        limitations.append(
            "GitLab did not return the full canonical diff; review coverage is incomplete."
        )
    sources = [
        {
            "id": "mr",
            "url": mr["web_url"],
            "kind": "merge_request",
            "data": {
                k: mr.get(k)
                for k in (
                    "title",
                    "description",
                    "state",
                    "source_branch",
                    "target_branch",
                    "labels",
                )
            },
        }
    ]

    def optional(endpoint, source_id, kind, *, pages=False, url=None, ci=False, reference=False):
        notes = reference_notes if reference else ci_limitations if ci else limitations
        try:
            data = (
                gitlab.pages(endpoint, notes)
                if pages
                else gitlab.request(endpoint)
            )
            sources.append(
                {
                    "id": source_id,
                    "url": url or mr["web_url"],
                    "kind": kind,
                    "data": data,
                }
            )
            return data
        except Cancelled:
            raise
        except (RuntimeError, ValueError, TimeoutError) as exc:
            notes.append(
                f"Could not collect {kind}: {gitlab.redact(str(exc))[:500]}"
            )
            return None

    notes = optional(f"{mr_root}/notes", "discussion", "discussion", pages=True) or []
    # Keep discussion evidence, not the bot's own evolving reports or GitLab system notes.
    for source in sources:
        if source["id"] == "discussion":
            source["data"] = [
                {
                    k: n.get(k)
                    for k in ("id", "body", "created_at", "updated_at", "author")
                }
                for n in notes
                if not n.get("system")
                and (n.get("author") or {}).get("username") != gitlab.username
            ]
    optional(f"{mr_root}/commits", "commits", "commits", pages=True)
    linked = (
        optional(
            f"{mr_root}/closes_issues",
            "linked-issues",
            "linked issue references",
            pages=True,
            reference=True,
        )
        or []
    )
    issue_refs = {
        (str(i.get("project_id") or project_id), int(i["iid"]))
        for i in linked
        if i.get("iid")
    }
    text = "\n".join(
        [
            str(mr.get("title") or ""),
            str(mr.get("description") or ""),
            *(
                str(n.get("body") or "")
                for n in notes
                if not n.get("system")
                and (n.get("author") or {}).get("username") != gitlab.username
            ),
        ]
    )
    for match in re.finditer(
        r"(?<![\w/])(?:(?P<project>[\w.-]+(?:/[\w.-]+)+))?#(?P<iid>\d+)\b", text
    ):
        issue_refs.add(
            (match.group("project") or str(project_id), int(match.group("iid")))
        )
    for url in re.findall(r"https://[^\s<>\])]+", text):
        parsed = urlsplit(url)
        match = re.fullmatch(r"/(.+)/-/(?:issues|work_items)/(\d+)", parsed.path)
        if parsed.netloc == gitlab.host and match:
            issue_refs.add((match[1], int(match[2])))
    if len(issue_refs) > 15:
        reference_notes.append("Linked issue collection capped at 15 issues.")
    for index, (issue_project, issue_iid) in enumerate(sorted(issue_refs)[:15], 1):
        endpoint = f"projects/{project_key(issue_project)}/issues/{issue_iid}"
        issue = optional(endpoint, f"issue-{index}", "linked issue", reference=True)
        if issue:
            sources[-1]["url"] = issue.get("web_url", mr["web_url"])
            optional(
                f"{endpoint}/notes",
                f"issue-{index}-notes",
                "linked issue discussion",
                pages=True,
                url=issue.get("web_url"),
                reference=True,
            )
    pipelines = (
        optional(f"{mr_root}/pipelines", "pipelines", "MR pipelines", pages=True, ci=True) or []
    )
    matching = sorted(
        [p for p in pipelines if p.get("sha") == head],
        key=lambda p: p["id"],
        reverse=True,
    )
    if matching:
        pipeline = matching[0]
        pipeline_root = f"projects/{pipeline.get('project_id') or project_id}/pipelines/{pipeline['id']}"
        optional(pipeline_root, "ci", "head CI pipeline", url=pipeline.get("web_url"), ci=True)
        optional(
            f"{pipeline_root}/jobs?include_retried=false",
            "ci-jobs",
            "head CI jobs",
            pages=True,
            url=pipeline.get("web_url"),
            ci=True,
        )
        optional(
            f"{pipeline_root}/test_report_summary",
            "ci-tests",
            "head CI test report",
            url=pipeline.get("web_url"),
            ci=True,
        )
    else:
        ci_limitations.append(
            "No CI pipeline was found for the exact reviewed head SHA; green CI on another revision is not evidence."
        )
    for change in changes:
        if change.get("too_large") or change.get("collapsed"):
            limitations.append(
                f"Canonical diff unavailable or collapsed: {change.get('new_path') or change.get('old_path')}"
            )
    return {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "project": project,
        "iid": iid,
        "mr_url": mr["web_url"],
        "refs": refs,
        "diff_version": version["id"],
        "changes": changes,
        "sources": sources,
        "limitations": limitations,
        "ci_limitations": ci_limitations,
        "reference_collection_notes": reference_notes,
        "jira": "disabled",
        "external_context": "Collected GitLab MR and directly linked issues only; external links are not fetched.",
    }
