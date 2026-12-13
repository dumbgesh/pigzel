"""Workflow Orchestrator owning Gate 1 project lifecycle, versioning, and approvals."""

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from ..agents.creative.agent import CreativeIntelligenceAgent
from ..core.exceptions import (
    ConflictError,
    InvalidStateTransitionError,
    PigzelError,
    ResourceNotFoundError,
)
from ..ingestion.brief_normalizer import normalize_brief
from ..schemas.creative import CreativeBrief, CreativeIntelligenceResult
from ..schemas.workflow import (
    ApprovalRead,
    ProjectRead,
    ProjectVersionRead,
    WorkflowExecutionRead,
    WorkflowStatusRead,
)
from ..storage.models import (
    ApprovalModel,
    ProjectModel,
    ProjectVersionModel,
    WorkflowExecutionModel,
)
from .state_machine import (
    ApprovalDecision,
    ProjectStatus,
    VersionStatus,
    allowed_next_states,
    validate_transition,
)

logger = logging.getLogger(__name__)

_SECRET_PATTERN = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]+)", re.IGNORECASE)
_DEFAULT_LEASE_SECONDS = 90.0


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _hash_payload(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sanitize_error_message(raw: str) -> str:
    redacted = _SECRET_PATTERN.sub("[REDACTED]", raw)
    return redacted[:2000]


def _to_project_read(model: ProjectModel) -> ProjectRead:
    brief = CreativeBrief.model_validate(model.current_brief) if model.current_brief else None
    return ProjectRead(
        id=model.id,
        title=model.title,
        mode=model.mode,  # type: ignore[arg-type]
        status=ProjectStatus(model.status),
        current_brief=brief,
        active_version_id=model.active_version_id,
        approved_version_id=model.approved_version_id,
        pending_revision_feedback=model.pending_revision_feedback,
        row_version=model.row_version,
        created_at=model.created_at,
        updated_at=model.updated_at,
    )


def _to_version_read(model: ProjectVersionModel) -> ProjectVersionRead:
    brief = CreativeBrief.model_validate(model.brief_snapshot)
    output = (
        CreativeIntelligenceResult.model_validate(model.creative_output)
        if model.creative_output is not None
        else None
    )
    return ProjectVersionRead(
        id=model.id,
        project_id=model.project_id,
        version_number=model.version_number,
        parent_version_id=model.parent_version_id,
        status=VersionStatus(model.status),
        brief_snapshot=brief,
        revision_feedback=model.revision_feedback,
        creative_output=output,
        provider_name=model.provider_name,
        model_name=model.model_name,
        error_message=model.error_message,
        is_locked=model.is_locked,
        created_at=model.created_at,
    )


def _to_approval_read(model: ApprovalModel) -> ApprovalRead:
    return ApprovalRead(
        id=model.id,
        project_id=model.project_id,
        project_version_id=model.project_version_id,
        gate=model.gate,
        decision=ApprovalDecision(model.decision),
        selected_concept_id=model.selected_concept_id,
        feedback=model.feedback,
        actor=model.actor,
        created_at=model.created_at,
    )


def _to_execution_read(model: WorkflowExecutionModel) -> WorkflowExecutionRead:
    return WorkflowExecutionRead(
        id=model.id,
        project_id=model.project_id,
        project_version_id=model.project_version_id,
        operation=model.operation,  # type: ignore[arg-type]
        status=model.status,  # type: ignore[arg-type]
        worker_id=model.worker_id,
        lease_expires_at=model.lease_expires_at,
        provider_name=model.provider_name,
        model_name=model.model_name,
        error_type=model.error_type,
        error_message=model.error_message,
        started_at=model.started_at,
        completed_at=model.completed_at,
    )


def _get_project_or_raise(session: Session, project_id: str) -> ProjectModel:
    project = session.get(ProjectModel, project_id)
    if project is None:
        raise ResourceNotFoundError(f"Project '{project_id}' not found.")
    return project


def _get_version_or_raise(
    session: Session, project_id: str, version_id: str
) -> ProjectVersionModel:
    stmt = select(ProjectVersionModel).where(
        ProjectVersionModel.id == version_id,
        ProjectVersionModel.project_id == project_id,
    )
    version = session.scalar(stmt)
    if version is None:
        raise ResourceNotFoundError(
            f"Version '{version_id}' not found for project '{project_id}'."
        )
    return version


def _cas_update_project(
    session: Session,
    project: ProjectModel,
    *,
    expected_row_version: int,
    **values,
) -> None:
    """Compare-and-swap update using row_version for optimistic concurrency control."""
    values["row_version"] = expected_row_version + 1
    values["updated_at"] = _utcnow()
    stmt = (
        update(ProjectModel)
        .where(
            ProjectModel.id == project.id,
            ProjectModel.row_version == expected_row_version,
        )
        .values(**values)
    )
    result = session.execute(stmt)
    if result.rowcount != 1:
        raise ConflictError(
            f"Project '{project.id}' was modified concurrently; retry with latest state."
        )


class WorkflowOrchestrator:
    """Coordinates Gate 1 project lifecycle, versioning, approvals, and failure recovery."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        worker_id: str | None = None,
        lease_seconds: float = _DEFAULT_LEASE_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._worker_id = worker_id or str(uuid4())
        self._lease_seconds = lease_seconds

    def create_project(self, *, title: str, mode: str = "simple") -> ProjectRead:
        """Create a new project in PROJECT_CREATED state."""
        with self._session_factory() as session, session.begin():
            project = ProjectModel(
                title=title,
                mode=mode,
                status=ProjectStatus.PROJECT_CREATED.value,
            )
            session.add(project)
            session.flush()
            session.refresh(project)
            logger.info("Created project id=%s mode=%s", project.id, project.mode)
            return _to_project_read(project)

    def get_project(self, project_id: str) -> ProjectRead:
        """Retrieve a project by ID."""
        with self._session_factory() as session:
            project = _get_project_or_raise(session, project_id)
            return _to_project_read(project)

    def submit_brief(self, project_id: str, brief: CreativeBrief) -> ProjectRead:
        """Normalize and store a CreativeBrief, transitioning to BRIEF_SUBMITTED."""
        normalized = normalize_brief(brief)
        with self._session_factory() as session:
            with session.begin():
                project = _get_project_or_raise(session, project_id)
                current = ProjectStatus(project.status)
                validate_transition(current, ProjectStatus.BRIEF_SUBMITTED)

                _cas_update_project(
                    session,
                    project,
                    expected_row_version=project.row_version,
                    status=ProjectStatus.BRIEF_SUBMITTED.value,
                    current_brief=normalized.model_dump(mode="json"),
                    pending_revision_feedback=None,
                )
            updated = _get_project_or_raise(session, project_id)
            logger.info("Submitted brief for project id=%s", project_id)
            return _to_project_read(updated)

    def _record_generation_failure(
        self,
        *,
        project_id: str,
        execution_id: str,
        pending_row_version: int,
        error_type: str,
        error_message: str,
    ) -> None:
        safe_message = _sanitize_error_message(error_message)
        with self._session_factory() as session, session.begin():
            project = _get_project_or_raise(session, project_id)
            if project.row_version == pending_row_version and project.status in (
                ProjectStatus.GENERATION_PENDING.value,
                ProjectStatus.REGENERATION_PENDING.value,
            ):
                _cas_update_project(
                    session,
                    project,
                    expected_row_version=pending_row_version,
                    status=ProjectStatus.GENERATION_FAILED.value,
                )
            exec_row = session.get(WorkflowExecutionModel, execution_id)
            if exec_row is not None and exec_row.status == "running":
                exec_row.status = "failed"
                exec_row.error_type = error_type
                exec_row.error_message = safe_message
                exec_row.completed_at = _utcnow()

    async def generate_concepts(
        self,
        project_id: str,
        agent: CreativeIntelligenceAgent,
        *,
        is_regeneration: bool = False,
        idempotency_key: str | None = None,
    ) -> ProjectVersionRead:
        """Execute Creative Intelligence and persist an immutable ProjectVersion."""
        operation = "regenerate" if is_regeneration else "generate"
        target_pending = (
            ProjectStatus.REGENERATION_PENDING
            if is_regeneration
            else ProjectStatus.GENERATION_PENDING
        )

        # Transaction 1: validate state, check idempotency, lock via row_version, create lease
        with self._session_factory() as session, session.begin():
            project = _get_project_or_raise(session, project_id)

            brief = (
                CreativeBrief.model_validate(project.current_brief)
                if project.current_brief is not None
                else None
            )
            feedback = project.pending_revision_feedback if is_regeneration else None
            request_hash = _hash_payload(
                {
                    "operation": operation,
                    "brief": brief.model_dump(mode="json") if brief else None,
                }
            )

            if idempotency_key is not None:
                existing = session.scalar(
                    select(ProjectVersionModel).where(
                        ProjectVersionModel.project_id == project_id,
                        ProjectVersionModel.idempotency_key == idempotency_key,
                    )
                )
                if existing is not None:
                    feedback_conflict = (
                        is_regeneration
                        and feedback is not None
                        and feedback != existing.revision_feedback
                    )
                    if (
                        existing.request_hash is not None and existing.request_hash != request_hash
                    ) or feedback_conflict:
                        raise ConflictError(
                            f"Idempotency key '{idempotency_key}' was already used with "
                            "different request parameters."
                        )
                    return _to_version_read(existing)

            current = ProjectStatus(project.status)
            validate_transition(current, target_pending)

            if brief is None:
                raise InvalidStateTransitionError(
                    f"Project '{project_id}' has no submitted creative brief."
                )

            parent_version_id = project.active_version_id
            pending_row_version = project.row_version + 1

            _cas_update_project(
                session,
                project,
                expected_row_version=project.row_version,
                status=target_pending.value,
            )

            now = _utcnow()
            execution = WorkflowExecutionModel(
                project_id=project_id,
                operation=operation,
                status="running",
                worker_id=self._worker_id,
                lease_expires_at=now + timedelta(seconds=self._lease_seconds),
                started_at=now,
            )
            session.add(execution)
            session.flush()
            execution_id = execution.id

        # External AI call outside DB transaction boundaries
        try:
            result = await agent.run(brief, revision_feedback=feedback)
        except asyncio.CancelledError:
            self._record_generation_failure(
                project_id=project_id,
                execution_id=execution_id,
                pending_row_version=pending_row_version,
                error_type="CancelledError",
                error_message="Generation interrupted by task cancellation.",
            )
            logger.warning(
                "Generation cancelled for project id=%s execution=%s",
                project_id,
                execution_id,
            )
            raise
        except PigzelError as exc:
            self._record_generation_failure(
                project_id=project_id,
                execution_id=execution_id,
                pending_row_version=pending_row_version,
                error_type=type(exc).__name__,
                error_message=str(exc) or type(exc).__name__,
            )
            logger.warning(
                "Generation failed for project id=%s execution=%s error=%s",
                project_id,
                execution_id,
                type(exc).__name__,
            )
            raise
        except Exception as exc:
            self._record_generation_failure(
                project_id=project_id,
                execution_id=execution_id,
                pending_row_version=pending_row_version,
                error_type=type(exc).__name__,
                error_message=str(exc) or type(exc).__name__,
            )
            logger.exception(
                "Unexpected generation failure for project id=%s execution=%s",
                project_id,
                execution_id,
            )
            raise PigzelError("Unexpected generation failure.") from exc

        # Transaction 2a: verify lease/execution ownership, persist version, advance state
        with self._session_factory() as session, session.begin():
            project = _get_project_or_raise(session, project_id)
            exec_row = session.get(WorkflowExecutionModel, execution_id)
            if exec_row is None or exec_row.status != "running":
                raise ConflictError(
                    f"Execution '{execution_id}' is no longer active; cannot commit version."
                )
            if project.row_version != pending_row_version:
                raise ConflictError(
                    f"Project '{project_id}' state changed while generation was running."
                )

            validate_transition(
                ProjectStatus(project.status), ProjectStatus.CONCEPTS_READY_FOR_REVIEW
            )

            max_num = session.scalar(
                select(func.coalesce(func.max(ProjectVersionModel.version_number), 0)).where(
                    ProjectVersionModel.project_id == project_id
                )
            )
            next_number = int(max_num or 0) + 1

            if parent_version_id is not None:
                parent = session.get(ProjectVersionModel, parent_version_id)
                if parent is not None and parent.status == VersionStatus.GENERATED.value:
                    parent.status = VersionStatus.SUPERSEDED.value

            new_version = ProjectVersionModel(
                project_id=project_id,
                version_number=next_number,
                parent_version_id=parent_version_id,
                status=VersionStatus.GENERATED.value,
                brief_snapshot=brief.model_dump(mode="json"),
                revision_feedback=feedback,
                creative_output=result.model_dump(mode="json"),
                provider_name=result.provider_name,
                model_name=result.model_name,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                is_locked=False,
            )
            session.add(new_version)
            session.flush()

            _cas_update_project(
                session,
                project,
                expected_row_version=pending_row_version,
                status=ProjectStatus.CONCEPTS_READY_FOR_REVIEW.value,
                active_version_id=new_version.id,
                pending_revision_feedback=None,
            )

            exec_row.project_version_id = new_version.id
            exec_row.status = "succeeded"
            exec_row.provider_name = result.provider_name
            exec_row.model_name = result.model_name
            exec_row.completed_at = _utcnow()

            session.refresh(new_version)
            logger.info(
                "Generated version=%d id=%s for project=%s",
                new_version.version_number,
                new_version.id,
                project_id,
            )
            return _to_version_read(new_version)

    def recover_project(self, project_id: str, *, force: bool = False) -> ProjectRead:
        """Recover a project stuck in generation_pending or regeneration_pending."""
        with self._session_factory() as session:
            with session.begin():
                project = _get_project_or_raise(session, project_id)
                current = ProjectStatus(project.status)
                if current not in (
                    ProjectStatus.GENERATION_PENDING,
                    ProjectStatus.REGENERATION_PENDING,
                ):
                    raise InvalidStateTransitionError(
                        f"Project '{project_id}' is in '{current.value}' and does not need recovery."
                    )

                now = _utcnow()
                running_execs = list(
                    session.scalars(
                        select(WorkflowExecutionModel).where(
                            WorkflowExecutionModel.project_id == project_id,
                            WorkflowExecutionModel.status == "running",
                        )
                    )
                )

                if not force:
                    for exec_row in running_execs:
                        if (
                            exec_row.lease_expires_at is not None
                            and _as_utc(exec_row.lease_expires_at) > now
                        ):
                            raise ConflictError(
                                f"Execution '{exec_row.id}' lease is still active until "
                                f"{_as_utc(exec_row.lease_expires_at).isoformat()}."
                            )

                for exec_row in running_execs:
                    exec_row.status = "abandoned"
                    exec_row.error_type = "AbandonedExecutionError"
                    exec_row.error_message = "Execution recovered after interruption or lease expiry."
                    exec_row.completed_at = now

                _cas_update_project(
                    session,
                    project,
                    expected_row_version=project.row_version,
                    status=ProjectStatus.GENERATION_FAILED.value,
                )

            updated = _get_project_or_raise(session, project_id)
            logger.warning("Recovered interrupted project id=%s force=%s", project_id, force)
            return _to_project_read(updated)

    def recover_stale_executions(self) -> int:
        """Mark expired running executions as abandoned and transition projects to failed."""
        now = _utcnow()
        recovered = 0
        with self._session_factory() as session, session.begin():
            stale_projects = list(
                session.scalars(
                    select(ProjectModel).where(
                        ProjectModel.status.in_(
                            [
                                ProjectStatus.GENERATION_PENDING.value,
                                ProjectStatus.REGENERATION_PENDING.value,
                            ]
                        )
                    )
                )
            )
            for project in stale_projects:
                running_execs = list(
                    session.scalars(
                        select(WorkflowExecutionModel).where(
                            WorkflowExecutionModel.project_id == project.id,
                            WorkflowExecutionModel.status == "running",
                        )
                    )
                )
                has_active_lease = any(
                    ex.lease_expires_at is not None and _as_utc(ex.lease_expires_at) > now
                    for ex in running_execs
                )
                if has_active_lease:
                    continue

                for ex in running_execs:
                    ex.status = "abandoned"
                    ex.error_type = "AbandonedExecutionError"
                    ex.error_message = "Execution lease expired before completion."
                    ex.completed_at = now

                _cas_update_project(
                    session,
                    project,
                    expected_row_version=project.row_version,
                    status=ProjectStatus.GENERATION_FAILED.value,
                )
                recovered += 1
        return recovered

    def request_revision(
        self,
        project_id: str,
        version_id: str,
        *,
        feedback: str,
        actor: str = "user",
        idempotency_key: str | None = None,
    ) -> ApprovalRead:
        """Record a human revision request against the active generated version."""
        request_hash = _hash_payload(
            {
                "gate": "creative_direction",
                "decision": ApprovalDecision.REVISION_REQUESTED.value,
                "version_id": version_id,
                "feedback": feedback,
                "actor": actor,
            }
        )
        with self._session_factory() as session:
            try:
                with session.begin():
                    project = _get_project_or_raise(session, project_id)
                    version = _get_version_or_raise(session, project_id, version_id)

                    if idempotency_key is not None:
                        existing = session.scalar(
                            select(ApprovalModel).where(
                                ApprovalModel.project_version_id == version_id,
                                ApprovalModel.gate == "creative_direction",
                                ApprovalModel.decision
                                == ApprovalDecision.REVISION_REQUESTED.value,
                                ApprovalModel.idempotency_key == idempotency_key,
                            )
                        )
                        if existing is not None:
                            if (
                                existing.request_hash is not None
                                and existing.request_hash != request_hash
                            ):
                                raise ConflictError(
                                    f"Idempotency key '{idempotency_key}' was already used "
                                    "with different revision parameters."
                                )
                            return _to_approval_read(existing)

                    validate_transition(
                        ProjectStatus(project.status), ProjectStatus.REVISION_REQUESTED
                    )

                    if version.id != project.active_version_id:
                        raise ConflictError(
                            f"Version '{version_id}' is not the active version for project '{project_id}'."
                        )
                    if version.is_locked or version.status != VersionStatus.GENERATED.value:
                        raise ConflictError(
                            f"Version '{version_id}' is not eligible for revision (status={version.status})."
                        )

                    approval = ApprovalModel(
                        project_id=project_id,
                        project_version_id=version_id,
                        gate="creative_direction",
                        decision=ApprovalDecision.REVISION_REQUESTED.value,
                        feedback=feedback,
                        actor=actor,
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                    )
                    session.add(approval)

                    _cas_update_project(
                        session,
                        project,
                        expected_row_version=project.row_version,
                        status=ProjectStatus.REVISION_REQUESTED.value,
                        pending_revision_feedback=feedback,
                    )
                    session.flush()
                    session.refresh(approval)
                    return _to_approval_read(approval)
            except IntegrityError as exc:
                if idempotency_key is not None:
                    existing = session.scalar(
                        select(ApprovalModel).where(
                            ApprovalModel.project_version_id == version_id,
                            ApprovalModel.gate == "creative_direction",
                            ApprovalModel.decision == ApprovalDecision.REVISION_REQUESTED.value,
                            ApprovalModel.idempotency_key == idempotency_key,
                        )
                    )
                    if existing is not None and existing.request_hash == request_hash:
                        return _to_approval_read(existing)
                raise ConflictError("Duplicate or conflicting revision request.") from exc

    def approve_direction(
        self,
        project_id: str,
        version_id: str,
        *,
        selected_concept_id: str | None = None,
        feedback: str | None = None,
        actor: str = "user",
        idempotency_key: str | None = None,
    ) -> ApprovalRead:
        """Approve a specific eligible version's creative direction and lock it."""
        with self._session_factory() as session:
            try:
                with session.begin():
                    project = _get_project_or_raise(session, project_id)
                    version = _get_version_or_raise(session, project_id, version_id)

                    if version.creative_output is None:
                        raise InvalidStateTransitionError(
                            f"Version '{version_id}' has no generated creative output."
                        )

                    parsed_output = CreativeIntelligenceResult.model_validate(
                        version.creative_output
                    )
                    concept_ids = {c.id for c in parsed_output.concepts}
                    resolved_concept_id = (
                        selected_concept_id or parsed_output.recommended_concept_id
                    )
                    request_hash = _hash_payload(
                        {
                            "gate": "creative_direction",
                            "decision": ApprovalDecision.APPROVED.value,
                            "version_id": version_id,
                            "selected_concept_id": resolved_concept_id,
                            "feedback": feedback,
                            "actor": actor,
                        }
                    )

                    if idempotency_key is not None:
                        existing = session.scalar(
                            select(ApprovalModel).where(
                                ApprovalModel.project_version_id == version_id,
                                ApprovalModel.gate == "creative_direction",
                                ApprovalModel.decision == ApprovalDecision.APPROVED.value,
                                ApprovalModel.idempotency_key == idempotency_key,
                            )
                        )
                        if existing is not None:
                            if (
                                existing.request_hash is not None
                                and existing.request_hash != request_hash
                            ):
                                raise ConflictError(
                                    f"Idempotency key '{idempotency_key}' was already used "
                                    "with different approval parameters."
                                )
                            return _to_approval_read(existing)

                    validate_transition(
                        ProjectStatus(project.status), ProjectStatus.DIRECTION_APPROVED
                    )

                    if version.id != project.active_version_id:
                        raise ConflictError(
                            f"Version '{version_id}' is not the active version for project '{project_id}'."
                        )
                    if version.is_locked or version.status != VersionStatus.GENERATED.value:
                        raise ConflictError(
                            f"Version '{version_id}' cannot be approved (status={version.status})."
                        )
                    if resolved_concept_id not in concept_ids:
                        raise InvalidStateTransitionError(
                            f"selected_concept_id '{resolved_concept_id}' does not exist in version '{version_id}'."
                        )

                    version.status = VersionStatus.APPROVED.value
                    version.is_locked = True

                    approval = ApprovalModel(
                        project_id=project_id,
                        project_version_id=version_id,
                        gate="creative_direction",
                        decision=ApprovalDecision.APPROVED.value,
                        selected_concept_id=resolved_concept_id,
                        feedback=feedback,
                        actor=actor,
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                    )
                    session.add(approval)

                    _cas_update_project(
                        session,
                        project,
                        expected_row_version=project.row_version,
                        status=ProjectStatus.DIRECTION_APPROVED.value,
                        approved_version_id=version.id,
                        pending_revision_feedback=None,
                    )
                    session.flush()
                    session.refresh(approval)
                    logger.info(
                        "Approved version=%s concept=%s for project=%s",
                        version.id,
                        resolved_concept_id,
                        project_id,
                    )
                    return _to_approval_read(approval)
            except IntegrityError as exc:
                if idempotency_key is not None:
                    existing = session.scalar(
                        select(ApprovalModel).where(
                            ApprovalModel.project_version_id == version_id,
                            ApprovalModel.gate == "creative_direction",
                            ApprovalModel.decision == ApprovalDecision.APPROVED.value,
                            ApprovalModel.idempotency_key == idempotency_key,
                        )
                    )
                    if existing is not None and existing.request_hash == request_hash:
                        return _to_approval_read(existing)
                raise ConflictError("Duplicate or conflicting approval request.") from exc

    def list_versions(self, project_id: str) -> list[ProjectVersionRead]:
        """Return all versions for a project ordered by version_number."""
        with self._session_factory() as session:
            _get_project_or_raise(session, project_id)
            stmt = (
                select(ProjectVersionModel)
                .where(ProjectVersionModel.project_id == project_id)
                .order_by(ProjectVersionModel.version_number.asc())
            )
            return [_to_version_read(row) for row in session.scalars(stmt)]

    def list_approvals(self, project_id: str) -> list[ApprovalRead]:
        """Return append-only approval and revision history for a project."""
        with self._session_factory() as session:
            _get_project_or_raise(session, project_id)
            stmt = (
                select(ApprovalModel)
                .where(ApprovalModel.project_id == project_id)
                .order_by(ApprovalModel.created_at.asc())
            )
            return [_to_approval_read(row) for row in session.scalars(stmt)]

    def get_workflow_status(self, project_id: str) -> WorkflowStatusRead:
        """Return current workflow state, counts, allowed transitions, and latest execution."""
        with self._session_factory() as session:
            project = _get_project_or_raise(session, project_id)
            version_count = int(
                session.scalar(
                    select(func.count(ProjectVersionModel.id)).where(
                        ProjectVersionModel.project_id == project_id
                    )
                )
                or 0
            )
            approval_count = int(
                session.scalar(
                    select(func.count(ApprovalModel.id)).where(
                        ApprovalModel.project_id == project_id
                    )
                )
                or 0
            )
            latest_exec = session.scalar(
                select(WorkflowExecutionModel)
                .where(WorkflowExecutionModel.project_id == project_id)
                .order_by(WorkflowExecutionModel.started_at.desc())
                .limit(1)
            )
            current = ProjectStatus(project.status)
            return WorkflowStatusRead(
                project_id=project.id,
                status=current,
                active_version_id=project.active_version_id,
                approved_version_id=project.approved_version_id,
                version_count=version_count,
                approval_count=approval_count,
                allowed_next_states=allowed_next_states(current),
                latest_execution=_to_execution_read(latest_exec) if latest_exec else None,
            )
