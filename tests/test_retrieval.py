"""Offline unit tests for hybrid retrieval, reranking, gating, and ablation modes."""

import pytest

from incident_rag.config import AblationVersion, get_ablation_config
from incident_rag.core.protocols import Reranker
from incident_rag.core.schemas import (
    ChildChunk,
    CorpusDocument,
    MetadataFilter,
    ParentChunk,
    RetrievedChunk,
    SparseVector,
)
from incident_rag.retrieval.pipeline import RetrievalPipeline
from incident_rag.retrieval.query_analyzer import QueryAnalyzer
from incident_rag.retrieval.reranker import ConfidenceGate, FastEmbedReranker

# ---------------------------------------------------------------------------
# Offline Mocks & In-Memory Fakes
# ---------------------------------------------------------------------------


class FakeEmbedder:
    """Mock Embedder returning fixed float vectors for offline tests."""

    @property
    def dimension(self) -> int:
        return 4

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]


class FakeSparseEncoder:
    """Mock SparseEncoder returning deterministic sparse vectors for testing."""

    def encode_document(self, text: str) -> SparseVector:
        return SparseVector(indices=[1, 2], values=[0.5, 0.8])

    def encode_query(self, text: str) -> SparseVector:
        return SparseVector(indices=[1, 2], values=[0.5, 0.8])


class FakeParentStore:
    """In-memory ParentStore tracking lookups and returning ParentChunk objects."""

    def __init__(self, parents: list[ParentChunk] | None = None) -> None:
        self.parents_by_id = {p.parent_id: p for p in (parents or [])}
        self.get_parents_calls: list[list[str]] = []

    def init_schema(self) -> None:
        pass

    def get_doc_hash(self, doc_id: str) -> str | None:
        return None

    def upsert_document_and_parents(
        self,
        doc: CorpusDocument,
        parents: list[ParentChunk],
    ) -> None:
        for p in parents:
            self.parents_by_id[p.parent_id] = p

    def delete_document(self, doc_id: str) -> None:
        pass

    def get_parents(self, parent_ids: list[str]) -> list[ParentChunk]:
        self.get_parents_calls.append(parent_ids)
        return [
            self.parents_by_id[pid]
            for pid in parent_ids
            if pid in self.parents_by_id
        ]


class FakeVectorStore:
    """Configurable in-memory vector store tracking dense and hybrid searches."""

    def __init__(self) -> None:
        self.dense_calls: list[dict] = []
        self.hybrid_calls: list[dict] = []
        self.mock_dense_results: list[RetrievedChunk] | None = None
        self.mock_hybrid_results: list[RetrievedChunk] | None = None
        self.filter_aware_results: dict[str, list[RetrievedChunk]] = {}
        self.unfiltered_fallback_results: list[RetrievedChunk] = []

    def ensure_collection(self, dense_dim: int) -> None:
        pass

    def delete_by_doc_id(self, doc_id: str) -> None:
        pass

    def upsert_chunks(
        self,
        chunks: list[ChildChunk],
        dense_vectors: list[list[float]],
        sparse_vectors: list[SparseVector],
    ) -> None:
        pass

    def search_dense(
        self,
        query_vector: list[float],
        top_k: int,
        filter_criteria: MetadataFilter | None = None,
    ) -> list[RetrievedChunk]:
        self.dense_calls.append({"filter": filter_criteria, "top_k": top_k})
        if filter_criteria is not None and filter_criteria.entity in self.filter_aware_results:
            return self.filter_aware_results[filter_criteria.entity]
        if filter_criteria is None and self.unfiltered_fallback_results:
            return self.unfiltered_fallback_results
        return self.mock_dense_results if self.mock_dense_results is not None else []

    def search_hybrid(
        self,
        dense_vector: list[float],
        sparse_vector: SparseVector,
        dense_top_k: int,
        sparse_top_k: int,
        rrf_k: int,
        filter_criteria: MetadataFilter | None = None,
    ) -> list[RetrievedChunk]:
        self.hybrid_calls.append({"filter": filter_criteria, "rrf_k": rrf_k})
        if filter_criteria is not None and filter_criteria.entity in self.filter_aware_results:
            return self.filter_aware_results[filter_criteria.entity]
        if filter_criteria is None and self.unfiltered_fallback_results:
            return self.unfiltered_fallback_results
        return self.mock_hybrid_results if self.mock_hybrid_results is not None else []


