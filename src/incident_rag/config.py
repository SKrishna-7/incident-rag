"""Configuration and ablation preset management for Incident RAG."""

from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AblationVersion(StrEnum):
    """Ablation ladder stages from baseline dense search to full advanced RAG."""

    V0_NAIVE = "V0_NAIVE"
    V1_HYBRID = "V1_HYBRID"
    V2_CONTEXTUAL_PARENT = "V2_CONTEXTUAL_PARENT"
    V3_RERANK_GATE = "V3_RERANK_GATE"
    V4_FULL = "V4_FULL"


class AblationConfig(BaseModel):
    """Feature flags and retrieval hyperparameters for an ablation run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Feature flags for ablation ladder
    enable_hybrid: bool = False
    enable_contextual_headers: bool = False
    enable_parent_hydration: bool = False
    enable_reranker: bool = False
    enable_confidence_gate: bool = False
    enable_metadata_filter: bool = False
    enable_query_decomposition: bool = False

    # Retrieval parameters
    dense_top_k: int = Field(default=25, ge=1)
    sparse_top_k: int = Field(default=25, ge=1)
    rrf_k: int = Field(default=60, ge=1)
    rerank_top_n: int = Field(default=20, ge=1)
    final_parent_k: int = Field(default=5, ge=1)
    confidence_threshold: float = Field(default=0.0)


def get_ablation_config(version: AblationVersion) -> AblationConfig:
    """Return the predefined ablation configuration for a ladder version.

    Each version cumulatively activates specific advanced retrieval components:
    - V0: Dense search baseline.
    - V1: Adds sparse BM25 search with Reciprocal Rank Fusion.
    - V2: Adds contextual section breadcrumbs and parent chunk hydration.
    - V3: Adds cross-encoder reranking and calibrated confidence gating.
    - V4: Adds metadata pre-filtering and comparative query decomposition.
    """
    if version == AblationVersion.V0_NAIVE:
        return AblationConfig(
            enable_hybrid=False,
            enable_contextual_headers=False,
            enable_parent_hydration=False,
            enable_reranker=False,
            enable_confidence_gate=False,
            enable_metadata_filter=False,
            enable_query_decomposition=False,
        )

    if version == AblationVersion.V1_HYBRID:
        return AblationConfig(
            enable_hybrid=True,
            enable_contextual_headers=False,
            enable_parent_hydration=False,
            enable_reranker=False,
            enable_confidence_gate=False,
            enable_metadata_filter=False,
            enable_query_decomposition=False,
        )

    if version == AblationVersion.V2_CONTEXTUAL_PARENT:
        return AblationConfig(
            enable_hybrid=True,
            enable_contextual_headers=True,
            enable_parent_hydration=True,
            enable_reranker=False,
            enable_confidence_gate=False,
            enable_metadata_filter=False,
            enable_query_decomposition=False,
        )

    if version == AblationVersion.V3_RERANK_GATE:
        return AblationConfig(
            enable_hybrid=True,
            enable_contextual_headers=True,
            enable_parent_hydration=True,
            enable_reranker=True,
            enable_confidence_gate=True,
            enable_metadata_filter=False,
            enable_query_decomposition=False,
        )

    # V4_FULL enables all features
    return AblationConfig(
        enable_hybrid=True,
        enable_contextual_headers=True,
        enable_parent_hydration=True,
        enable_reranker=True,
        enable_confidence_gate=True,
        enable_metadata_filter=True,
        enable_query_decomposition=True,
    )


class Settings(BaseSettings):
    """Runtime application settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Storage endpoints
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "incident_rag"
    sqlite_db_path: Path = Path("./data/incident_rag.db")

    # Corpus paths
    corpus_manifest_path: Path = Path("./data/corpus/manifest.jsonl")

    # Local embedding and reranking models (ONNX)
    dense_embed_model: str = "BAAI/bge-small-en-v1.5"
    rerank_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"
    inference_device: Literal["auto", "cuda", "cpu"] = "auto"

    # LLM configuration (supports any OpenAI-compatible API)
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_api_keys: str = ""
    llm_generator_model: str = "gpt-4o-mini"
    llm_judge_model: str = "gpt-4o-mini"
    max_context_tokens: int = Field(default=4200, ge=500)

    # Guardrail thresholds
    confidence_gate_threshold: float = Field(default=0.35)

    def get_llm_api_keys(self) -> list[str]:
        """Return ordered, deduplicated list of configured LLM API keys with fallback."""
        for raw_source in (self.llm_api_keys, self.llm_api_key):
            if not raw_source or not raw_source.strip():
                continue
            raw_tokens = [key.strip() for key in raw_source.split(",")]
            seen: set[str] = set()
            valid_keys: list[str] = []
            for token in raw_tokens:
                if token and token not in seen:
                    seen.add(token)
                    valid_keys.append(token)
            if valid_keys:
                return valid_keys

        return []
