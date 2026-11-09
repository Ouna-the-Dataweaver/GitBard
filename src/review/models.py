from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(StrictModel):
    source: str = Field(min_length=1, max_length=500)
    detail: str = Field(min_length=1, max_length=2000)


class Finding(StrictModel):
    id: str = Field(pattern=r"^F[1-9][0-9]*$")
    severity: Literal["Critical", "High", "Medium", "Low"]
    title: str = Field(min_length=1, max_length=180)
    path: str = Field(min_length=1, max_length=500)
    line: int = Field(ge=1)
    side: Literal["head", "base"] | None = None
    explanation: str = Field(min_length=1, max_length=3000)
    recommendation: str = Field(min_length=1, max_length=2000)
    evidence: list[Evidence] = Field(min_length=1, max_length=6)


class CheckResult(StrictModel):
    id: str
    status: Literal["PASS", "FAIL", "NOT APPLICABLE", "UNVERIFIED"]
    explanation: str = Field(min_length=1, max_length=2500)
    evidence: list[Evidence] = Field(default_factory=list, max_length=8)


class Draft(StrictModel):
    summary: str = Field(min_length=1, max_length=2000)
    walkthrough: list[str] = Field(default_factory=list, max_length=12)
    findings: list[Finding] = Field(default_factory=list, max_length=20)
    checks: list[CheckResult] = Field(default_factory=list, max_length=30)
    limitations: list[str] = Field(default_factory=list, max_length=20)


class Decision(StrictModel):
    finding_id: str
    verdict: Literal["ACCEPT", "REJECT", "UNVERIFIED"]
    reason: str = Field(min_length=1, max_length=2500)
    evidence: list[Evidence] = Field(default_factory=list, max_length=6)


class Verification(StrictModel):
    decisions: list[Decision] = Field(default_factory=list, max_length=20)
    checks: list[CheckResult] = Field(default_factory=list, max_length=30)
    limitations: list[str] = Field(default_factory=list, max_length=20)
