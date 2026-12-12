"""Domain schemas and data contracts across all Incident RAG pipeline stages."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from incident_rag.config import AblationVersion

# Document and evaluation category literal types
DocType = Literal["postmortem", "rfc"]
EvalCategory = Literal[
    "single_incident",
    "exact_identifier",
    "multi_doc_comparison",
    "rfc_bridge",
    "adversarial_unanswerable",
]
SourceStage = Literal["dense", "sparse", "hybrid_rrf", "reranked"]


# ---------------------------------------------------------------------------
# Corpus & Ingestion Models
# ---------------------------------------------------------------------------


class CorpusDocument(BaseModel):
    """Normalized document representation matching data/corpus/manifest.jsonl."""

    model_config = ConfigDict(extra="forbid")

    doc_id: str
    doc_type: DocType
    entity: str
    title: str
    incident_date: str | None = None
    incident_year: int | None = None
    rfc_number: int | None = None
    categories: list[str] = Field(default_factory=list)
    source_url: str
    fetched_from: str
    word_count: int
    content_hash: str
    filepath: str


class ParentChunk(BaseModel):
    """Large context block preserved in SQLite store for full retrieval hydration."""

    model_config = ConfigDict(extra="forbid")

    parent_id: str
    doc_id: str
    doc_type: DocType
    entity: str
    incident_year: int | None = None
    rfc_number: int | None = None
    section_path: str
    text: str
    token_count: int
    has_ascii_diagram: bool
    content_hash: str


class ChildChunk(BaseModel):
    """Granular chunk indexed in Qdrant with dense vectors and sparse BM25 tokens."""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    parent_id: str
    doc_id: str
    doc_type: DocType
    entity: str
    incident_date: str | None = None
    incident_year: int | None = None
    rfc_number: int | None = None
    categories: list[str] = Field(default_factory=list)
    section_path: str
    contextual_header: str
    raw_text: str
    indexed_text: str
    extracted_identifiers: list[str] = Field(default_factory=list)


class SparseVector(BaseModel):
    """Sparse vector representation for BM25 keyword matching in Qdrant."""

    model_config = ConfigDict(extra="forbid")

    indices: list[int]
    values: list[float]

    @model_validator(mode="after")
    def validate_dimension_alignment(self) -> "SparseVector":
        """Verify that sparse token indices and weight values have equal lengths."""
        if len(self.indices) != len(self.values):
            raise ValueError(
                f"SparseVector indices ({len(self.indices)}) and values "
                f"({len(self.values)}) must have identical lengths"
            )
        return self


# ---------------------------------------------------------------------------
# Retrieval & Tracing Models
# ---------------------------------------------------------------------------


class MetadataFilter(BaseModel):
    """Metadata constraints extracted from user query for search pre-filtering."""

    model_config = ConfigDict(extra="forbid")

    doc_type: DocType | None = None
    entity: str | None = None
    incident_year: int | None = None
    rfc_number: int | None = None
    categories: list[str] | None = None


class QueryPlan(BaseModel):
    """Decomposed query and extracted filter constraints."""

    model_config = ConfigDict(extra="forbid")

    original_query: str
    sub_queries: list[str] = Field(default_factory=list)
    filters: MetadataFilter | None = None
    is_comparative: bool = False
    requires_retrieval: bool = True


class RetrievedChunk(BaseModel):
    """Candidate child chunk returned from vector search or reranking."""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    parent_id: str
    doc_id: str
    score: float
    rerank_score: float | None = None
    source_stage: SourceStage
    text: str
    section_path: str
    entity: str
    doc_type: DocType


class StageLatencyMs(BaseModel):
    """Per-stage execution latencies recorded in milliseconds."""

    model_config = ConfigDict(extra="forbid")

    analyze_ms: float = 0.0
    embed_ms: float = 0.0
    search_ms: float = 0.0
    rerank_ms: float = 0.0
    hydrate_ms: float = 0.0
    generate_ms: float = 0.0
    ttft_ms: float = 0.0
    total_ms: float = 0.0


class QueryTrace(BaseModel):
    """Observability trace capturing the end-to-end execution of a query."""

    model_config = ConfigDict(extra="forbid")

    trace_id: str
    ablation_version: AblationVersion
    query_plan: QueryPlan
    retrieved_child_ids: list[str] = Field(default_factory=list)
    ranked_parent_ids: list[str] = Field(default_factory=list)
    rerank_scores: dict[str, float] = Field(default_factory=dict)
    passed_confidence_gate: bool
    hydrated_parent_ids: list[str] = Field(default_factory=list)
    cited_ids: list[str] = Field(default_factory=list)
    invalid_cited_ids: list[str] = Field(default_factory=list)
    latencies: StageLatencyMs = Field(default_factory=StageLatencyMs)
    prompt_tokens: int = 0
    completion_tokens: int = 0


class RAGResponse(BaseModel):
    """Final answer returned to the caller with citations and execution trace."""

    model_config = ConfigDict(extra="forbid")

    answer: str
    refused: bool
    refusal_reason: str | None = None
    citations: list[str] = Field(default_factory=list)
    trace: QueryTrace


# ---------------------------------------------------------------------------
# Evaluation Models
# ---------------------------------------------------------------------------


class GoldenQuery(BaseModel):
    """Benchmark test query with ground-truth references for offline evaluation."""

    model_config = ConfigDict(extra="forbid")

    query_id: str
    query: str
    category: EvalCategory
    gold_doc_ids: list[str] = Field(default_factory=list)
    gold_parent_ids: list[str] = Field(default_factory=list)
    reference_answer: str
    must_refuse: bool = False


class JudgeVerdict(BaseModel):
    """Evaluation verdict produced by the LLM-as-a-judge for faithfulness or correctness."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["PASS", "FAIL"]
    evidence_quote: str
    reason: str
