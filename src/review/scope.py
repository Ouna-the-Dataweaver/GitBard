"""Select review work from collected GitLab text, never from external links."""

import json
import re

from pydantic import Field

from .models import StrictModel


class Requirement(StrictModel):
    source: str
    quote: str = Field(min_length=8, max_length=2000)


class ReviewScope(StrictModel):
    requirements: list[Requirement] = Field(default_factory=list, max_length=24)
    rationale: str = Field(min_length=1, max_length=1000)

    @property
    def mode(self):
        return "with_spec" if self.requirements else "without_spec"


def scope_sources(context: dict) -> list[dict]:
    """Prioritize the MR; strip template comments and system/bot discussion noise."""
    result = []
    for source in context["sources"]:
        sid, data = source["id"], source["data"]
        if (
            sid != "mr"
            and sid != "discussion"
            and not re.fullmatch(r"issue-\d+(?:-notes)?", sid)
        ):
            continue
        if isinstance(data, dict):
            text = str(data.get("description") or "")
        elif isinstance(data, list):
            text = "\n\n".join(
                f"Note {n.get('id')} ({n.get('created_at', '')}):\n{n.get('body', '')}"
                for n in sorted(
                    data, key=lambda n: str(n.get("created_at", "")), reverse=True
                )
                if not n.get("system")
            )
        else:
            continue
        text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).strip()
        if text:
            result.append({"source": sid, "text": text})
    return sorted(
        result, key=lambda s: (s["source"] != "mr", s["source"] == "discussion")
    )


def scope_input(context: dict) -> list[dict]:
    # One bounded, tool-free routing call. Full originals remain in the packet.
    remaining = 50000
    result = []
    for source in scope_sources(context):
        if remaining <= 0:
            break
        text = (
            source["text"].encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
        )
        # Account for JSON escapes too: execute_attempt passes this as one argv.
        while (
            len(json.dumps(text, ensure_ascii=False).encode("utf-8")) > remaining
            and text
        ):
            text = text[: len(text) // 2]
        result.append(
            {**source, "text": text, "truncated": len(text) < len(source["text"])}
        )
        remaining -= len(json.dumps(text, ensure_ascii=False).encode("utf-8"))
    return result


def apply_scope(policy: dict, scope: ReviewScope, supplied: list[dict]) -> dict:
    texts = {s["source"]: s["text"] for s in supplied}
    for requirement in scope.requirements:
        if requirement.quote not in texts.get(requirement.source, ""):
            raise ValueError("Review scope contains an ungrounded requirement")
    policy["review_scope"] = {"mode": scope.mode, **scope.model_dump()}
    if scope.mode == "without_spec":
        # Explicit repository checks remain obligations even without a task spec.
        policy["checks"] = [
            c for c in policy["checks"] if c["id"] != "spec-coverage" or c.get("source")
        ]
    return policy["review_scope"]
