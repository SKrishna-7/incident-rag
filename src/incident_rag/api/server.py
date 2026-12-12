"""Minimal FastAPI demo server providing sync and streaming query endpoints."""

import json
from collections.abc import AsyncIterator
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from incident_rag.api.dependencies import build_generation_pipeline
from incident_rag.config import AblationConfig, AblationVersion, Settings, get_ablation_config
from incident_rag.core.exceptions import IncidentRAGError, StorageConnectionError
from incident_rag.core.schemas import RAGResponse
from incident_rag.generation.pipeline import GenerationPipeline


class QueryRequest(BaseModel):
    """Payload for executing a grounded incident query."""

    query: str = Field(..., min_length=1, description="Question or incident query text")
    version: AblationVersion = Field(
        default=AblationVersion.V4_FULL,
        description="Ablation version ladder configuration",
    )
    confidence_threshold: float | None = Field(
        default=None,
        description="Optional confidence gate threshold override",
    )


class HealthResponse(BaseModel):
    """System health check and configured model metadata."""

    status: Literal["ok"] = "ok"
    collection_name: str
    dense_embed_model: str
    rerank_model: str
    generator_model: str


def _resolve_ablation_config(
    version: AblationVersion,
    settings: Settings,
    threshold: float | None,
) -> AblationConfig:
    """Build ablation configuration applying optional gate threshold override."""
    config = get_ablation_config(version)
    active_threshold = (
        threshold if threshold is not None else settings.confidence_gate_threshold
    )
    if version in (AblationVersion.V3_RERANK_GATE, AblationVersion.V4_FULL):
        config = config.model_copy(update={"confidence_threshold": active_threshold})
    return config


def create_app(
    settings: Settings | None = None,
    generation_pipeline: GenerationPipeline | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    active_settings = settings or Settings()
    cached_pipeline = generation_pipeline

    def get_pipeline() -> GenerationPipeline:
        """Lazily initialize generation pipeline on first query request."""
        nonlocal cached_pipeline
        if cached_pipeline is None:
            cached_pipeline = build_generation_pipeline(active_settings)
        return cached_pipeline

    app = FastAPI(
        title="Incident RAG API",
        description="Framework-free Advanced RAG demo server for Postmortems & RFCs.",
        version="0.1.0",
    )

    @app.exception_handler(StorageConnectionError)
    async def handle_storage_error(_request: Request, exc: StorageConnectionError) -> JSONResponse:
        """Map storage connection failures to HTTP 503 Service Unavailable."""
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": "storage_unavailable", "detail": str(exc)},
        )

    @app.exception_handler(IncidentRAGError)
    async def handle_incident_error(_request: Request, exc: IncidentRAGError) -> JSONResponse:
        """Map internal domain errors to HTTP 500 Internal Server Error."""
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": "pipeline_error", "detail": str(exc)},
        )

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        """Return service health and configured model identifiers."""
        return HealthResponse(
            status="ok",
            collection_name=active_settings.qdrant_collection,
            dense_embed_model=active_settings.dense_embed_model,
            rerank_model=active_settings.rerank_model,
            generator_model=active_settings.llm_generator_model,
        )

    @app.post("/query", response_model=RAGResponse)
    async def query(
        request: QueryRequest,
        pipeline: Annotated[GenerationPipeline, Depends(get_pipeline)],
    ) -> RAGResponse:
        """Execute a non-streaming grounded query across the indexed corpus."""
        config = _resolve_ablation_config(
            request.version,
            active_settings,
            request.confidence_threshold,
        )
        return await pipeline.run(request.query, request.version, config=config)

    @app.post("/query/stream")
    async def query_stream(
        request: QueryRequest,
        pipeline: Annotated[GenerationPipeline, Depends(get_pipeline)],
    ) -> StreamingResponse:
        """Stream query tokens and terminal response via Server-Sent Events (SSE)."""
        config = _resolve_ablation_config(
            request.version,
            active_settings,
            request.confidence_threshold,
        )

        async def sse_event_stream() -> AsyncIterator[str]:
            """Format pipeline stream tokens and terminal response as SSE frames."""
            try:
                async for chunk in pipeline.stream(
                    request.query, request.version, config=config
                ):
                    if isinstance(chunk, str):
                        payload = json.dumps({"token": chunk})
                        yield f"event: token\ndata: {payload}\n\n"
                    elif isinstance(chunk, RAGResponse):
                        payload = chunk.model_dump_json()
                        yield f"event: done\ndata: {payload}\n\n"
            except IncidentRAGError as exc:
                payload = json.dumps({"detail": str(exc)})
                yield f"event: error\ndata: {payload}\n\n"
            except Exception as exc:
                payload = json.dumps({"detail": str(exc)})
                yield f"event: error\ndata: {payload}\n\n"

        return StreamingResponse(sse_event_stream(), media_type="text/event-stream")

    return app


# Export module-level app instance for uvicorn incident_rag.api.server:app
app = create_app()
