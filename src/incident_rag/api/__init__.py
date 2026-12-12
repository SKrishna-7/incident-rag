"""API and CLI presentation interfaces for querying and evaluating Incident RAG."""

from incident_rag.api.cli import app as cli_app
from incident_rag.api.dependencies import (
    build_ablation_runner,
    build_generation_pipeline,
    build_ingestion_pipeline,
    build_retrieval_pipeline,
)
from incident_rag.api.server import HealthResponse, QueryRequest, app, create_app

__all__ = [
    "HealthResponse",
    "QueryRequest",
    "app",
    "build_ablation_runner",
    "build_generation_pipeline",
    "build_ingestion_pipeline",
    "build_retrieval_pipeline",
    "cli_app",
    "create_app",
]