class FakeReranker:
    """Mock cross-encoder returning pre-configured or score-function outputs."""

    def __init__(self, default_score: float = 0.8) -> None:
        self.default_score = default_score
        self.score_map: dict[str, float] = {}
        self.calls: list[tuple[str, list[str]]] = []

    def score(self, query: str, passages: list[str]) -> list[float]:
        self.calls.append((query, passages))
        return [self.score_map.get(passage, self.default_score) for passage in passages]


# ---------------------------------------------------------------------------
# Helper Sample Factories
# ---------------------------------------------------------------------------


def make_sample_chunk(
    chunk_id: str,
    parent_id: str,
    score: float,
    entity: str = "cloudflare",
    doc_type: str = "postmortem",
    text: str = "Sample postmortem text",
) -> RetrievedChunk:
    """Create a candidate child chunk for retrieval testing."""
    return RetrievedChunk(
        chunk_id=chunk_id,
        parent_id=parent_id,
        doc_id="doc_1",
        score=score,
        rerank_score=None,
        source_stage="dense",
        text=text,
        section_path="Root > Impact",
        entity=entity,
        doc_type=doc_type,  # type: ignore[arg-type]
    )


def make_sample_parent(parent_id: str, entity: str = "cloudflare") -> ParentChunk:
    """Create a parent chunk instance for hydration verification."""
    return ParentChunk(
        parent_id=parent_id,
        doc_id="doc_1",
        doc_type="postmortem",
        entity=entity,
        incident_year=2022,
        section_path="Root > Impact",
        text=f"Full parent context for {parent_id}",
        token_count=120,
        has_ascii_diagram=False,
        content_hash="hash_123",
    )


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------


def test_fastembed_reranker_protocol_compliance() -> None:
    """Verify FastEmbedReranker satisfies Reranker without downloading weights."""
    reranker = FastEmbedReranker(model_name="Xenova/ms-marco-MiniLM-L-6-v2")
    assert isinstance(reranker, Reranker)
    # Lazy property ensures zero model load overhead during test execution
    assert reranker._model is None


def test_confidence_gate_evaluation() -> None:
    """Verify ConfidenceGate short-circuiting and score threshold filtering."""
    gate = ConfidenceGate(threshold=0.5, min_chunk_score=0.3)

    # Empty candidate list fails gate
    passed, chunks = gate.evaluate([])
    assert not passed
    assert chunks == []

    # Top chunk below threshold fails gate entirely
    low_chunks = [
        make_sample_chunk("c1", "p1", 0.4),
        make_sample_chunk("c2", "p2", 0.2),
    ]
    for c in low_chunks:
        c.rerank_score = c.score
    passed, chunks = gate.evaluate(low_chunks)
    assert not passed
    assert chunks == []

    # Passing top chunk with trailing low-score chunks filtered out
    mixed_chunks = [
        make_sample_chunk("c1", "p1", 0.9),
        make_sample_chunk("c2", "p2", 0.4),
        make_sample_chunk("c3", "p3", 0.1),  # Below min_chunk_score
    ]
    for c in mixed_chunks:
        c.rerank_score = c.score
    passed, surviving = gate.evaluate(mixed_chunks)
    assert passed
    assert len(surviving) == 2
    assert [c.chunk_id for c in surviving] == ["c1", "c2"]


def test_query_analyzer_single_incident() -> None:
    """Verify deterministic filter extraction for single incident queries."""
    analyzer = QueryAnalyzer()
    plan = analyzer.analyze(
        "Explain the Cloudflare 2022 BGP outage root cause",
        enable_metadata_filter=True,
        enable_query_decomposition=True,
    )
    assert not plan.is_comparative
    assert len(plan.sub_queries) == 1
    assert plan.filters is not None
    assert plan.filters.entity == "cloudflare"
    assert plan.filters.incident_year == 2022


def test_query_analyzer_rfc_spec() -> None:
    """Verify metadata filter extraction for RFC specification queries."""
    analyzer = QueryAnalyzer()
    plan = analyzer.analyze(
        "RFC 9113 RST_STREAM error code handling",
        enable_metadata_filter=True,
        enable_query_decomposition=True,
    )
    assert not plan.is_comparative
    assert plan.filters is not None
    assert plan.filters.rfc_number == 9113
    assert plan.filters.doc_type == "rfc"


def test_query_analyzer_comparative_decomposition() -> None:
    """Verify comparative query splitting and per-subquery filter resolution."""
    analyzer = QueryAnalyzer()
    query = "Compare the 2022 Cloudflare BGP outage with the 2021 Fastly CDN outage"
    plan = analyzer.analyze(
        query,
        enable_metadata_filter=True,
        enable_query_decomposition=True,
    )
    assert plan.is_comparative
    assert len(plan.sub_queries) == 2
    # Top-level filter must be None to prevent over-constraining the joint search
    assert plan.filters is None

    filter_0 = analyzer.extract_subquery_filter(plan.sub_queries[0])
    filter_1 = analyzer.extract_subquery_filter(plan.sub_queries[1])
    assert filter_0 is not None and filter_0.entity == "cloudflare"
    assert filter_1 is not None and filter_1.entity == "fastly"


