"""Shared execution order and descriptions for the /review pipeline."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Stage:
    id: str
    name: str
    description: str
    condition: str | None = None
    role: str | None = None

    def enabled(self, policy: dict | None) -> bool | None:
        if self.condition is None:
            return True
        if policy is None:
            return None
        return bool(policy["config"][self.condition])


STAGES = (
    Stage(
        "identity",
        "Verify bot identity",
        "Require the configured technical GitLab account.",
    ),
    Stage(
        "evidence",
        "Collect GitLab evidence",
        "Pin the canonical MR diff; collect discussions, linked issues and exact-head CI.",
    ),
    Stage(
        "workspace",
        "Prepare pinned workspace",
        "Check out the reviewed head and capture tracked-file integrity.",
    ),
    Stage(
        "policy",
        "Load repository policy",
        "Load instructions, checks and settings from the pinned target revision.",
    ),
    Stage(
        "prepare",
        "Prepare test environment",
        "Run trusted preparation commands within budget; record results and check workspace integrity.",
        condition="preparation_commands",
    ),
    Stage(
        "scope",
        "Select review route",
        "Use MR and linked GitLab issue expectations to select specification-aware or ordinary code review.",
    ),
    Stage(
        "detect",
        "Investigate changes",
        "Inspect pinned code and enabled checks using scoped read-only tools; validate workspace integrity and retain the draft.",
        role="detect",
    ),
    Stage(
        "verify",
        "Verify findings and checks",
        "Independently assess candidates without rerunning tests; validate workspace integrity and retain verification.",
        role="verify",
    ),
    Stage(
        "reconcile",
        "Reconcile verified results",
        "Validate citations and locations, suppress unsupported findings, cap results and mark a moved MR head superseded.",
    ),
    Stage(
        "publish",
        "Publish review",
        "Update the run's note and completion status; preserve verified results on publication failure.",
    ),
)


def describe_stages(policy: dict | None = None) -> list[dict]:
    return [{**asdict(stage), "enabled": stage.enabled(policy)} for stage in STAGES]


class StageSequence:
    """Make changes in execution order fail instead of silently drifting from inspection."""

    def __init__(self):
        self.position = 0

    def take(self, stage_id: str) -> Stage:
        if self.position >= len(STAGES) or STAGES[self.position].id != stage_id:
            raise RuntimeError(
                f"Review stage order differs from its definition: {stage_id}"
            )
        stage = STAGES[self.position]
        self.position += 1
        return stage

    def finish(self):
        if self.position != len(STAGES):
            raise RuntimeError("Review did not execute its complete stage definition")
