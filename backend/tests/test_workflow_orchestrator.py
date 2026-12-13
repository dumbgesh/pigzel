"""Unit and integration tests for state machine and WorkflowOrchestrator."""

import asyncio
from pathlib import Path

import pytest

from app.agents.creative.agent import CreativeIntelligenceAgent
from app.core.exceptions import (
    ConflictError,
    InvalidStateTransitionError,
    ProviderTransientError,
)
from app.model_gateway.llm.base import LLMRequest, LLMTextResponse
from app.model_gateway.llm.mock_provider import MockLLMProvider
from app.orchestrator.state_machine import (
    ApprovalDecision,
    ProjectStatus,
    VersionStatus,
    validate_transition,
)
from app.orchestrator.workflow import WorkflowOrchestrator
from app.schemas.creative import CreativeBrief, VideoFormat
from app.storage.database import create_db_engine, create_session_factory
from app.storage.models import Base


def _make_orchestrator(tmp_path: Path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'wf.sqlite').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    return WorkflowOrchestrator(factory), engine


def test_state_machine_valid_and_invalid_transitions() -> None:
    validate_transition(ProjectStatus.PROJECT_CREATED, ProjectStatus.BRIEF_SUBMITTED)
    validate_transition(ProjectStatus.CONCEPTS_READY_FOR_REVIEW, ProjectStatus.DIRECTION_APPROVED)
    validate_transition(ProjectStatus.GENERATION_FAILED, ProjectStatus.REGENERATION_PENDING)

    with pytest.raises(InvalidStateTransitionError):
        validate_transition(ProjectStatus.PROJECT_CREATED, ProjectStatus.DIRECTION_APPROVED)

    with pytest.raises(InvalidStateTransitionError):
        validate_transition(ProjectStatus.DIRECTION_APPROVED, ProjectStatus.REVISION_REQUESTED)


def test_full_gate1_lifecycle_with_revision_regeneration_and_approval(tmp_path: Path) -> None:
    orch, engine = _make_orchestrator(tmp_path)
    agent = CreativeIntelligenceAgent(llm_provider=MockLLMProvider())

    try:
        project = orch.create_project(title="Clinic Solar Explainer", mode="simple")
        assert project.status == ProjectStatus.PROJECT_CREATED

        brief = CreativeBrief(
            video_type=VideoFormat.EXPLAINER,
            idea="Show how solar microgrids keep rural clinic vaccines cold.",
            desired_duration_seconds=45,
        )
        project = orch.submit_brief(project.id, brief)
        assert project.status == ProjectStatus.BRIEF_SUBMITTED

        # Generate v1
        v1 = asyncio.run(orch.generate_concepts(project.id, agent))
        assert v1.version_number == 1
        assert v1.status == VersionStatus.GENERATED
        assert v1.parent_version_id is None
        assert v1.creative_output is not None
        assert len(v1.creative_output.concepts) == 3

        # Request revision on v1
        rev = orch.request_revision(
            project.id,
            v1.id,
            feedback="Emphasize community health workers more strongly.",
        )
        assert rev.decision == ApprovalDecision.REVISION_REQUESTED

        # Regenerate v2
        v2 = asyncio.run(orch.generate_concepts(project.id, agent, is_regeneration=True))
        assert v2.version_number == 2
        assert v2.parent_version_id == v1.id
        assert v2.revision_feedback == "Emphasize community health workers more strongly."

        # v1 is now superseded and cannot be approved
        with pytest.raises(ConflictError):
            orch.approve_direction(project.id, v1.id)

        # Approve v2 with explicit concept override
        app_record = orch.approve_direction(
            project.id,
            v2.id,
            selected_concept_id="concept_2",
            feedback="Great visual metaphor angle.",
        )
        assert app_record.decision == ApprovalDecision.APPROVED
        assert app_record.selected_concept_id == "concept_2"

        # Verify immutable history & final project state
        versions = orch.list_versions(project.id)
        assert [v.status for v in versions] == [VersionStatus.SUPERSEDED, VersionStatus.APPROVED]
        assert versions[1].is_locked is True

        approvals = orch.list_approvals(project.id)
        assert len(approvals) == 2
        assert approvals[0].decision == ApprovalDecision.REVISION_REQUESTED
        assert approvals[1].decision == ApprovalDecision.APPROVED

        final_proj = orch.get_project(project.id)
        assert final_proj.status == ProjectStatus.DIRECTION_APPROVED
        assert final_proj.approved_version_id == v2.id
    finally:
        engine.dispose()


def test_failed_generation_records_execution_and_recovers_cleanly(tmp_path: Path) -> None:
    orch, engine = _make_orchestrator(tmp_path)

    class _FlakyProvider:
        provider_name = "flaky"
        is_mock = True

        def __init__(self) -> None:
            self.should_fail = True

        async def generate(self, request: LLMRequest) -> LLMTextResponse:
            if self.should_fail:
                raise ProviderTransientError("Temporary upstream outage")
            return await MockLLMProvider().generate(request)

    flaky = _FlakyProvider()
    agent = CreativeIntelligenceAgent(llm_provider=flaky)

    try:
        project = orch.create_project(title="Recovery Test")
        orch.submit_brief(project.id, CreativeBrief(idea="Explain urban bike lanes."))

        with pytest.raises(ProviderTransientError):
            asyncio.run(orch.generate_concepts(project.id, agent))

        status_after_fail = orch.get_workflow_status(project.id)
        assert status_after_fail.status == ProjectStatus.GENERATION_FAILED
        assert status_after_fail.version_count == 0
        assert status_after_fail.latest_execution is not None
        assert status_after_fail.latest_execution.status == "failed"
        assert status_after_fail.latest_execution.error_type == "ProviderTransientError"

        # Recover cleanly once provider is healthy
        flaky.should_fail = False
        v1 = asyncio.run(orch.generate_concepts(project.id, agent))
        assert v1.version_number == 1

        status_after_recover = orch.get_workflow_status(project.id)
        assert status_after_recover.status == ProjectStatus.CONCEPTS_READY_FOR_REVIEW
        assert status_after_recover.latest_execution is not None
        assert status_after_recover.latest_execution.status == "succeeded"
    finally:
        engine.dispose()
