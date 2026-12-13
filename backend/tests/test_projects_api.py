"""End-to-end API tests for Gate 1 projects, versions, revisions, approvals, and restarts."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.agents.creative.agent import CreativeIntelligenceAgent
from app.api.v1.creative import get_creative_agent
from app.core.config import Settings
from app.core.exceptions import ProviderTransientError
from app.main import create_app
from app.model_gateway.llm.base import LLMRequest, LLMTextResponse
from app.storage.database import create_db_engine
from app.storage.models import Base


def _init_db(db_file: Path) -> str:
    db_url = f"sqlite:///{db_file.as_posix()}"
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return db_url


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


def test_full_gate1_api_lifecycle_and_persistence_across_restart(tmp_path: Path) -> None:
    db_url = _init_db(tmp_path / "api_lifecycle.sqlite")

    with _make_client(db_url) as client:
        # 1. Create project
        p_resp = client.post(
            "/api/v1/projects",
            json={"title": "Vertical Farm Explainer", "mode": "simple"},
        )
        assert p_resp.status_code == 201
        project_id = p_resp.json()["id"]
        assert p_resp.json()["status"] == "project_created"

        # 2. Submit brief
        b_resp = client.post(
            f"/api/v1/projects/{project_id}/brief",
            json={
                "video_type": "explainer",
                "idea": "Explain how vertical farms save 90% of agricultural water.",
                "desired_duration_seconds": 45,
            },
        )
        assert b_resp.status_code == 200
        assert b_resp.json()["status"] == "brief_submitted"

        # 3. Generate v1 (with idempotency key)
        g1_resp = client.post(
            f"/api/v1/projects/{project_id}/generate",
            json={"idempotency_key": "gen-v1"},
        )
        assert g1_resp.status_code == 201
        v1_id = g1_resp.json()["id"]
        assert g1_resp.json()["version_number"] == 1

        # Duplicate idempotent generate returns same v1
        g1_dup = client.post(
            f"/api/v1/projects/{project_id}/generate",
            json={"idempotency_key": "gen-v1"},
        )
        assert g1_dup.status_code == 201
        assert g1_dup.json()["id"] == v1_id

        # 4. Request revision
        rev_resp = client.post(
            f"/api/v1/projects/{project_id}/versions/{v1_id}/revision",
            json={"feedback": "Focus more on city rooftop farms.", "idempotency_key": "rev-1"},
        )
        assert rev_resp.status_code == 201
        assert rev_resp.json()["decision"] == "revision_requested"

        # 5. Regenerate v2
        g2_resp = client.post(
            f"/api/v1/projects/{project_id}/regenerate",
            json={"idempotency_key": "regen-v2"},
        )
        assert g2_resp.status_code == 201
        v2_id = g2_resp.json()["id"]
        assert g2_resp.json()["version_number"] == 2
        assert g2_resp.json()["parent_version_id"] == v1_id

        # 6. Approve v2
        app_resp = client.post(
            f"/api/v1/projects/{project_id}/versions/{v2_id}/approve",
            json={"selected_concept_id": "concept_1", "idempotency_key": "approve-v2"},
        )
        assert app_resp.status_code == 201
        assert app_resp.json()["decision"] == "approved"

    # 7. Simulate application restart with a fresh app + TestClient on same DB
    with _make_client(db_url) as restarted_client:
        proj = restarted_client.get(f"/api/v1/projects/{project_id}").json()
        assert proj["status"] == "direction_approved"
        assert proj["approved_version_id"] == v2_id

        versions = restarted_client.get(f"/api/v1/projects/{project_id}/versions").json()
        assert len(versions) == 2
        assert versions[0]["status"] == "superseded"
        assert versions[1]["status"] == "approved"
        assert versions[1]["is_locked"] is True

        approvals = restarted_client.get(f"/api/v1/projects/{project_id}/approvals").json()
        assert len(approvals) == 2

        status_data = restarted_client.get(f"/api/v1/projects/{project_id}/status").json()
        assert status_data["status"] == "direction_approved"
        assert status_data["version_count"] == 2
        assert status_data["approval_count"] == 2
        assert status_data["allowed_next_states"] == []


def test_api_error_cases_not_found_invalid_transition_and_provider_failure(tmp_path: Path) -> None:
    db_url = _init_db(tmp_path / "api_errors.sqlite")

    class _FailingProvider:
        provider_name = "failing"
        is_mock = True

        async def generate(self, request: LLMRequest) -> LLMTextResponse:
            raise ProviderTransientError("Upstream unavailable")

    with _make_client(db_url, agent=CreativeIntelligenceAgent(llm_provider=_FailingProvider())) as client:
        assert client.get("/api/v1/projects/nonexistent-id").status_code == 404

        pid = client.post("/api/v1/projects", json={"title": "Error Flow"}).json()["id"]

        # Cannot generate before submitting brief
        assert client.post(f"/api/v1/projects/{pid}/generate").status_code == 409

        client.post(
            f"/api/v1/projects/{pid}/brief",
            json={"idea": "Explain how heat pumps save energy in winter."},
        )

        # Provider failure returns 503 and records generation_failed
        fail_resp = client.post(f"/api/v1/projects/{pid}/generate")
        assert fail_resp.status_code == 503

        status_resp = client.get(f"/api/v1/projects/{pid}/status").json()
        assert status_resp["status"] == "generation_failed"
        assert status_resp["latest_execution"]["status"] == "failed"
