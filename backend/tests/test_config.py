"""Tests for deterministic project-root .env resolution and precedence."""

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.core.config import DEFAULT_ENV_FILE, PROJECT_ROOT, Settings


def test_default_env_file_resolves_to_project_root_regardless_of_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = PROJECT_ROOT / ".env"
    assert DEFAULT_ENV_FILE == expected
    assert Settings.model_config["env_file"] == expected

    for cwd in (PROJECT_ROOT, PROJECT_ROOT / "backend", tmp_path):
        monkeypatch.chdir(cwd)
        assert Path(Settings.model_config["env_file"]) == expected


def test_env_file_loads_identically_across_working_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_root = tmp_path / "repo"
    (fake_root / "backend").mkdir(parents=True)
    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()

    env_path = fake_root / ".env"
    env_path.write_text(
        "\n".join(
            [
                "PIGZEL_LLM_PROVIDER=openrouter",
                "PIGZEL_LLM_API_KEY=sk-or-test-dummy-key",
                "PIGZEL_LLM_MODEL=z-ai/glm-5.3-flash",
                "PIGZEL_LLM_BASE_URL=https://openrouter.ai/api/v1",
            ]
        ),
        encoding="utf-8",
    )

    for key in (
        "PIGZEL_LLM_PROVIDER",
        "PIGZEL_LLM_API_KEY",
        "PIGZEL_LLM_MODEL",
        "PIGZEL_LLM_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    results = []
    for cwd in (fake_root, fake_root / "backend", other_dir):
        monkeypatch.chdir(cwd)
        s = Settings(_env_file=env_path)
        results.append(
            (
                s.llm_provider,
                s.llm_model,
                s.llm_base_url,
                s.llm_api_key.get_secret_value() if s.llm_api_key else None,
            )
        )

    assert len(set(results)) == 1
    assert results[0] == (
        "openrouter",
        "z-ai/glm-5.3-flash",
        "https://openrouter.ai/api/v1",
        "sk-or-test-dummy-key",
    )


def test_environment_variables_override_env_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "PIGZEL_LLM_PROVIDER=mock",
                "PIGZEL_LLM_MODEL=mock-creative-v1",
                "PIGZEL_LLM_API_KEY=sk-from-file",
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("PIGZEL_LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("PIGZEL_LLM_MODEL", "qwen/qwen3.7-flash")
    monkeypatch.setenv("PIGZEL_LLM_API_KEY", "sk-from-env")

    s = Settings(_env_file=env_path)
    assert s.llm_provider == "openrouter"
    assert s.llm_model == "qwen/qwen3.7-flash"
    assert s.llm_api_key is not None
    assert s.llm_api_key.get_secret_value() == "sk-from-env"


def test_missing_env_file_allows_startup_with_defaults_or_env_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_env = tmp_path / "does-not-exist.env"
    for key in ("PIGZEL_LLM_PROVIDER", "PIGZEL_LLM_API_KEY", "PIGZEL_LLM_MODEL"):
        monkeypatch.delenv(key, raising=False)

    default_settings = Settings(_env_file=missing_env)
    assert default_settings.llm_provider == "mock"
    assert default_settings.llm_model == "mock-creative-v1"

    from app.main import create_app

    app = create_app(settings=default_settings)
    with TestClient(app) as client:
        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        assert resp.json()["llm_provider"] == "mock"
