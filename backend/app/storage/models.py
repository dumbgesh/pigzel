"""SQLAlchemy 2.x ORM models for Pigzel workflow persistence."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    inspect,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from ..core.exceptions import ConflictError


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _new_uuid() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    """Declarative base for all Pigzel ORM models."""


class ProjectModel(Base):
    """Persistent top-level Pigzel video project."""

    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint("mode IN ('simple', 'advanced')", name="ck_project_mode"),
        CheckConstraint(
            "status IN ("
            "'project_created', "
            "'brief_submitted', "
            "'generation_pending', "
            "'concepts_ready_for_review', "
            "'revision_requested', "
            "'regeneration_pending', "
            "'direction_approved', "
            "'generation_failed'"
            ")",
            name="ck_project_status",
        ),
        CheckConstraint("row_version >= 1", name="ck_project_row_version_positive"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="simple")
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="project_created")
    current_brief: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    active_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    approved_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    pending_revision_feedback: Mapped[str | None] = mapped_column(Text, nullable=True)
    row_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    versions: Mapped[list["ProjectVersionModel"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="ProjectVersionModel.version_number",
    )
    approvals: Mapped[list["ApprovalModel"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="ApprovalModel.created_at",
    )
    executions: Mapped[list["WorkflowExecutionModel"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="WorkflowExecutionModel.started_at",
    )


class ProjectVersionModel(Base):
    """Immutable snapshot of a Creative Intelligence generation attempt or version."""

    __tablename__ = "project_versions"
    __table_args__ = (
        UniqueConstraint("project_id", "version_number", name="uq_project_version_number"),
        UniqueConstraint("project_id", "idempotency_key", name="uq_project_version_idempotency"),
        UniqueConstraint("project_id", "id", name="uq_project_version_project_id_id"),
        CheckConstraint("version_number >= 1", name="ck_version_number_positive"),
        CheckConstraint(
            "status IN ('generated', 'failed', 'superseded', 'approved')",
            name="ck_project_version_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_version_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("project_versions.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="generated")
    brief_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    revision_feedback: Mapped[str | None] = mapped_column(Text, nullable=True)
    creative_output: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    provider_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    project: Mapped["ProjectModel"] = relationship(back_populates="versions")
    approvals: Mapped[list["ApprovalModel"]] = relationship(
        back_populates="version",
        foreign_keys="[ApprovalModel.project_version_id]",
        cascade="all, delete-orphan",
        order_by="ApprovalModel.created_at",
    )


class ApprovalModel(Base):
    """Append-only human-in-the-loop approval or revision decision record."""

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('approved', 'revision_requested')",
            name="ck_approval_decision",
        ),
        UniqueConstraint(
            "project_version_id",
            "gate",
            "decision",
            "idempotency_key",
            name="uq_approval_idempotency",
        ),
        ForeignKeyConstraint(
            ["project_id", "project_version_id"],
            ["project_versions.project_id", "project_versions.id"],
            ondelete="CASCADE",
            name="fk_approvals_project_version_pair",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_version_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("project_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    gate: Mapped[str] = mapped_column(String(40), nullable=False, default="creative_direction")
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    selected_concept_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    feedback: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="user")
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    project: Mapped["ProjectModel"] = relationship(back_populates="approvals")
    version: Mapped["ProjectVersionModel"] = relationship(
        back_populates="approvals",
        foreign_keys="[ApprovalModel.project_version_id]",
    )


class WorkflowExecutionModel(Base):
    """Audit trail for each generation or regeneration execution attempt."""

    __tablename__ = "workflow_executions"
    __table_args__ = (
        CheckConstraint(
            "operation IN ('generate', 'regenerate')",
            name="ck_execution_operation",
        ),
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'abandoned')",
            name="ck_execution_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_version_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("project_versions.id", ondelete="SET NULL"), nullable=True
    )
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provider_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    project: Mapped["ProjectModel"] = relationship(back_populates="executions")


_IMMUTABLE_VERSION_FIELDS = frozenset(
    {
        "id",
        "project_id",
        "version_number",
        "parent_version_id",
        "brief_snapshot",
        "revision_feedback",
        "creative_output",
        "provider_name",
        "model_name",
        "error_message",
        "idempotency_key",
        "request_hash",
        "created_at",
    }
)


@event.listens_for(ProjectVersionModel, "before_update")
def _enforce_version_immutability(_mapper, _connection, target: ProjectVersionModel) -> None:
    state = inspect(target)
    if state.attrs.is_locked.history.deleted == [True]:
        raise ConflictError(f"Approved version '{target.id}' is locked and cannot be unlocked.")

    was_already_locked = target.is_locked and not state.attrs.is_locked.history.has_changes()
    if was_already_locked:
        raise ConflictError(f"Locked version '{target.id}' cannot be modified.")

    for field_name in _IMMUTABLE_VERSION_FIELDS:
        if getattr(state.attrs, field_name).history.has_changes():
            raise ConflictError(
                f"Immutable ProjectVersion field '{field_name}' cannot be modified."
            )


@event.listens_for(ApprovalModel, "before_update")
def _enforce_approval_append_only(_mapper, _connection, target: ApprovalModel) -> None:
    raise ConflictError(f"Approval record '{target.id}' is append-only and cannot be modified.")
