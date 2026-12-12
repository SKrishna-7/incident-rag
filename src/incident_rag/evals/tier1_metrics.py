"""Deterministic Tier 1 IR, refusal, citation, and latency metrics."""

import math

from pydantic import BaseModel, ConfigDict, Field

from incident_rag.core.schemas import EvalCategory, GoldenQuery, RAGResponse, RetrievedChunk
from incident_rag.retrieval.pipeline import RetrievalResult


class QueryTier1Result(BaseModel):
    """Tier 1 evaluation metrics for a single query."""

    model_config = ConfigDict(extra="forbid")

    query_id: str
    category: EvalCategory
    must_refuse: bool
    refused: bool
    recall_at_20: float | None = None
    mrr_at_5: float | None = None
    ndcg_at_5: float | None = None
    citation_all_valid: bool | None = None
    retrieval_ms: float = 0.0
    passed_gate: bool = True
    retrieved_parent_ids: list[str] = Field(default_factory=list)


class Tier1AggregateMetrics(BaseModel):
    """Aggregated Tier 1 benchmark metrics across a collection of queries."""

    model_config = ConfigDict(extra="forbid")

    total_queries: int = 0
    answerable_queries: int = 0
    unanswerable_queries: int = 0
    mean_recall_at_20: float = 0.0
    mean_mrr_at_5: float = 0.0
    mean_ndcg_at_5: float = 0.0
    citation_validity_rate: float = 0.0
    refusal_accuracy: float = 0.0
    unanswerable_refusal_rate: float = 0.0
    false_refusal_rate: float = 0.0
    p50_retrieval_ms: float = 0.0
    p95_retrieval_ms: float = 0.0


def extract_ranked_parent_ids(child_chunks: list[RetrievedChunk]) -> list[str]:
    """Extract unique parent IDs in strictly descending retrieval rank order.

    Why: Edge ordering alters candidate positions to optimize LLM attention at context
    boundaries. Ranking metrics (MRR/NDCG) must evaluate original retrieval order.
    """
    seen: set[str] = set()
    ranked_parents: list[str] = []
    for chunk in child_chunks:
        if chunk.parent_id not in seen:
            seen.add(chunk.parent_id)
            ranked_parents.append(chunk.parent_id)
    return ranked_parents


def compute_recall_at_k(
    ranked_ids: list[str],
    gold_ids: list[str],
    k: int = 20,
) -> float:
    """Calculate proportion of ground-truth parent IDs retrieved within the top k candidates."""
    if not gold_ids:
        return 0.0

    top_k_set = set(ranked_ids[:k])
    hits = len(set(gold_ids) & top_k_set)
    return hits / len(gold_ids)


def compute_mrr_at_k(
    ranked_ids: list[str],
    gold_ids: list[str],
    k: int = 5,
) -> float:
    """Calculate reciprocal rank of the first relevant document within the top k ranks."""
    if not gold_ids:
        return 0.0

    gold_set = set(gold_ids)
    for rank, candidate_id in enumerate(ranked_ids[:k], start=1):
        if candidate_id in gold_set:
            return 1.0 / rank

    return 0.0


def compute_ndcg_at_k(
    ranked_ids: list[str],
    gold_ids: list[str],
    k: int = 5,
) -> float:
    """Calculate Normalized Discounted Cumulative Gain at rank k under binary relevance."""
    if not gold_ids:
        return 0.0

    gold_set = set(gold_ids)
    dcg = 0.0
    for rank, candidate_id in enumerate(ranked_ids[:k], start=1):
        if candidate_id in gold_set:
            dcg += 1.0 / math.log2(rank + 1)

    ideal_hits = min(k, len(gold_ids))
    if ideal_hits == 0:
        return 0.0

    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_hits + 1))
    return dcg / idcg


def compute_percentile(values: list[float], percentile: float) -> float:
    """Calculate nearest-rank percentile value from a list of numerical floats."""
    if not values:
        return 0.0

    sorted_vals = sorted(values)
    rank_idx = math.ceil((percentile / 100.0) * len(sorted_vals)) - 1
    clamped_idx = max(0, min(rank_idx, len(sorted_vals) - 1))
    return float(sorted_vals[clamped_idx])


def evaluate_retrieval_query(
    golden: GoldenQuery,
    result: RetrievalResult,
) -> QueryTier1Result:
    """Score single retrieval-only query against ground-truth references."""
    ranked_parent_ids = extract_ranked_parent_ids(result.child_chunks)
    refused = not result.passed_confidence_gate or not result.hydrated_parents

    recall: float | None = None
    mrr: float | None = None
    ndcg: float | None = None

    # Compute IR metrics only for answerable queries
    if not golden.must_refuse:
        recall = compute_recall_at_k(ranked_parent_ids, golden.gold_parent_ids, k=20)
        mrr = compute_mrr_at_k(ranked_parent_ids, golden.gold_parent_ids, k=5)
        ndcg = compute_ndcg_at_k(ranked_parent_ids, golden.gold_parent_ids, k=5)

    return QueryTier1Result(
        query_id=golden.query_id,
        category=golden.category,
        must_refuse=golden.must_refuse,
        refused=refused,
        recall_at_20=recall,
        mrr_at_5=mrr,
        ndcg_at_5=ndcg,
        citation_all_valid=None,
        retrieval_ms=result.latencies.total_ms,
        passed_gate=result.passed_confidence_gate,
        retrieved_parent_ids=ranked_parent_ids,
    )


