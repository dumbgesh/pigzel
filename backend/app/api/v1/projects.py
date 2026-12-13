"""Gate 1 Project & Workflow API v1 endpoints."""

from fastapi import APIRouter, Body, Depends, Request, status

from ...agents.creative.agent import CreativeIntelligenceAgent
from ...orchestrator.workflow import WorkflowOrchestrator
from ...schemas.creative import CreativeBrief
from ...schemas.workflow import (
    ApprovalRead,
    ApproveDirectionRequest,
    GenerateRequest,
    ProjectCreateRequest,
    ProjectRead,
    ProjectVersionRead,
    RecoverRequest,
    RevisionRequest,
    WorkflowStatusRead,
)
from .creative import get_creative_agent

router = APIRouter(prefix="/projects", tags=["projects"])


def get_orchestrator(request: Request) -> WorkflowOrchestrator:
    """Resolve the application WorkflowOrchestrator bound to app.state.session_factory."""
    return WorkflowOrchestrator(request.app.state.session_factory)


@router.post("", response_model=ProjectRead, status_code=status.HTTP_201_CREATED)
def create_project(
    payload: ProjectCreateRequest,
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> ProjectRead:
    """Create a new Pigzel project."""
    return orchestrator.create_project(title=payload.title, mode=payload.mode)


@router.get("/{project_id}", response_model=ProjectRead)
def get_project(
    project_id: str,
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> ProjectRead:
    """Retrieve a project by ID."""
    return orchestrator.get_project(project_id)


@router.post("/{project_id}/brief", response_model=ProjectRead)
def submit_brief(
    project_id: str,
    brief: CreativeBrief,
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> ProjectRead:
    """Submit or update a project's CreativeBrief."""
    return orchestrator.submit_brief(project_id, brief)


@router.post(
    "/{project_id}/generate",
    response_model=ProjectVersionRead,
    status_code=status.HTTP_201_CREATED,
)
async def generate_concepts(
    project_id: str,
    payload: GenerateRequest | None = Body(default=None),
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
    agent: CreativeIntelligenceAgent = Depends(get_creative_agent),
) -> ProjectVersionRead:
    """Generate initial creative concepts and direction for a project."""
    idem_key = payload.idempotency_key if payload else None
    return await orchestrator.generate_concepts(
        project_id,
        agent,
        is_regeneration=False,
        idempotency_key=idem_key,
    )


@router.post(
    "/{project_id}/regenerate",
    response_model=ProjectVersionRead,
    status_code=status.HTTP_201_CREATED,
)
async def regenerate_concepts(
    project_id: str,
    payload: GenerateRequest | None = Body(default=None),
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
    agent: CreativeIntelligenceAgent = Depends(get_creative_agent),
) -> ProjectVersionRead:
    """Regenerate a new version incorporating pending revision feedback."""
    idem_key = payload.idempotency_key if payload else None
    return await orchestrator.generate_concepts(
        project_id,
        agent,
        is_regeneration=True,
        idempotency_key=idem_key,
    )


@router.get("/{project_id}/versions", response_model=list[ProjectVersionRead])
def list_versions(
    project_id: str,
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> list[ProjectVersionRead]:
    """Retrieve all immutable versions for a project."""
    return orchestrator.list_versions(project_id)


@router.post(
    "/{project_id}/versions/{version_id}/revision",
    response_model=ApprovalRead,
    status_code=status.HTTP_201_CREATED,
)
def request_revision(
    project_id: str,
    version_id: str,
    payload: RevisionRequest,
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> ApprovalRead:
    """Submit revision feedback on an eligible active version."""
    return orchestrator.request_revision(
        project_id,
        version_id,
        feedback=payload.feedback,
        actor=payload.actor,
        idempotency_key=payload.idempotency_key,
    )


@router.post(
    "/{project_id}/versions/{version_id}/approve",
    response_model=ApprovalRead,
    status_code=status.HTTP_201_CREATED,
)
def approve_direction(
    project_id: str,
    version_id: str,
    payload: ApproveDirectionRequest | None = Body(default=None),
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> ApprovalRead:
    """Approve an eligible version's creative direction."""
    resolved = payload or ApproveDirectionRequest()
    return orchestrator.approve_direction(
        project_id,
        version_id,
        selected_concept_id=resolved.selected_concept_id,
        feedback=resolved.feedback,
        actor=resolved.actor,
        idempotency_key=resolved.idempotency_key,
    )


@router.get("/{project_id}/approvals", response_model=list[ApprovalRead])
def list_approvals(
    project_id: str,
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> list[ApprovalRead]:
    """Retrieve append-only approval and revision history for a project."""
    return orchestrator.list_approvals(project_id)


@router.get("/{project_id}/status", response_model=WorkflowStatusRead)
def get_workflow_status(
    project_id: str,
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> WorkflowStatusRead:
    """Retrieve current workflow status, allowed transitions, and latest execution."""
    return orchestrator.get_workflow_status(project_id)


@router.post("/{project_id}/recover", response_model=ProjectRead)
def recover_project(
    project_id: str,
    payload: RecoverRequest | None = Body(default=None),
    orchestrator: WorkflowOrchestrator = Depends(get_orchestrator),
) -> ProjectRead:
    """Recover a project stuck in generation_pending or regeneration_pending."""
    resolved = payload or RecoverRequest()
    return orchestrator.recover_project(project_id, force=resolved.force)
