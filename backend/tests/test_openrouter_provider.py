"""Offline tests for OpenRouterLLMProvider, factory selection, and HTTP client lifecycle."""

import asyncio
import json

from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr
import pytest

from app.core.config import Settings
from app.core.exceptions import (
    ProviderConfigError,
    ProviderResponseError,
    ProviderTransientError,
)
from app.main import create_app
from app.model_gateway.llm.base import LLMRequest
from app.model_gateway.llm.factory import get_llm_provider
from app.model_gateway.llm.mock_provider import MockLLMProvider
from app.model_gateway.llm.openrouter_provider import OpenRouterLLMProvider

_TEST_KEY = "sk-or-test-secret-do-not-leak"


def _make_provider(
    handler,
    *,
    model: str = "meta-llama/llama-3.3-70b-instruct",
    max_retries: int = 2,
    sleep_log: list[float] | None = None,
) -> OpenRouterLLMProvider:
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)

    async def fake_sleep(seconds: float) -> None:
        if sleep_log is not None:
            sleep_log.append(seconds)

    return OpenRouterLLMProvider(
        api_key=SecretStr(_TEST_KEY),
        model=model,
        max_retries=max_retries,
        backoff_base_seconds=0.5,
        http_client=client,
        sleep_fn=fake_sleep,
    )


def test_openrouter_successful_text_and_json_responses_and_request_shape() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "content_type": request.headers.get("content-type"),
                "body": body,
            }
        )
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
            },
        )

    provider = _make_provider(handler)

    text_res = asyncio.run(
        provider.generate(
            LLMRequest(
                system_prompt="You are helpful.",
                user_prompt="Say hi.",
                temperature=0.4,
            )
        )
    )
    assert text_res.raw_text == '{"ok": true}'
    assert text_res.provider_name == "openrouter"
    assert text_res.model_name == "meta-llama/llama-3.3-70b-instruct"
    assert text_res.is_mock is False

    json_res = asyncio.run(
        provider.generate(
            LLMRequest(
                system_prompt="Return JSON.",
                user_prompt="Generate.",
                temperature=0.2,
                response_format="json_object",
                max_tokens=512,
                model="qwen/qwen-2.5-72b-instruct",
            )
        )
    )
    assert json_res.model_name == "qwen/qwen-2.5-72b-instruct"

    assert captured[0]["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured[0]["auth"] == f"Bearer {_TEST_KEY}"
    assert captured[0]["content_type"] == "application/json"
    assert "response_format" not in captured[0]["body"]
    assert "max_tokens" not in captured[0]["body"]

    assert captured[1]["body"]["model"] == "qwen/qwen-2.5-72b-instruct"
    assert captured[1]["body"]["response_format"] == {"type": "json_object"}
    assert captured[1]["body"]["max_tokens"] == 512
    assert captured[1]["body"]["temperature"] == 0.2


@pytest.mark.parametrize("status_code", [401, 402, 403])
def test_openrouter_auth_and_billing_errors_do_not_retry_or_leak_key(status_code: int) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, json={"error": {"message": "Denied"}})

    provider = _make_provider(handler, max_retries=2)
    with pytest.raises(ProviderConfigError) as exc_info:
        asyncio.run(provider.generate(LLMRequest(system_prompt="s", user_prompt="u")))

    assert calls == 1
    assert _TEST_KEY not in str(exc_info.value)
    assert _TEST_KEY not in repr(provider)


@pytest.mark.parametrize("status_code", [408, 429, 500, 502, 503])
def test_openrouter_transient_errors_retry_with_exponential_backoff(status_code: int) -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, json={"error": "temporary"})

    provider = _make_provider(handler, max_retries=2, sleep_log=sleeps)
    with pytest.raises(ProviderTransientError):
        asyncio.run(provider.generate(LLMRequest(system_prompt="s", user_prompt="u")))

    assert calls == 3
    assert sleeps == [0.5, 1.0]


def test_openrouter_recovers_after_transient_timeout_and_connect_errors() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        if attempts == 2:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "recovered"}}]},
        )

    provider = _make_provider(handler, max_retries=2, sleep_log=sleeps)
    res = asyncio.run(provider.generate(LLMRequest(system_prompt="s", user_prompt="u")))

    assert res.raw_text == "recovered"
    assert attempts == 3
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"error": "bad request"}),
        httpx.Response(200, text="not-json"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]}),
        httpx.Response(200, json={"choices": [{"message": {}}]}),
    ],
)
def test_openrouter_malformed_or_empty_responses_raise_without_retry(
    response: httpx.Response,
) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return response

    provider = _make_provider(handler, max_retries=2)
    with pytest.raises(ProviderResponseError):
        asyncio.run(provider.generate(LLMRequest(system_prompt="s", user_prompt="u")))

    assert calls == 1


def test_openrouter_client_lifecycle_and_fastapi_lifespan() -> None:
    # Owned client closes on context exit
    async def _run_owned() -> bool:
        async with OpenRouterLLMProvider(
            api_key=SecretStr(_TEST_KEY),
            model="meta-llama/llama-3.3-70b-instruct",
        ) as owned:
            return owned._client.is_closed

    assert asyncio.run(_run_owned()) is False

    # External client is NOT closed by provider.aclose()
    external_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={"choices": [{"message": {"content": "ok"}}]},
            )
        )
    )

    async def _run_external() -> bool:
        provider = OpenRouterLLMProvider(
            api_key=SecretStr(_TEST_KEY),
            model="meta-llama/llama-3.3-70b-instruct",
            http_client=external_client,
        )
        await provider.aclose()
        closed = external_client.is_closed
        await external_client.aclose()
        return closed

    assert asyncio.run(_run_external()) is False

    # FastAPI lifespan creates and closes owned http_client on shutdown
    app = create_app(settings=Settings(env="test", llm_provider="mock", log_level="WARNING"))
    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200
        managed_client = app.state.http_client
        assert managed_client.is_closed is False
    assert managed_client.is_closed is True


def test_factory_selects_mock_and_openrouter_and_validates_config() -> None:
    mock_provider = get_llm_provider(Settings(_env_file=None, llm_provider="mock"))
    assert isinstance(mock_provider, MockLLMProvider)

    with pytest.raises(ProviderConfigError):
        get_llm_provider(
            Settings(_env_file=None, llm_provider="openrouter", llm_model="qwen/qwen-2.5-72b-instruct")
        )

    with pytest.raises(ProviderConfigError):
        get_llm_provider(
            Settings(
                _env_file=None,
                llm_provider="openrouter",
                llm_api_key=SecretStr(_TEST_KEY),
            )
        )

    or_provider = get_llm_provider(
        Settings(
            _env_file=None,
            llm_provider="openrouter",
            llm_api_key=SecretStr(_TEST_KEY),
            llm_model="meta-llama/llama-3.3-70b-instruct",
        )
    )
    assert isinstance(or_provider, OpenRouterLLMProvider)
    asyncio.run(or_provider.aclose())
