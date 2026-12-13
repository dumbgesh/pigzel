"""Adversarial reliability, concurrency, idempotency, and crash-recovery tests."""

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.agents.creative.agent import CreativeIntelligenceAgent
from app.api.v1.creative import get_creative_agent
from app.core.config import Settings
from app.core.exceptions import (
    ConflictError,
    InvalidStateTransitionError,
    ResourceNotFoundError,
)
from app.main import create_app
from app.model_gateway.llm.base import LLMRequest, LLMTextResponse
from app.model_gateway.llm.mock_provider import MockLLMProvider
from app.orchestrator.state_machine import ProjectStatus
from app.orchestrator.workflow import WorkflowOrchestrator
from app.schemas.creative import CreativeBrief
from app.storage.database import create_db_engine, create_session_factory
from app.storage.models import (
    ApprovalModel,
    Base,
    ProjectModel,
    ProjectVersionModel,
    WorkflowExecutionModel,
)


def _setup_db(tmp_path: Path, name: str = "adv.sqlite"):
    db_url = f"sqlite:///{(tmp_path / name).as_posix()}"
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    return db_url, engine, factory


def _make_client(db_url: str, *, agent: CreativeIntelligenceAgent | None = None) -> TestClient:
    settings = Settings(
        _env_file=None,
        env="test",
        llm_provider="mock",
        database_url=db_url,
        log_level="WARNING",
    )
    app = create_app(settings=settings)
    if agent is not None:
        app.dependency_overrides[get_creative_agent] = lambda: agent
    return TestClient(app)


def test_idempotency_key_reuse_with_different_payload_rejected(tmp_path: Path) -> None:
    db_url, engine, _ = _setup_db(tmp_path, "idem_mismatch.sqlite")
    try:
        with _make_client(db_url) as client:
            pid = client.post("/api/v1/projects", json={"title": "Idem Test"}).json()["id"]
            client.post(
                f"/api/v1/projects/{pid}/brief",
                json={"idea": "Explain geothermal home heating."},
            )

            v1 = client.post(
                f"/api/v1/projects/{pid}/generate",
                json={"idempotency_key": "shared-key"},
            )
            assert v1.status_code == 201
            v1_id = v1.json()["id"]

            # Reusing same key for identical generate retry succeeds (lost response recovery)
            v1_retry = client.post(
                f"/api/v1/projects/{pid}/generate",
                json={"idempotency_key": "shared-key"},
            )
            assert v1_retry.status_code == 201
            assert v1_retry.json()["id"] == v1_id

            # Request revision with key rev-k1
            rev_ok = client.post(
                f"/api/v1/projects/{pid}/versions/{v1_id}/revision",
                json={"feedback": "Make tone warmer.", "idempotency_key": "rev-k1"},
            )
            assert rev_ok.status_code == 201

            # Reusing rev-k1 with different feedback fails with 409
            rev_mismatch = client.post(
                f"/api/v1/projects/{pid}/versions/{v1_id}/revision",
                json={"feedback": "Completely different feedback.", "idempotency_key": "rev-k1"},
            )
            assert rev_mismatch.status_code == 409

            # Reusing generate key 'shared-key' for regenerate fails with 409
            regen_reuse = client.post(
                f"/api/v1/projects/{pid}/regenerate",
                json={"idempotency_key": "shared-key"},
            )
            assert regen_reuse.status_code == 409

            # Regenerate cleanly with fresh key, then test idempotent retry & approval mismatch
            v2_resp = client.post(
                f"/api/v1/projects/{pid}/regenerate",
                json={"idempotency_key": "regen-k2"},
            )
            assert v2_resp.status_code == 201
            v2_id = v2_resp.json()["id"]

            v2_retry = client.post(
                f"/api/v1/projects/{pid}/regenerate",
                json={"idempotency_key": "regen-k2"},
            )
            assert v2_retry.status_code == 201
            assert v2_retry.json()["id"] == v2_id

            app_ok = client.post(
                f"/api/v1/projects/{pid}/versions/{v2_id}/approve",
                json={"selected_concept_id": "concept_1", "idempotency_key": "app-k1"},
            )
            assert app_ok.status_code == 201

            # Identical retry returns same approval
            app_retry = client.post(
                f"/api/v1/projects/{pid}/versions/{v2_id}/approve",
                json={"selected_concept_id": "concept_1", "idempotency_key": "app-k1"},
            )
            assert app_retry.status_code == 201
            assert app_retry.json()["id"] == app_ok.json()["id"]

            # Different selected_concept_id with same key fails with 409
            app_mismatch = client.post(
                f"/api/v1/projects/{pid}/versions/{v2_id}/approve",
                json={"selected_concept_id": "concept_2", "idempotency_key": "app-k1"},
            )
            assert app_mismatch.status_code == 409
    finally:
        engine.dispose()


