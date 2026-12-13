"""Pydantic v2 API schemas for projects, versions, approvals, and workflow status."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ..orchestrator.state_machine import ApprovalDecision, ProjectStatus, VersionStatus
from .creative import CreativeBrief, CreativeIntelligenceResult


def _strip_required(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty or whitespace.")
    return cleaned


def _strip_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class ProjectCreateRequest(BaseModel):
    """Payload to create a new Pigzel project."""

    title: str = Field(..., min_length=2, max_length=200)
    mode: Literal["simple", "advanced"] = "simple"

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str, info) -> str:
        return _strip_required(value, info.field_name)


class ProjectRead(BaseModel):
    """API representation of a Project."""

    id: str
    title: str
    mode: Literal["simple", "advanced"]
    status: ProjectStatus
    current_brief: CreativeBrief | None = None
    active_version_id: str | None = None
    approved_version_id: str | None = None
    pending_revision_feedback: str | None = None
    row_version: int
    created_at: datetime
    updated_at: datetime


class GenerateRequest(BaseModel):
    """Optional request body for concept generation or regeneration."""

    idempotency_key: str | None = Field(default=None, max_length=128)

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, value: str | None) -> str | None:
        return _strip_optional(value)


class RecoverRequest(BaseModel):
    """Optional request body for recovering an interrupted pending project."""

    force: bool = False


class RevisionRequest(BaseModel):
    """Payload to request a creative revision on an eligible version."""

    feedback: str = Field(..., min_length=5, max_length=3000)
    actor: str = Field(default="user", min_length=1, max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=128)

    @field_validator("feedback", "actor")
    @classmethod
    def validate_non_empty(cls, value: str, info) -> str:
        return _strip_required(value, info.field_name)

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, value: str | None) -> str | None:
        return _strip_optional(value)


class ApproveDirectionRequest(BaseModel):
    """Payload to approve a specific version's creative direction."""

    selected_concept_id: str | None = Field(default=None, max_length=64)
    feedback: str | None = Field(default=None, max_length=2000)
    actor: str = Field(default="user", min_length=1, max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=128)

    @field_validator("actor")
    @classmethod
    def validate_actor(cls, value: str, info) -> str:
        return _strip_required(value, info.field_name)

    @field_validator("selected_concept_id", "feedback", "idempotency_key")
    @classmethod
    def validate_optional_fields(cls, value: str | None) -> str | None:
        return _strip_optional(value)


class ProjectVersionRead(BaseModel):
    """API representation of an immutable ProjectVersion."""

    id: str
    project_id: str
    version_number: int
    parent_version_id: str | None = None
    status: VersionStatus
    brief_snapshot: CreativeBrief
    revision_feedback: str | None = None
    creative_output: CreativeIntelligenceResult | None = None
    provider_name: str | None = None
    model_name: str | None = None
    error_message: str | None = None
    is_locked: bool
    created_at: datetime


class ApprovalRead(BaseModel):
    """API representation of an append-only Approval record."""

    id: str
    project_id: str
    project_version_id: str
    gate: str
    decision: ApprovalDecision
    selected_concept_id: str | None = None
    feedback: str | None = None
    actor: str
    created_at: datetime


class WorkflowExecutionRead(BaseModel):
    """API representation of a WorkflowExecution audit record."""

    id: str
    project_id: str
    project_version_id: str | None = None
    operation: Literal["generate", "regenerate"]
    status: Literal["running", "succeeded", "failed", "abandoned"]
    worker_id: str | None = None
    lease_expires_at: datetime | None = None
    provider_name: str | None = None
    model_name: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    started_at: datetime
    completed_at: datetime | None = None


class WorkflowStatusRead(BaseModel):
    """Current workflow state and audit summary for a Project."""

    project_id: str
    status: ProjectStatus
    active_version_id: str | None = None
    approved_version_id: str | None = None
    version_count: int
    approval_count: int
    allowed_next_states: list[str]
    latest_execution: WorkflowExecutionRead | None = None
