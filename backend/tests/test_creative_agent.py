"""Tests for CreativeIntelligenceAgent and LLM Model Gateway."""

import asyncio
import json
import pytest
from pydantic import ValidationError

from app.agents.creative.agent import CreativeIntelligenceAgent, _extract_json_text
from app.core.config import Settings
from app.core.exceptions import (
    AgentOutputValidationError,
    ProviderConfigError,
    ProviderTransientError,
)
from app.model_gateway.llm.base import LLMRequest, LLMTextResponse
from app.model_gateway.llm.factory import get_llm_provider
from app.model_gateway.llm.mock_provider import MockLLMProvider
from app.schemas.creative import CreativeBrief, VideoFormat


class _StubProvider:
    """Configurable stub LLMProvider for testing retries and error handling."""

    provider_name = "stub"
    is_mock = True

    def __init__(self, responses: list[str | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[LLMRequest] = []

    async def generate(self, request: LLMRequest) -> LLMTextResponse:
        self.calls.append(request)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return LLMTextResponse(
            raw_text=item,
            provider_name=self.provider_name,
            model_name="stub-v1",
            is_mock=True,
        )


@pytest.mark.parametrize(
    "video_type",
    [
        VideoFormat.AD,
        VideoFormat.EXPLAINER,
        VideoFormat.SOCIAL,
        VideoFormat.PROMO,
        VideoFormat.SHORT_FILM,
        VideoFormat.BRAND_FILM,
        VideoFormat.CUSTOM,
    ],
)
def test_agent_with_mock_provider_supports_all_video_formats(video_type: VideoFormat) -> None:
    import asyncio

    agent = CreativeIntelligenceAgent(llm_provider=MockLLMProvider())
    brief = CreativeBrief(
        video_type=video_type,
        idea="Tell the story of an independent bookstore surviving a digital shift.",
        desired_duration_seconds=60,
    )

    result = asyncio.run(agent.run(brief))

    assert len(result.concepts) == 3
    assert len({c.id for c in result.concepts}) == 3
    assert len({c.title for c in result.concepts}) == 3
    assert result.recommended_concept_id in {c.id for c in result.concepts}
    assert result.direction.selected_concept_id == result.recommended_concept_id
    assert result.provider_name == "mock"
    assert result.is_mock is True


def test_agent_retries_and_recovers_from_invalid_model_response() -> None:
    import asyncio

    mock_valid = asyncio.run(
        MockLLMProvider().generate(
            LLMRequest(
                system_prompt="sys",
                user_prompt="usr",
                metadata={"video_type": "explainer", "idea_preview": "test"},
            )
        )
    ).raw_text

    # First response is invalid JSON, second response is fenced valid JSON
    stub = _StubProvider(["not valid json", f"```json\n{mock_valid}\n```"])
    agent = CreativeIntelligenceAgent(llm_provider=stub, max_retries=2)
    brief = CreativeBrief(idea="Explain quantum computing using everyday analogies.")

    result = asyncio.run(agent.run(brief))

    assert len(result.concepts) == 3
    assert len(stub.calls) == 2
    assert "failed schema validation" in stub.calls[1].user_prompt


def test_agent_raises_validation_error_when_retries_exhausted() -> None:
    import asyncio

    bad_payload = json.dumps({"concepts": [], "recommended_concept_id": "x"})
    stub = _StubProvider(["{broken", bad_payload, "{still broken"])
    agent = CreativeIntelligenceAgent(llm_provider=stub, max_retries=2)
    brief = CreativeBrief(idea="Create a short film about a lighthouse keeper.")

    with pytest.raises(AgentOutputValidationError):
        asyncio.run(agent.run(brief))

    assert len(stub.calls) == 3


def test_agent_propagates_provider_transient_error() -> None:
    import asyncio

    stub = _StubProvider([ProviderTransientError("Upstream timeout")])
    agent = CreativeIntelligenceAgent(llm_provider=stub)
    brief = CreativeBrief(idea="Create a 30-second promo for a community bike workshop.")

    with pytest.raises(ProviderTransientError):
        asyncio.run(agent.run(brief))


def test_factory_rejects_unknown_provider() -> None:
    settings = Settings(_env_file=None, llm_provider="unknown_vendor")
    with pytest.raises(ProviderConfigError):
        get_llm_provider(settings)


def test_agent_rejects_negative_max_retries() -> None:
    with pytest.raises(ValueError):
        CreativeIntelligenceAgent(llm_provider=MockLLMProvider(), max_retries=-1)


def test_agent_forwards_aspect_ratio_and_language_metadata() -> None:
    import asyncio

    stub = _StubProvider(["not json"])
    agent = CreativeIntelligenceAgent(llm_provider=stub, max_retries=0)
    brief = CreativeBrief(
        idea="Create a vertical reel for a pottery studio.",
        aspect_ratio="9:16",
        language="es",
    )

    with pytest.raises(AgentOutputValidationError):
        asyncio.run(agent.run(brief))

    assert stub.calls[0].metadata["aspect_ratio"] == "9:16"
    assert stub.calls[0].metadata["language"] == "es"


def test_llm_request_new_fields_and_mock_provider_compatibility() -> None:
    default_req = LLMRequest(system_prompt="sys", user_prompt="usr")
    assert default_req.response_format == "text"
    assert default_req.max_tokens is None

    json_req = LLMRequest(
        system_prompt="sys",
        user_prompt="usr",
        response_format="json_object",
        max_tokens=1024,
        metadata={"video_type": "explainer", "idea_preview": "solar"},
    )
    assert json_req.response_format == "json_object"
    assert json_req.max_tokens == 1024

    with pytest.raises(ValidationError):
        LLMRequest(system_prompt="sys", user_prompt="usr", max_tokens=0)

    res = asyncio.run(MockLLMProvider().generate(json_req))
    assert res.is_mock is True
    assert json.loads(res.raw_text)["recommended_concept_id"] == "concept_1"


@pytest.mark.parametrize(
    "raw_text",
    [
        '{"a": 1, "nested": {"b": [1, 2]}}',
        '```json\n{"a": 1, "nested": {"b": [1, 2]}}\n```',
        '```\n{"a": 1, "nested": {"b": [1, 2]}}\n```',
        'Here is your response:\n\n```json\n{"a": 1, "nested": {"b": [1, 2]}}\n```\n\nHope this helps!',
        '  \nSure! {"a": 1, "nested": {"b": [1, 2]}} Let me know if you need edits.\n',
    ],
)
def test_extract_json_text_handles_plain_fenced_prose_and_nested(raw_text: str) -> None:
    extracted = _extract_json_text(raw_text)
    parsed = json.loads(extracted)
    assert parsed == {"a": 1, "nested": {"b": [1, 2]}}


def test_extract_json_text_fails_on_malformed_or_missing_json() -> None:
    with pytest.raises(json.JSONDecodeError):
        _extract_json_text('Here is broken JSON: {"a": {"b": 1}')

    missing = _extract_json_text("No JSON object was returned.")
    with pytest.raises(json.JSONDecodeError):
        json.loads(missing)


def test_agent_lowers_temperature_and_sets_json_mode_on_repair_retries() -> None:
    mock_valid = asyncio.run(
        MockLLMProvider().generate(
            LLMRequest(
                system_prompt="sys",
                user_prompt="usr",
                metadata={"video_type": "explainer", "idea_preview": "test"},
            )
        )
    ).raw_text

    bad_schema = json.dumps({"concepts": [], "recommended_concept_id": "x"})
    stub = _StubProvider([bad_schema, f"Here is the fixed output:\n{mock_valid}"])
    agent = CreativeIntelligenceAgent(llm_provider=stub, max_retries=2)
    brief = CreativeBrief(idea="Explain how heat pumps warm homes efficiently.")

    result = asyncio.run(agent.run(brief))

    assert len(result.concepts) == 3
    assert len(stub.calls) == 2
    assert stub.calls[0].temperature == 0.7
    assert stub.calls[1].temperature == 0.2
    assert stub.calls[0].response_format == "json_object"
    assert stub.calls[1].response_format == "json_object"
    assert "- concepts:" in stub.calls[1].user_prompt
