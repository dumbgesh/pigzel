"""Factory for resolving the configured LLM provider."""

import httpx

from ...core.config import Settings
from ...core.exceptions import ProviderConfigError
from .base import LLMProvider
from .mock_provider import MockLLMProvider
from .openrouter_provider import DEFAULT_OPENROUTER_BASE_URL, OpenRouterLLMProvider


def get_llm_provider(
    settings: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> LLMProvider:
    """Instantiate the configured LLM provider from application settings."""
    provider = settings.llm_provider.strip().lower()

    if provider == "mock":
        return MockLLMProvider(model_name=settings.llm_model)

    if provider == "openrouter":
        if settings.llm_api_key is None or not settings.llm_api_key.get_secret_value().strip():
            raise ProviderConfigError(
                "PIGZEL_LLM_API_KEY is required when PIGZEL_LLM_PROVIDER=openrouter."
            )
        model = settings.llm_model.strip()
        if not model or model == "mock-creative-v1":
            raise ProviderConfigError(
                "PIGZEL_LLM_MODEL must be set to a valid OpenRouter model when "
                "PIGZEL_LLM_PROVIDER=openrouter."
            )
        base_url = (settings.llm_base_url or DEFAULT_OPENROUTER_BASE_URL).strip()
        return OpenRouterLLMProvider(
            api_key=settings.llm_api_key,
            model=model,
            base_url=base_url,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            http_client=http_client,
        )

    raise ProviderConfigError(
        f"Unsupported or unconfigured LLM provider '{settings.llm_provider}'. "
        "Supported providers: 'mock', 'openrouter'."
    )
