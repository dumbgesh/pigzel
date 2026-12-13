# Stage 1 Specification — Creative Intelligence

> **Status**: Implemented (Milestone 2 / Workflow Foundation). See `backend/app/agents/creative/`, `backend/app/schemas/creative.py`, and `backend/app/orchestrator/workflow.py`.

## 1. Purpose

The **Creative Intelligence Agent** transforms a validated `CreativeBrief` (and any optional `revision_feedback`) into **three distinct creative concepts** and a **recommended creative direction**, returning schema-validated output ready for Human Approval Gate 1.

---

## 2. Input Brief Structure (`CreativeBrief`)

Normalized by `backend/app/ingestion/brief_normalizer.py` before reaching the agent:

- **Required**:
  - `idea` (`str`, non-empty, trimmed, min 5 chars, max 4000 chars)
- **Optional (with sensible defaults for Simple Mode)**:
  - `project_name` (`str | None`)
  - `video_type` (`VideoFormat`: `ad | social | promo | explainer | short_film | brand_film | custom`, default `custom`)
  - `objective` (`str | None`)
  - `target_audience` (`str | None`)
  - `platform` (`str | None`)
  - `desired_duration_seconds` (`int | None`, `> 0` and `<= 1800` if provided)
  - `aspect_ratio` (`str`, default `"16:9"`, validated `<width>:<height>` with positive integers)
  - `tone_and_style` (`str | None`)
  - `language` (`str`, default `"en"`, 2–20 chars)
  - `brand_or_product_info` (`str | None`)
  - `constraints` (`list[str]`, default `[]`, deduplicated case-insensitively during ingestion)
  - `reference_materials` (`list[str]`, default `[]`, deduplicated case-insensitively during ingestion)

---

## 3. Expected Output Structure (`CreativeIntelligenceResult`)

1. **`concepts`**: `list[CreativeConcept]` — **exactly 3** distinct concepts:
   - `id`, `title`, `core_idea`, `creative_approach`, `narrative_summary`, `target_audience`, `tone`, `visual_direction`, `key_message`, `suggested_duration_seconds`, `reasoning`
2. **`recommended_concept_id`** (`str`) & **`recommendation_explanation`** (`str`)
3. **`direction`**: `CreativeDirection`:
   - `selected_concept_id` (must match `recommended_concept_id`), `narrative_summary`, `pacing_guidance`, `visual_guidelines`, `audio_guidelines`, `production_instructions` (`>= 1` non-empty item)
4. **Provenance**: `provider_name`, `model_name`, `is_mock` (`bool`)

### Three Distinct Concepts Requirement
- Prompts and validation must ensure the 3 concepts explore genuinely different creative angles (e.g., different narrative framing, emotional tone, or visual treatment) rather than minor wording variations.
- Concept `id`s and `title`s must be unique within the response.

---

## 4. Validation Requirements

Enforced via Pydantic v2 in `backend/app/schemas`:
- `len(concepts) == 3`
- All `concept.id` values are unique and non-empty.
- All `concept.title` values are unique (case-insensitive) and non-empty.
- `direction.selected_concept_id` **must** exist in `{c.id for c in concepts}`.
- `len(direction.production_instructions) >= 1`, with no empty strings.
- All required string fields are stripped and non-empty.

---

## 5. Error Handling

| Failure Mode | Handling Strategy |
| :--- | :--- |
| **Invalid `CreativeBrief` input** | Rejected in Ingestion/API layer with HTTP `422` and structured field errors. |
| **LLM returns invalid JSON or fails Pydantic validation** | Agent performs up to **2 bounded retries**, appending the exact validation error to guide correction. If still invalid, raises `AgentOutputValidationError`. |
| **Provider timeout / rate limit / 5xx** | `ModelGateway` raises normalized `ProviderTransientError` (or `ProviderConfigError` / `ProviderResponseError`). `WorkflowOrchestrator` records `WorkflowExecution(status="failed")` and transitions `Project.status` to `generation_failed` without corrupting prior versions. |

---

## 6. Human Approval Requirements

- When Stage 1 completes, `ProjectVersion.current_stage` transitions to `approval_1`.
- Stage 2 (`Storyboard Director Agent`) **cannot** run until an `Approval` record with `gate="creative_direction"` and `decision="approved"` exists for that `ProjectVersion`.
- **Approval Actions**:
  1. **Approve**: Optionally override `selected_concept_id` if the user prefers one of the other 2 concepts; unlocks Stage 2.
  2. **Request Revision**: Submits `feedback` (`str`); Orchestrator creates a new `ProjectVersion` (`parent_version_id` set), passes the prior output + `feedback` to Stage 1, and returns to `approval_1`.
  3. **Reject**: Marks the version `rejected`/`failed` without advancing.

---

## 7. Provider Abstraction (`backend/app/model_gateway/llm`)

Keep the abstraction minimal and typed (using `typing.Protocol`):

```python
class LLMProvider(Protocol):
    provider_name: str
    is_mock: bool

    async def generate(self, request: LLMRequest) -> LLMTextResponse: ...
```

- **MockLLMProvider** (`mock_provider.py`): Deterministic in-memory provider (`is_mock=True`) for local development and tests.
- **OpenRouterLLMProvider** (`openrouter_provider.py`): Asynchronous `httpx.AsyncClient` adapter for OpenRouter Chat Completions (`PIGZEL_LLM_PROVIDER=openrouter`) with Bearer auth, `json_object` mode, error mapping, and bounded exponential backoff for transient errors.
- No heavy LLM orchestration frameworks (e.g., LangChain, LlamaIndex, CrewAI) are used.
