"""Explicit Gate 1 workflow state machine and transition rules."""

from enum import StrEnum

from ..core.exceptions import InvalidStateTransitionError


class ProjectStatus(StrEnum):
    """Lifecycle states for a Pigzel project in Gate 1."""

    PROJECT_CREATED = "project_created"
    BRIEF_SUBMITTED = "brief_submitted"
    GENERATION_PENDING = "generation_pending"
    CONCEPTS_READY_FOR_REVIEW = "concepts_ready_for_review"
    REVISION_REQUESTED = "revision_requested"
    REGENERATION_PENDING = "regeneration_pending"
    DIRECTION_APPROVED = "direction_approved"
    GENERATION_FAILED = "generation_failed"


class VersionStatus(StrEnum):
    """Lifecycle states for a ProjectVersion."""

    GENERATED = "generated"
    FAILED = "failed"
    SUPERSEDED = "superseded"
    APPROVED = "approved"


class ApprovalDecision(StrEnum):
    """Human-in-the-loop Gate 1 decisions."""

    APPROVED = "approved"
    REVISION_REQUESTED = "revision_requested"


ALLOWED_TRANSITIONS: dict[ProjectStatus, frozenset[ProjectStatus]] = {
    ProjectStatus.PROJECT_CREATED: frozenset({ProjectStatus.BRIEF_SUBMITTED}),
    ProjectStatus.BRIEF_SUBMITTED: frozenset(
        {ProjectStatus.BRIEF_SUBMITTED, ProjectStatus.GENERATION_PENDING}
    ),
    ProjectStatus.GENERATION_PENDING: frozenset(
        {ProjectStatus.CONCEPTS_READY_FOR_REVIEW, ProjectStatus.GENERATION_FAILED}
    ),
    ProjectStatus.CONCEPTS_READY_FOR_REVIEW: frozenset(
        {ProjectStatus.REVISION_REQUESTED, ProjectStatus.DIRECTION_APPROVED}
    ),
    ProjectStatus.REVISION_REQUESTED: frozenset({ProjectStatus.REGENERATION_PENDING}),
    ProjectStatus.REGENERATION_PENDING: frozenset(
        {ProjectStatus.CONCEPTS_READY_FOR_REVIEW, ProjectStatus.GENERATION_FAILED}
    ),
    ProjectStatus.GENERATION_FAILED: frozenset(
        {
            ProjectStatus.BRIEF_SUBMITTED,
            ProjectStatus.GENERATION_PENDING,
            ProjectStatus.REGENERATION_PENDING,
        }
    ),
    ProjectStatus.DIRECTION_APPROVED: frozenset(),
}


def validate_transition(current: ProjectStatus, target: ProjectStatus) -> None:
    """Validate that transitioning from `current` to `target` is permitted."""
    allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidStateTransitionError(
            f"Cannot transition project from '{current.value}' to '{target.value}'."
        )


def allowed_next_states(current: ProjectStatus) -> list[str]:
    """Return sorted list of valid next state names from `current`."""
    return sorted(state.value for state in ALLOWED_TRANSITIONS.get(current, frozenset()))
