"""Async hybrid retriever coordinating dense/sparse search, RRF fusion, and parent hydration."""

import asyncio
import time

from pydantic import BaseModel, ConfigDict, Field

from incident_rag.config import AblationConfig
from incident_rag.core.protocols import (
    Embedder,
    ParentStore,
    Reranker,
    SparseEncoder,
    VectorStore,
)
from incident_rag.core.schemas import (
    MetadataFilter,
    ParentChunk,
    QueryPlan,
    RetrievedChunk,
    SparseVector,
    StageLatencyMs,
)
from incident_rag.retrieval.query_analyzer import QueryAnalyzer
from incident_rag.retrieval.reranker import ConfidenceGate


class RetrievalResult(BaseModel):
    """Structured output returned by the retrieval pipeline."""

    model_config = ConfigDict(extra="forbid")

    query_plan: QueryPlan
    child_chunks: list[RetrievedChunk]
    hydrated_parents: list[ParentChunk]
    rerank_scores: dict[str, float] = Field(default_factory=dict)
    passed_confidence_gate: bool = True
    latencies: StageLatencyMs = Field(default_factory=StageLatencyMs)
    used_filter_fallback: bool = False


class RetrievalPipeline:
    """Async retrieval orchestrator handling hybrid search, reranking, and hydration."""

    def __init__(
        self,
        vector_store: VectorStore,
        parent_store: ParentStore,
        embedder: Embedder,
        sparse_encoder: SparseEncoder,
        reranker: Reranker,
        query_analyzer: QueryAnalyzer,
        min_filtered_hits: int = 3,
    ) -> None:
        """Initialize pipeline with pluggable stores, encoders, and analyzers."""
        self.vector_store = vector_store
        self.parent_store = parent_store
        self.embedder = embedder
        self.sparse_encoder = sparse_encoder
        self.reranker = reranker
        self.query_analyzer = query_analyzer
        self.min_filtered_hits = min_filtered_hits

    async def retrieve(
        self,
        query: str,
        config: AblationConfig,
    ) -> RetrievalResult:
        """Execute end-to-end multi-stage retrieval according to ablation flags."""
        total_start = time.perf_counter()
        latencies = StageLatencyMs()

        # Stage 1: Query analysis & plan formulation
        plan, subquery_filters = self._analyze_query(query, config, latencies)

        # Stage 2: Sub-query embedding and vector search
        embeddings = await self._embed_all_subqueries(
            plan.sub_queries, config.enable_hybrid, latencies
        )
        subquery_results, used_fallback = await self._search_all_subqueries(
            embeddings, subquery_filters, config, latencies
        )

        # Stage 3: Round-robin candidate merging
        candidates = self._merge_subquery_results(
            subquery_results, config.rerank_top_n
        )

        # Stage 4: Cross-encoder reranking
        candidates, rerank_scores = await self._rerank_candidates(
            query, candidates, config, latencies
        )

        # Stage 5: Calibrated confidence gating
        passed_gate, surviving_candidates = self._apply_confidence_gate(
            candidates, config
        )
        if not passed_gate:
            latencies.total_ms = (time.perf_counter() - total_start) * 1000.0
            return RetrievalResult(
                query_plan=plan,
                child_chunks=candidates,
                hydrated_parents=[],
                rerank_scores=rerank_scores,
                passed_confidence_gate=False,
                latencies=latencies,
                used_filter_fallback=used_fallback,
            )

        # Stage 6: Parent chunk hydration and edge ordering
        hydrated_parents = await self._hydrate_and_order_parents(
            surviving_candidates, config, latencies
        )

        latencies.total_ms = (time.perf_counter() - total_start) * 1000.0
        return RetrievalResult(
            query_plan=plan,
            child_chunks=surviving_candidates,
            hydrated_parents=hydrated_parents,
            rerank_scores=rerank_scores,
            passed_confidence_gate=True,
            latencies=latencies,
            used_filter_fallback=used_fallback,
        )

    def _analyze_query(
        self,
        query: str,
        config: AblationConfig,
        latencies: StageLatencyMs,
    ) -> tuple[QueryPlan, list[MetadataFilter | None]]:
        """Formulate execution plan and resolve subquery-specific metadata filters."""
        start_time = time.perf_counter()
        plan = self.query_analyzer.analyze(
            query=query,
            enable_metadata_filter=config.enable_metadata_filter,
            enable_query_decomposition=config.enable_query_decomposition,
        )
        latencies.analyze_ms = (time.perf_counter() - start_time) * 1000.0

        # Resolve filter constraints per subquery branch
        subquery_filters: list[MetadataFilter | None] = []
        for sub_query in plan.sub_queries:
            if not config.enable_metadata_filter:
                subquery_filters.append(None)
            elif plan.is_comparative:
                subquery_filters.append(
                    self.query_analyzer.extract_subquery_filter(sub_query)
                )
            else:
                subquery_filters.append(plan.filters)

        return plan, subquery_filters

    async def _embed_all_subqueries(
        self,
        sub_queries: list[str],
        enable_hybrid: bool,
        latencies: StageLatencyMs,
    ) -> list[tuple[list[float], SparseVector | None]]:
        """Concurrently embed all subqueries into dense and optional sparse vectors."""
        start_time = time.perf_counter()

        tasks = [
            self._embed_single_query(sq, enable_hybrid)
            for sq in sub_queries
        ]
        embeddings = await asyncio.gather(*tasks)

        latencies.embed_ms = (time.perf_counter() - start_time) * 1000.0
        return embeddings

    async def _embed_single_query(
        self,
        query_text: str,
        enable_hybrid: bool,
    ) -> tuple[list[float], SparseVector | None]:
        """Compute dense vector and conditional BM25 sparse vector for one query."""
        dense_vec = await asyncio.to_thread(self.embedder.embed_query, query_text)
        sparse_vec: SparseVector | None = None
        if enable_hybrid:
            sparse_vec = await asyncio.to_thread(
                self.sparse_encoder.encode_query, query_text
            )
        return dense_vec, sparse_vec

    async def _search_all_subqueries(
        self,
        embeddings: list[tuple[list[float], SparseVector | None]],
        subquery_filters: list[MetadataFilter | None],
        config: AblationConfig,
        latencies: StageLatencyMs,
    ) -> tuple[list[list[RetrievedChunk]], bool]:
        """Execute parallel vector searches with automatic filter fallback."""
        start_time = time.perf_counter()

        search_tasks = [
            self._search_single_subquery(
                dense_vec=dense_vec,
                sparse_vec=sparse_vec,
                filter_criteria=filter_criteria,
                config=config,
            )
            for (dense_vec, sparse_vec), filter_criteria in zip(
                embeddings, subquery_filters, strict=True
            )
        ]
        results_and_fallbacks = await asyncio.gather(*search_tasks)

        latencies.search_ms = (time.perf_counter() - start_time) * 1000.0
        subquery_results = [res for res, _ in results_and_fallbacks]
        any_fallback = any(fb for _, fb in results_and_fallbacks)
        return subquery_results, any_fallback

    async def _search_single_subquery(
        self,
        dense_vec: list[float],
        sparse_vec: SparseVector | None,
        filter_criteria: MetadataFilter | None,
        config: AblationConfig,
    ) -> tuple[list[RetrievedChunk], bool]:
        """Search vector store and retry without filters if result count is starved."""
        results = await self._execute_vector_search(
            dense_vec, sparse_vec, filter_criteria, config
        )

        # Why fallback: Over-specific filters (e.g. wrong entity or year) cause dropouts.
        # Retrying unfiltered preserves baseline recall when filtered results are sparse.
        used_fallback = False
        if filter_criteria is not None and len(results) < self.min_filtered_hits:
            results = await self._execute_vector_search(
                dense_vec, sparse_vec, None, config
            )
            used_fallback = True

        return results, used_fallback

    async def _execute_vector_search(
        self,
        dense_vec: list[float],
        sparse_vec: SparseVector | None,
        filter_criteria: MetadataFilter | None,
        config: AblationConfig,
    ) -> list[RetrievedChunk]:
        """Dispatch query to dense or hybrid vector search based on configuration."""
        if config.enable_hybrid and sparse_vec is not None:
            return await asyncio.to_thread(
                self.vector_store.search_hybrid,
                dense_vec,
                sparse_vec,
                config.dense_top_k,
                config.sparse_top_k,
                config.rrf_k,
                filter_criteria,
            )

        return await asyncio.to_thread(
            self.vector_store.search_dense,
            dense_vec,
            config.dense_top_k,
            filter_criteria,
        )

    def _merge_subquery_results(
        self,
        subquery_results: list[list[RetrievedChunk]],
        top_n: int,
    ) -> list[RetrievedChunk]:
        """Interleave candidates round-robin to ensure balanced multi-query coverage."""
        if not subquery_results:
            return []
        if len(subquery_results) == 1:
            return subquery_results[0][:top_n]

        merged: list[RetrievedChunk] = []
        seen_ids: dict[str, RetrievedChunk] = {}
        max_rank = max(len(results) for results in subquery_results)

        # Why round-robin: Prevents a verbose document set from starving another branch
        for rank_idx in range(max_rank):
            for results in subquery_results:
                if rank_idx < len(results):
                    chunk = results[rank_idx]
                    if chunk.chunk_id not in seen_ids:
                        seen_ids[chunk.chunk_id] = chunk
                        merged.append(chunk)
                    elif chunk.score > seen_ids[chunk.chunk_id].score:
                        seen_ids[chunk.chunk_id].score = chunk.score

                    if len(merged) >= top_n:
                        return merged

        return merged[:top_n]

    async def _rerank_candidates(
        self,
        query: str,
        candidates: list[RetrievedChunk],
        config: AblationConfig,
        latencies: StageLatencyMs,
    ) -> tuple[list[RetrievedChunk], dict[str, float]]:
        """Re-score candidates using local cross-encoder model when enabled."""
        if not config.enable_reranker or not candidates:
            return candidates, {}

        start_time = time.perf_counter()
        passages = [chunk.text for chunk in candidates]
        scores = await asyncio.to_thread(self.reranker.score, query, passages)
        latencies.rerank_ms = (time.perf_counter() - start_time) * 1000.0

        rerank_scores: dict[str, float] = {}
        for chunk, score in zip(candidates, scores, strict=True):
            chunk.rerank_score = score
            chunk.source_stage = "reranked"
            rerank_scores[chunk.chunk_id] = score

        # Sort candidate chunks in descending order of cross-encoder relevance
        candidates.sort(
            key=lambda chunk: (
                chunk.rerank_score
                if chunk.rerank_score is not None
                else float("-inf")
            ),
            reverse=True,
        )
        return candidates, rerank_scores

    def _apply_confidence_gate(
        self,
        candidates: list[RetrievedChunk],
        config: AblationConfig,
    ) -> tuple[bool, list[RetrievedChunk]]:
        """Evaluate top-ranked chunk against calibrated threshold to prevent hallucination."""
        # Why gate: Low cross-encoder scores indicate out-of-domain or unanswerable queries.
        # Short-circuiting before parent hydration and LLM generation prevents hallucinations.
        if not config.enable_confidence_gate or not config.enable_reranker:
            return True, candidates

        gate = ConfidenceGate(threshold=config.confidence_threshold)
        return gate.evaluate(candidates)

    async def _hydrate_and_order_parents(
        self,
        candidates: list[RetrievedChunk],
        config: AblationConfig,
        latencies: StageLatencyMs,
    ) -> list[ParentChunk]:
        """Hydrate parent contexts from SQLite and apply edge ordering for LLM attention."""
        if not candidates:
            return []

        start_time = time.perf_counter()

        # Deduplicate parent_ids preserving chunk rank order
        parent_ids: list[str] = []
        seen_parents: set[str] = set()
        for chunk in candidates:
            if chunk.parent_id not in seen_parents:
                seen_parents.add(chunk.parent_id)
                parent_ids.append(chunk.parent_id)
                if len(parent_ids) >= config.final_parent_k:
                    break

        if config.enable_parent_hydration:
            parents = await asyncio.to_thread(
                self.parent_store.get_parents, parent_ids
            )
        else:
            parents = self._build_synthetic_parents(candidates, parent_ids)

        ordered_parents = self._apply_edge_ordering(parents)
        latencies.hydrate_ms = (time.perf_counter() - start_time) * 1000.0
        return ordered_parents

    def _build_synthetic_parents(
        self,
        candidates: list[RetrievedChunk],
        parent_ids: list[str],
    ) -> list[ParentChunk]:
        """Construct synthetic ParentChunk views from child chunks for V0/V1 baselines."""
        first_child_by_parent: dict[str, RetrievedChunk] = {}
        for chunk in candidates:
            if chunk.parent_id not in first_child_by_parent:
                first_child_by_parent[chunk.parent_id] = chunk

        synthetic_parents: list[ParentChunk] = []
        for parent_id in parent_ids:
            child = first_child_by_parent.get(parent_id)
            if child is not None:
                synthetic_parents.append(
                    ParentChunk(
                        parent_id=child.parent_id,
                        doc_id=child.doc_id,
                        doc_type=child.doc_type,
                        entity=child.entity,
                        section_path=child.section_path,
                        text=child.text,
                        token_count=len(child.text.split()),
                        has_ascii_diagram=False,
                        content_hash="",
                    )
                )
        return synthetic_parents

    def _apply_edge_ordering(
        self,
        parents: list[ParentChunk],
    ) -> list[ParentChunk]:
        """Reorder parents placing highest-ranked chunks at the front and back edges.

        Why: Mitigates LLM 'lost-in-the-middle' attention decay by placing the top
        evidence at positions 0 and -1 where context attention weights peak.
        """
        if len(parents) < 3:
            return parents

        front: list[ParentChunk] = []
        back: list[ParentChunk] = []
        for index, parent in enumerate(parents):
            if index % 2 == 0:
                front.append(parent)
            else:
                back.append(parent)

        # Reverse back so the 2nd best candidate sits at the very end
        back.reverse()
        return front + back