def test_simultaneous_generation_requests_blocked_deterministically(tmp_path: Path) -> None:
    _, engine, factory = _setup_db(tmp_path, "concurrent_gen.sqlite")
    orch = WorkflowOrchestrator(factory)

    async def _run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        class _GatedProvider:
            provider_name = "gated"
            is_mock = True

            async def generate(self, request: LLMRequest) -> LLMTextResponse:
                nonlocal calls
                calls += 1
                started.set()
                await release.wait()
                return await MockLLMProvider().generate(request)

        agent = CreativeIntelligenceAgent(llm_provider=_GatedProvider())
        p = orch.create_project(title="Concurrent Gen")
        orch.submit_brief(p.id, CreativeBrief(idea="Explain ocean thermal energy."))

        task1 = asyncio.create_task(orch.generate_concepts(p.id, agent, idempotency_key="k-sim"))
        await started.wait()

        # Second simultaneous request while first is pending must be rejected without calling LLM
        with pytest.raises(InvalidStateTransitionError):
            await orch.generate_concepts(p.id, agent, idempotency_key="k-sim")

        assert calls == 1
        release.set()
        v1 = await task1
        assert v1.version_number == 1

    try:
        asyncio.run(_run())
    finally:
        engine.dispose()


def test_concurrent_approval_and_revision_race_only_one_wins(tmp_path: Path) -> None:
    _, engine, factory = _setup_db(tmp_path, "race_approve_rev.sqlite")
    orch = WorkflowOrchestrator(factory)

    try:
        p = orch.create_project(title="Race Test")
        orch.submit_brief(p.id, CreativeBrief(idea="Explain sodium-ion batteries."))
        v1 = asyncio.run(
            orch.generate_concepts(p.id, CreativeIntelligenceAgent(llm_provider=MockLLMProvider()))
        )

        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def _do_approve() -> None:
            barrier.wait()
            try:
                orch.approve_direction(p.id, v1.id)
                with lock:
                    outcomes.append("approved")
            except (ConflictError, InvalidStateTransitionError):
                with lock:
                    outcomes.append("conflict")

        def _do_revise() -> None:
            barrier.wait()
            try:
                orch.request_revision(p.id, v1.id, feedback="Change pacing.")
                with lock:
                    outcomes.append("revised")
            except (ConflictError, InvalidStateTransitionError):
                with lock:
                    outcomes.append("conflict")

        t1 = threading.Thread(target=_do_approve)
        t2 = threading.Thread(target=_do_revise)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert sorted(outcomes) in (["approved", "conflict"], ["conflict", "revised"])
        assert len(orch.list_approvals(p.id)) == 1
    finally:
        engine.dispose()


def test_cancelled_generation_marks_failed_and_prevents_stuck_project(tmp_path: Path) -> None:
    _, engine, factory = _setup_db(tmp_path, "cancelled.sqlite")
    orch = WorkflowOrchestrator(factory)

    async def _run() -> None:
        started = asyncio.Event()

        class _SlowProvider:
            provider_name = "slow"
            is_mock = True

            async def generate(self, request: LLMRequest) -> LLMTextResponse:
                started.set()
                await asyncio.sleep(10)
                return await MockLLMProvider().generate(request)

        p = orch.create_project(title="Cancel Test")
        orch.submit_brief(p.id, CreativeBrief(idea="Explain community micro-hydro power."))
        agent = CreativeIntelligenceAgent(llm_provider=_SlowProvider())

        task = asyncio.create_task(orch.generate_concepts(p.id, agent))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        status = orch.get_workflow_status(p.id)
        assert status.status == ProjectStatus.GENERATION_FAILED
        assert status.latest_execution is not None
        assert status.latest_execution.status == "failed"
        assert status.latest_execution.error_type == "CancelledError"

        # Can safely recover and succeed after cancellation
        v1 = await orch.generate_concepts(
            p.id, CreativeIntelligenceAgent(llm_provider=MockLLMProvider())
        )
        assert v1.version_number == 1

    try:
        asyncio.run(_run())
    finally:
        engine.dispose()


