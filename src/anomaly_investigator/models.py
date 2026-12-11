"""Typed contracts passed between agents. Every hand-off is validated."""

from __future__ import annotations

from datetime import date
from enum import Enum

from pydantic import BaseModel, Field


class Status(str, Enum):
    COMPLETED = "completed"
    NO_ANOMALY = "no_anomaly"
    NEEDS_CLARIFICATION = "needs_clarification"
    NEEDS_HUMAN_REVIEW = "needs_human_review"
    DENIED = "denied"
    REFUSED = "refused"
    FAILED = "failed"


class AnomalyRequest(BaseModel):
    """What a user asks. Free text is enough; structured fields are optional hints."""

    question: str
    metric: str | None = None
    anomaly_date: date | None = None
    requested_by_role: str = "analyst"


class ParsedRequest(BaseModel):
    metric: str
    anomaly_date: date


class Segment(BaseModel):
    dimension: str
    value: str
    current: float
    baseline: float
    delta: float
    share_of_parent_delta: float


class Finding(BaseModel):
    metric: str
    anomaly_date: date
    current: float
    baseline: float
    delta: float
    pct_change: float
    root_cause: dict[str, str]
    path: list[Segment]
    explained_share: float = Field(description="Share of the total delta explained by the root-cause slice")
    verified: bool
    checks: list[str]


class TraceStep(BaseModel):
    agent: str
    detail: str
    ms: float


class GuardrailCheck(BaseModel):
    """One guardrail decision. Recorded on the result and summarized in the trace."""

    stage: str  # "input" or "output"
    check: str
    passed: bool
    action: str  # allow | refuse | review | redact | drop_sop | drop_memory | disabled
    detail: str = ""


class InvestigationResult(BaseModel):
    status: Status
    request: AnomalyRequest
    finding: Finding | None = None
    summary: str | None = None
    clarification: str | None = None
    similar_cases: list[str] = Field(default_factory=list)
    reason: str | None = None
    trace: list[TraceStep] = Field(default_factory=list)
    guardrails: list[GuardrailCheck] = Field(default_factory=list)