def test_query_analyzer_rfc_bridge_decomposition() -> None:
    """Verify RFC-to-incident cross-domain query decomposition."""
    analyzer = QueryAnalyzer()
    query = "How did Cloudflare's HTTP/2 Rapid Reset exploit RFC 9113?"
    plan = analyzer.analyze(
        query,
        enable_metadata_filter=True,
        enable_query_decomposition=True,
    )
    assert plan.is_comparative
    assert len(plan.sub_queries) == 2


@pytest.mark.asyncio
async def test_metadata_filter_fallback_when_hits_starved() -> None:
    """Verify pipeline retries unfiltered search when filtered results are sparse."""
    vector_store = FakeVectorStore()
    # 1 filtered hit (< min_filtered_hits=3) triggers automatic fallback
    vector_store.filter_aware_results["cloudflare"] = [
        make_sample_chunk("c1", "p1", 0.9, entity="cloudflare")
    ]
    # Unfiltered fallback yields full candidates
    vector_store.unfiltered_fallback_results = [
        make_sample_chunk("c1", "p1", 0.9, entity="cloudflare"),
        make_sample_chunk("c2", "p2", 0.8, entity="cloudflare"),
        make_sample_chunk("c3", "p3", 0.7, entity="cloudflare"),
    ]

    pipeline = RetrievalPipeline(
        vector_store=vector_store,
        parent_store=FakeParentStore(),
        embedder=FakeEmbedder(),
        sparse_encoder=FakeSparseEncoder(),
        reranker=FakeReranker(),
        query_analyzer=QueryAnalyzer(),
        min_filtered_hits=3,
    )

    config = get_ablation_config(AblationVersion.V4_FULL)
    result = await pipeline.retrieve("Cloudflare BGP outage", config)

    assert result.used_filter_fallback
    assert len(result.child_chunks) == 3


def test_round_robin_quota_merging_balances_subqueries() -> None:
    """Verify round-robin candidate interleaving and score-preserving deduplication."""
    pipeline = RetrievalPipeline(
        vector_store=FakeVectorStore(),
        parent_store=FakeParentStore(),
        embedder=FakeEmbedder(),
        sparse_encoder=FakeSparseEncoder(),
        reranker=FakeReranker(),
        query_analyzer=QueryAnalyzer(),
    )

    subquery_a = [
        make_sample_chunk("a1", "p_a1", 0.95),
        make_sample_chunk("a2", "p_a2", 0.85),
        make_sample_chunk("dup", "p_dup", 0.50),  # Lower score version of dup
    ]
    subquery_b = [
        make_sample_chunk("b1", "p_b1", 0.90),
        make_sample_chunk("dup", "p_dup", 0.75),  # Higher score version of dup
        make_sample_chunk("b2", "p_b2", 0.70),
    ]

    merged = pipeline._merge_subquery_results([subquery_a, subquery_b], top_n=5)
    merged_ids = [chunk.chunk_id for chunk in merged]

    # Interleaved order: a1, b1, a2, dup, b2
    assert merged_ids == ["a1", "b1", "a2", "dup", "b2"]
    # Verify higher score was preserved for deduplicated chunk
    dup_chunk = next(c for c in merged if c.chunk_id == "dup")
    assert dup_chunk.score == 0.75


@pytest.mark.asyncio
async def test_confidence_gate_short_circuit_in_pipeline() -> None:
    """Verify low reranker scores trigger short-circuit, skipping parent hydration."""
    parent = make_sample_parent("p1")
    parent_store = FakeParentStore([parent])
    vector_store = FakeVectorStore()
    vector_store.mock_hybrid_results = [make_sample_chunk("c1", "p1", 0.9)]

    # Configure reranker to return score below confidence threshold (0.5 < 0.7)
    reranker = FakeReranker(default_score=0.2)

    pipeline = RetrievalPipeline(
        vector_store=vector_store,
        parent_store=parent_store,
        embedder=FakeEmbedder(),
        sparse_encoder=FakeSparseEncoder(),
        reranker=reranker,
        query_analyzer=QueryAnalyzer(),
    )

    config = get_ablation_config(AblationVersion.V3_RERANK_GATE).model_copy(
        update={"confidence_threshold": 0.6}
    )
    result = await pipeline.retrieve("Irrelevant query", config)

    assert not result.passed_confidence_gate
    assert result.hydrated_parents == []
    # Parent store lookup must be skipped on gate failure
    assert len(parent_store.get_parents_calls) == 0