def evaluate_rag_response(
    golden: GoldenQuery,
    response: RAGResponse,
    ranked_parent_ids: list[str],
) -> QueryTier1Result:
    """Score full end-to-end RAG response including citation validity."""
    recall: float | None = None
    mrr: float | None = None
    ndcg: float | None = None
    citation_valid: bool | None = None

    if not golden.must_refuse:
        recall = compute_recall_at_k(ranked_parent_ids, golden.gold_parent_ids, k=20)
        mrr = compute_mrr_at_k(ranked_parent_ids, golden.gold_parent_ids, k=5)
        ndcg = compute_ndcg_at_k(ranked_parent_ids, golden.gold_parent_ids, k=5)

    if not response.refused:
        citation_valid = len(response.trace.invalid_cited_ids) == 0

    # Why sum retrieval sub-stages: total_ms includes LLM generation and 429 backoff sleeps,
    # which must never contaminate retrieval latency benchmarks or SLAs.
    latencies = response.trace.latencies
    pure_retrieval_ms = (
        latencies.analyze_ms
        + latencies.embed_ms
        + latencies.search_ms
        + latencies.rerank_ms
        + latencies.hydrate_ms
    )

    return QueryTier1Result(
        query_id=golden.query_id,
        category=golden.category,
        must_refuse=golden.must_refuse,
        refused=response.refused,
        recall_at_20=recall,
        mrr_at_5=mrr,
        ndcg_at_5=ndcg,
        citation_all_valid=citation_valid,
        retrieval_ms=pure_retrieval_ms,
        passed_gate=response.trace.passed_confidence_gate,
        retrieved_parent_ids=ranked_parent_ids,
    )


def aggregate_tier1_metrics(results: list[QueryTier1Result]) -> Tier1AggregateMetrics:
    """Aggregate individual Tier 1 scores into global benchmark metrics."""
    if not results:
        return Tier1AggregateMetrics()

    answerable = [r for r in results if not r.must_refuse]
    unanswerable = [r for r in results if r.must_refuse]

    # Compute IR averages strictly across answerable queries
    recall_vals = [r.recall_at_20 for r in answerable if r.recall_at_20 is not None]
    mrr_vals = [r.mrr_at_5 for r in answerable if r.mrr_at_5 is not None]
    ndcg_vals = [r.ndcg_at_5 for r in answerable if r.ndcg_at_5 is not None]

    mean_recall = sum(recall_vals) / len(recall_vals) if recall_vals else 0.0
    mean_mrr = sum(mrr_vals) / len(mrr_vals) if mrr_vals else 0.0
    mean_ndcg = sum(ndcg_vals) / len(ndcg_vals) if ndcg_vals else 0.0

    # Refusal metrics
    unans_refused = sum(1 for r in unanswerable if r.refused)
    ans_refused = sum(1 for r in answerable if r.refused)

    unans_rate = unans_refused / len(unanswerable) if unanswerable else 0.0
    false_refusal_rate = ans_refused / len(answerable) if answerable else 0.0

    correct_decisions = (len(answerable) - ans_refused) + unans_refused
    refusal_acc = correct_decisions / len(results)

    # Citation validity rate across queries where citations were verified
    cited = [r for r in results if r.citation_all_valid is not None]
    valid_citations = sum(1 for r in cited if r.citation_all_valid is True)
    citation_rate = valid_citations / len(cited) if cited else 0.0

    # Latencies
    latencies = [r.retrieval_ms for r in results]

    return Tier1AggregateMetrics(
        total_queries=len(results),
        answerable_queries=len(answerable),
        unanswerable_queries=len(unanswerable),
        mean_recall_at_20=round(mean_recall, 4),
        mean_mrr_at_5=round(mean_mrr, 4),
        mean_ndcg_at_5=round(mean_ndcg, 4),
        citation_validity_rate=round(citation_rate, 4),
        refusal_accuracy=round(refusal_acc, 4),
        unanswerable_refusal_rate=round(unans_rate, 4),
        false_refusal_rate=round(false_refusal_rate, 4),
        p50_retrieval_ms=round(compute_percentile(latencies, 50.0), 2),
        p95_retrieval_ms=round(compute_percentile(latencies, 95.0), 2),
    )
