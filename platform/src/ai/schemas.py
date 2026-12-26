"""Strict Pydantic schemas matching OpenAPI v4.0.0 AI contracts (D-05, D-06)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from platform_core.clock import ensure_utc

AITask = Literal[
    "summarize",
    "explain_metrics",
    "search_knowledge",
    "draft_report",
]

AIRunState = Literal[
    "queued",
    "running",
    "waiting_approval",
    "done",
    "failed",
    "cancelled",
]

ProposalState = Literal[
    "pending",
    "approved",
    "rejected",
    "expired",
    "executed",
]

ProposalDecision = Literal["approve", "reject"]


class AIRunCreateRequest(BaseModel):
    """Request body for post_ai_runs and post_admin_ai_runs (strict 4-value task enum, D-06)."""

    model_config = ConfigDict(extra="forbid")

    task: AITask
    message: str = Field(min_length=1)
    resource_ids: list[str]

    @field_validator("message")
    @classmethod
    def _reject_blank_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must not be blank.")
        return value


class Run(BaseModel):
    """OpenAPI Run schema (additionalProperties: false)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    state: AIRunState
    answer: str | None = None
    evidence: list[str]
    tokens: int = Field(ge=0)


class Usage(BaseModel):
    """OpenAPI Usage schema (additionalProperties: false)."""

    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(ge=0)
    remaining: int = Field(ge=0)
    period: str


class Proposal(BaseModel):
    """OpenAPI Proposal schema (additionalProperties: false)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    action: str
    target: str
    digest: str
    expires_at: datetime
    state: ProposalState

    @field_validator("expires_at")
    @classmethod
    def _ensure_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class ProposalDecisionRequest(BaseModel):
    """Request body for post_admin_ai_proposals_id_decision (additionalProperties: false)."""

    model_config = ConfigDict(extra="forbid")

    digest: str = Field(min_length=1)
    decision: ProposalDecision
    code: str = Field(min_length=1)


__all__ = [
    "AIRunCreateRequest",
    "AIRunState",
    "AITask",
    "Proposal",
    "ProposalDecision",
    "ProposalDecisionRequest",
    "ProposalState",
    "Run",
    "Usage",
]
