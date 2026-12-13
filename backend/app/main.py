"""FastAPI application entry point for Pigzel."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Engine

from .api.v1.router import api_v1_router
from .core.config import Settings, get_settings
from .core.exceptions import (
    AgentOutputValidationError,
    ConflictError,
    IngestionValidationError,
    InvalidStateTransitionError,
    PigzelError,
    ProviderConfigError,
    ProviderResponseError,
    ProviderTransientError,
    ResourceNotFoundError,
)
from .core.logging import configure_logging
from .storage.database import create_db_engine, create_session_factory

logger = logging.getLogger(__name__)


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(IngestionValidationError)
    async def handle_ingestion_error(_: Request, exc: IngestionValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(ProviderConfigError)
    async def handle_provider_config(_: Request, exc: ProviderConfigError) -> JSONResponse:
        logger.error("Provider configuration error: %s", exc)
        return JSONResponse(status_code=500, content={"detail": str(exc)})

    @app.exception_handler(ProviderTransientError)
    async def handle_provider_transient(_: Request, exc: ProviderTransientError) -> JSONResponse:
        logger.warning("Transient provider failure: %s", exc)
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(ProviderResponseError)
    async def handle_provider_response(_: Request, exc: ProviderResponseError) -> JSONResponse:
        logger.error("Provider response error: %s", exc)
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    @app.exception_handler(AgentOutputValidationError)
    async def handle_agent_validation(
        _: Request, exc: AgentOutputValidationError
    ) -> JSONResponse:
        logger.error("Agent output validation failure: %s", exc)
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    @app.exception_handler(ResourceNotFoundError)
    async def handle_not_found(_: Request, exc: ResourceNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(InvalidStateTransitionError)
    async def handle_invalid_transition(
        _: Request, exc: InvalidStateTransitionError
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def handle_conflict(_: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(PigzelError)
    async def handle_generic_pigzel_error(_: Request, exc: PigzelError) -> JSONResponse:
        logger.error("Unhandled Pigzel workflow error: %s", type(exc).__name__)
        return JSONResponse(status_code=500, content={"detail": "Internal workflow error."})


def create_app(
    settings: Settings | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    db_engine: Engine | None = None,
) -> FastAPI:
    """Create and configure the Pigzel FastAPI application."""
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=resolved_settings.llm_timeout_seconds)
        owns_engine = db_engine is None
        engine = db_engine or create_db_engine(
            resolved_settings.database_url, echo=resolved_settings.database_echo
        )

        app.state.http_client = client
        app.state.db_engine = engine
        app.state.session_factory = create_session_factory(engine)
        try:
            yield
        finally:
            if owns_client:
                await client.aclose()
            if owns_engine:
                engine.dispose()

    app = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        description="Open-source, modular AI-powered video production platform.",
        lifespan=lifespan,
    )

    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: resolved_settings

    _register_exception_handlers(app)
    app.include_router(api_v1_router)
    return app


app = create_app()