def test_edge_ordering_mitigates_lost_in_the_middle() -> None:
    """Verify edge ordering places rank 1 at front and rank 2 at back."""
    pipeline = RetrievalPipeline(
        vector_store=FakeVectorStore(),
        parent_store=FakeParentStore(),
        embedder=FakeEmbedder(),
        sparse_encoder=FakeSparseEncoder(),
        reranker=FakeReranker(),
        query_analyzer=QueryAnalyzer(),
    )

    parents = [
        make_sample_parent("p1"),
        make_sample_parent("p2"),
        make_sample_parent("p3"),
        make_sample_parent("p4"),
        make_sample_parent("p5"),
    ]

    ordered = pipeline._apply_edge_ordering(parents)
    ordered_ids = [p.parent_id for p in ordered]

    # [p1, p2, p3, p4, p5] -> [p1, p3, p5, p4, p2]
    assert ordered_ids == ["p1", "p3", "p5", "p4", "p2"]
    assert ordered_ids[0] == "p1"
    assert ordered_ids[-1] == "p2"

    # Fewer than 3 parents must remain unchanged
    short_list = [make_sample_parent("p1"), make_sample_parent("p2")]
    assert [p.parent_id for p in pipeline._apply_edge_ordering(short_list)] == [
        "p1",
        "p2",
    ]


@pytest.mark.asyncio
async def test_ablation_mode_matrix_v0_through_v4() -> None:
    """Verify end-to-end execution across all V0-V4 ablation presets."""
    p1 = make_sample_parent("p1")
    parent_store = FakeParentStore([p1])
    vector_store = FakeVectorStore()
    candidate = make_sample_chunk("c1", "p1", 0.85)
    vector_store.mock_dense_results = [candidate]
    vector_store.mock_hybrid_results = [candidate]

    pipeline = RetrievalPipeline(
        vector_store=vector_store,
        parent_store=parent_store,
        embedder=FakeEmbedder(),
        sparse_encoder=FakeSparseEncoder(),
        reranker=FakeReranker(default_score=0.9),
        query_analyzer=QueryAnalyzer(),
    )

    # 1. V0 Naive: Dense only, no rerank, synthetic parents
    v0_cfg = get_ablation_config(AblationVersion.V0_NAIVE)
    v0_res = await pipeline.retrieve("DNS query", v0_cfg)
    assert len(vector_store.dense_calls) > 0
    assert len(vector_store.hybrid_calls) == 0
    assert v0_res.rerank_scores == {}
    assert len(v0_res.hydrated_parents) == 1
    assert v0_res.hydrated_parents[0].content_hash == ""  # Synthetic view

    # 2. V1 Hybrid: Hybrid search enabled
    vector_store.dense_calls.clear()
    vector_store.hybrid_calls.clear()
    v1_cfg = get_ablation_config(AblationVersion.V1_HYBRID)
    v1_res = await pipeline.retrieve("DNS query", v1_cfg)
    assert len(vector_store.hybrid_calls) > 0
    assert v1_res.rerank_scores == {}

    # 3. V2 Contextual Parent: Parent hydration enabled
    parent_store.get_parents_calls.clear()
    v2_cfg = get_ablation_config(AblationVersion.V2_CONTEXTUAL_PARENT)
    v2_res = await pipeline.retrieve("DNS query", v2_cfg)
    assert len(parent_store.get_parents_calls) == 1
    assert v2_res.hydrated_parents[0].content_hash == "hash_123"

    # 4. V3 Rerank Gate: Cross-encoder and confidence gate active
    v3_cfg = get_ablation_config(AblationVersion.V3_RERANK_GATE)
    v3_res = await pipeline.retrieve("DNS query", v3_cfg)
    assert "c1" in v3_res.rerank_scores
    assert v3_res.passed_confidence_gate

    # 5. V4 Full: Decomposes query and coordinates full pipeline
    v4_cfg = get_ablation_config(AblationVersion.V4_FULL)
    v4_res = await pipeline.retrieve(
        "Compare Cloudflare 2022 with Fastly 2021", v4_cfg
    )
    assert v4_res.query_plan.is_comparative
    assert len(v4_res.query_plan.sub_queries) == 2
    assert v4_res.passed_confidence_gate
    assert v4_res.latencies.total_ms > 0