def test_crash_lease_recovery_blocks_active_lease_and_blocks_orphaned_worker(
    tmp_path: Path,
) -> None:
    db_url, engine, factory = _setup_db(tmp_path, "crash_lease.sqlite")
    orch = WorkflowOrchestrator(factory, lease_seconds=60.0)

    try:
        p = orch.create_project(title="Crash Lease")
        orch.submit_brief(p.id, CreativeBrief(idea="Explain regenerative seaweed farming."))

        # Simulate crashed process that left project in generation_pending with active lease
        with factory() as session, session.begin():
            proj = session.get(ProjectModel, p.id)
            assert proj is not None
            proj.status = ProjectStatus.GENERATION_PENDING.value
            proj.row_version = 3
            exec_row = WorkflowExecutionModel(
                project_id=p.id,
                operation="generate",
                status="running",
                worker_id="dead-worker",
                lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
            )
            session.add(exec_row)
            session.flush()
            exec_id = exec_row.id

        # Non-forced recovery refuses while lease is active
        with pytest.raises(ConflictError):
            orch.recover_project(p.id, force=False)
        assert orch.recover_stale_executions() == 0

        # Expire the lease and recover via API
        with factory() as session, session.begin():
            ex = session.get(WorkflowExecutionModel, exec_id)
            assert ex is not None
            ex.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)

        with _make_client(db_url) as client:
            rec_resp = client.post(f"/api/v1/projects/{p.id}/recover", json={"force": False})
            assert rec_resp.status_code == 200
            assert rec_resp.json()["status"] == "generation_failed"

            # Now generation succeeds cleanly
            gen_resp = client.post(f"/api/v1/projects/{p.id}/generate")
            assert gen_resp.status_code == 201
            assert gen_resp.json()["version_number"] == 1

        # Verify abandoned execution cannot accidentally commit another version
        async def _stale_worker() -> None:
            started = asyncio.Event()
            release = asyncio.Event()

            class _SlowWorkerProvider:
                provider_name = "slow"
                is_mock = True

                async def generate(self, request: LLMRequest) -> LLMTextResponse:
                    started.set()
                    await release.wait()
                    return await MockLLMProvider().generate(request)

            p2 = orch.create_project(title="Orphan Worker")
            orch.submit_brief(p2.id, CreativeBrief(idea="Explain tidal turbines."))
            agent = CreativeIntelligenceAgent(llm_provider=_SlowWorkerProvider())
            task = asyncio.create_task(orch.generate_concepts(p2.id, agent))
            await started.wait()

            # Force-recover while slow worker is still running
            orch.recover_project(p2.id, force=True)
            release.set()

            with pytest.raises(ConflictError):
                await task
            assert orch.list_versions(p2.id) == []

        asyncio.run(_stale_worker())
    finally:
        engine.dispose()


def test_cross_project_approval_fk_and_version_immutability_enforced(tmp_path: Path) -> None:
    _, engine, factory = _setup_db(tmp_path, "integrity.sqlite")
    orch = WorkflowOrchestrator(factory)

    try:
        p1 = orch.create_project(title="Project One")
        p2 = orch.create_project(title="Project Two")
        orch.submit_brief(p1.id, CreativeBrief(idea="Explain solar windows."))
        orch.submit_brief(p2.id, CreativeBrief(idea="Explain wind kites."))
        agent = CreativeIntelligenceAgent(llm_provider=MockLLMProvider())
        v1_p1 = asyncio.run(orch.generate_concepts(p1.id, agent))
        v1_p2 = asyncio.run(orch.generate_concepts(p2.id, agent))

        # Cannot approve p1 using p2's version via orchestrator
        with pytest.raises(ResourceNotFoundError):
            orch.approve_direction(p1.id, v1_p2.id)

        # DB composite FK rejects approval mixing p1.id and p2's version_id
        with pytest.raises(IntegrityError), factory() as session, session.begin():
            session.add(
                ApprovalModel(
                    project_id=p1.id,
                    project_version_id=v1_p2.id,
                    decision="approved",
                )
            )

        # Approve p1's v1, then verify ORM immutability blocks unlocking or editing output
        orch.approve_direction(p1.id, v1_p1.id)
        with pytest.raises(ConflictError), factory() as session, session.begin():
            ver = session.get(ProjectVersionModel, v1_p1.id)
            assert ver is not None
            ver.is_locked = False

        with pytest.raises(ConflictError), factory() as session, session.begin():
            ver = session.get(ProjectVersionModel, v1_p1.id)
            assert ver is not None
            ver.creative_output = {"tampered": True}

        # Approval rows are append-only and cannot be updated
        with pytest.raises(ConflictError), factory() as session, session.begin():
            app_row = session.query(ApprovalModel).filter_by(project_id=p1.id).first()
            assert app_row is not None
            app_row.feedback = "Tampered approval"
    finally:
        engine.dispose()


def test_unexpected_error_redacts_secrets_and_returns_safe_500(tmp_path: Path) -> None:
    db_url, engine, _ = _setup_db(tmp_path, "secret_redact.sqlite")

    class _LeakyErrorProvider:
        provider_name = "leaky"
        is_mock = True

        async def generate(self, request: LLMRequest) -> LLMTextResponse:
            raise RuntimeError("Upstream failed with Bearer sk-or-secret-token-99999999")

    try:
        agent = CreativeIntelligenceAgent(llm_provider=_LeakyErrorProvider())
        with _make_client(db_url, agent=agent) as client:
            pid = client.post("/api/v1/projects", json={"title": "Redact Test"}).json()["id"]
            client.post(
                f"/api/v1/projects/{pid}/brief",
                json={"idea": "Explain green hydrogen electrolysis."},
            )
            resp = client.post(f"/api/v1/projects/{pid}/generate")
            assert resp.status_code == 500
            assert resp.json() == {"detail": "Internal workflow error."}
            assert "sk-or-secret" not in json.dumps(resp.json())

            status_resp = client.get(f"/api/v1/projects/{pid}/status").json()
            assert status_resp["status"] == "generation_failed"
            err_msg = status_resp["latest_execution"]["error_message"]
            assert "sk-or-secret" not in err_msg
            assert "[REDACTED]" in err_msg
    finally:
        engine.dispose()
