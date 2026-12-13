"""Stage 1 — Creative Intelligence Agent implementation."""

import json
import logging

from pydantic import ValidationError

from ...core.exceptions import AgentOutputValidationError
from ...model_gateway.llm.base import LLMProvider, LLMRequest
from ...schemas.creative import (
    CreativeBrief,
    CreativeIntelligencePayload,
    CreativeIntelligenceResult,
)
from .prompts import SYSTEM_PROMPT, build_creative_intelligence_prompt

logger = logging.getLogger(__name__)

_INITIAL_TEMPERATURE = 0.7
_REPAIR_TEMPERATURE = 0.2


def _extract_json_text(raw_text: str) -> str:
    """Extract a JSON object from plain, fenced, or prose-wrapped model output."""
    cleaned = raw_text.strip()
    if not cleaned:
        return cleaned

    start = cleaned.find("{")
    if start == -1:
        return cleaned

    _, end = json.JSONDecoder().raw_decode(cleaned, start)
    return cleaned[start:end]


def _format_validation_error(exc: json.JSONDecodeError | ValidationError) -> str:
    """Format JSON or schema errors into concise, actionable retry feedback."""
    if isinstance(exc, json.JSONDecodeError):
        return f"Invalid JSON syntax at line {exc.lineno}, column {exc.colno}: {exc.msg}"

    lines = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
        lines.append(f"- {loc}: {err.get('msg', 'Invalid value')}")
    return "\n".join(lines)


class CreativeIntelligenceAgent:
    """Generates three distinct creative concepts and a recommended direction from a brief."""

    def __init__(self, llm_provider: LLMProvider, max_retries: int = 2) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self._llm = llm_provider
        self._max_retries = max_retries

    async def run(
        self,
        brief: CreativeBrief,
        *,
        revision_feedback: str | None = None,
    ) -> CreativeIntelligenceResult:
        """Execute Stage 1 against the configured LLM provider and validate the output."""
        last_error: str | None = None
        idea_preview = brief.idea[:80].strip()

        metadata = {
            "video_type": brief.video_type.value,
            "aspect_ratio": brief.aspect_ratio,
            "language": brief.language,
            "idea_preview": idea_preview,
        }
        if brief.target_audience:
            metadata["target_audience"] = brief.target_audience
        if brief.tone_and_style:
            metadata["tone_and_style"] = brief.tone_and_style
        if brief.desired_duration_seconds is not None:
            metadata["desired_duration_seconds"] = str(brief.desired_duration_seconds)

        for attempt in range(self._max_retries + 1):
            temperature = _INITIAL_TEMPERATURE if attempt == 0 else _REPAIR_TEMPERATURE
            user_prompt = build_creative_intelligence_prompt(
                brief,
                validation_error=last_error,
                revision_feedback=revision_feedback,
            )
            request = LLMRequest(
                system_prompt=SYSTEM_PROMPT,
                user_prompt=user_prompt,
                temperature=temperature,
                response_format="json_object",
                metadata=metadata,
            )

            response = await self._llm.generate(request)

            try:
                json_text = _extract_json_text(response.raw_text)
                raw_data = json.loads(json_text)
                payload = CreativeIntelligencePayload.model_validate(raw_data)
                return CreativeIntelligenceResult(
                    **payload.model_dump(),
                    provider_name=response.provider_name,
                    model_name=response.model_name,
                    is_mock=response.is_mock,
                )
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = _format_validation_error(exc)
                logger.warning(
                    "CreativeIntelligenceAgent validation failed (attempt %d/%d): %s",
                    attempt + 1,
                    self._max_retries + 1,
                    last_error,
                )

        raise AgentOutputValidationError(
            f"Creative Intelligence output failed validation after {self._max_retries + 1} "
            f"attempts: {last_error}"
        )
