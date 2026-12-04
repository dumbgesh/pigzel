"""OpenRouter LLM Provider adapter using httpx.AsyncClient."""

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any

import httpx
from pydantic import SecretStr

from ...core.exceptions import (
    ProviderConfigError,
    ProviderResponseError,
    ProviderTransientError,
)
from .base import LLMRequest, LLMTextResponse

logger = logging.getLogger(__name__)

DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


class OpenRouterLLMProvider:
    """Asynchronous OpenRouter Chat Completions adapter implementing LLMProvider."""

    provider_name = "openrouter"
    is_mock = False

    def __init__(
        self,
        *,
        api_key: SecretStr | str,
        model: str,
        base_url: str = DEFAULT_OPENROUTER_BASE_URL,
        timeout_seconds: float = 60.0,
        max_retries: int = 2,
        backoff_base_seconds: float = 0.5,
        http_client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        raw_key = api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
        if not raw_key or not raw_key.strip():
            raise ProviderConfigError("OpenRouter API key must not be empty.")
        if not model or not model.strip():
            raise ProviderConfigError("OpenRouter model must not be empty.")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")

        self._api_key = raw_key.strip()
        self._model = model.strip()
        self._base_url = base_url.strip().rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds
        self._sleep = sleep_fn

        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(timeout=timeout_seconds)
            self._owns_client = True

    def __repr__(self) -> str:
        return (
            f"OpenRouterLLMProvider(model={self._model!r}, base_url={self._base_url!r}, "
            "api_key='***')"
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP client if owned by this provider instance."""
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "OpenRouterLLMProvider":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _build_payload(self, request: LLMRequest, model_name: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": request.user_prompt},
            ],
            "temperature": request.temperature,
        }
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if request.response_format == "json_object":
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _handle_error_status(self, status_code: int) -> None:
        if status_code in (401, 403):
            raise ProviderConfigError(
                f"OpenRouter authentication failed (HTTP {status_code}). "
                "Verify PIGZEL_LLM_API_KEY."
            )
        if status_code == 402:
            raise ProviderConfigError(
                "OpenRouter billing or credit limit error (HTTP 402). "
                "Check your OpenRouter account credits."
            )
        if status_code == 429:
            raise ProviderTransientError("OpenRouter rate limit exceeded (HTTP 429).")
        if status_code == 408 or status_code >= 500:
            raise ProviderTransientError(f"OpenRouter temporary server error (HTTP {status_code}).")
        raise ProviderResponseError(f"OpenRouter rejected the request (HTTP {status_code}).")

    def _extract_content(self, data: Any, fallback_model: str) -> tuple[str, str]:
        if not isinstance(data, dict):
            raise ProviderResponseError("OpenRouter response body must be a JSON object.")

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError("OpenRouter response contained no choices.")

        first = choices[0]
        if not isinstance(first, dict):
            raise ProviderResponseError("OpenRouter choice entry is malformed.")

        message = first.get("message")
        if not isinstance(message, dict):
            raise ProviderResponseError("OpenRouter choice is missing message object.")

        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ProviderResponseError("OpenRouter response message content is empty.")

        resolved_model = data.get("model")
        if not isinstance(resolved_model, str) or not resolved_model.strip():
            resolved_model = fallback_model

        return content, resolved_model

    async def generate(self, request: LLMRequest) -> LLMTextResponse:
        """Send a Chat Completions request to OpenRouter with bounded transient retries."""
        model_name = (request.model or self._model).strip()
        url = f"{self._base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = self._build_payload(request, model_name)

        last_transient: ProviderTransientError | None = None

        for attempt in range(self._max_retries + 1):
            try:
                response = await self._client.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=self._timeout_seconds,
                )

                if response.status_code >= 400:
                    self._handle_error_status(response.status_code)

                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderResponseError("OpenRouter returned invalid JSON.") from exc

                content, resolved_model = self._extract_content(data, model_name)
                return LLMTextResponse(
                    raw_text=content,
                    provider_name=self.provider_name,
                    model_name=resolved_model,
                    is_mock=self.is_mock,
                )

            except ProviderTransientError as exc:
                last_transient = exc
                if attempt < self._max_retries:
                    delay = self._backoff_base_seconds * (2**attempt)
                    logger.warning(
                        "OpenRouter transient failure (attempt %d/%d): %s; retrying in %.2fs",
                        attempt + 1,
                        self._max_retries + 1,
                        exc,
                        delay,
                    )
                    await self._sleep(delay)
                    continue
                raise

            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                transient = ProviderTransientError(
                    f"OpenRouter network or timeout failure ({type(exc).__name__})."
                )
                last_transient = transient
                if attempt < self._max_retries:
                    delay = self._backoff_base_seconds * (2**attempt)
                    logger.warning(
                        "OpenRouter connection/timeout failure (attempt %d/%d): %s; retrying in %.2fs",
                        attempt + 1,
                        self._max_retries + 1,
                        type(exc).__name__,
                        delay,
                    )
                    await self._sleep(delay)
                    continue
                raise transient from exc

            except httpx.HTTPError as exc:
                raise ProviderResponseError(
                    f"OpenRouter HTTP client error ({type(exc).__name__})."
                ) from exc

        # Defensive fallback; loop either returns or raises above.
        raise last_transient or ProviderTransientError("OpenRouter request failed.")
