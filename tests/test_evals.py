"""Offline unit tests for golden dataset integrity, Tier 1 IR math, Tier 2 judge, and runner."""

import json
import math
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from incident_rag.config import AblationConfig, AblationVersion
from incident_rag.core.exceptions import EvalSchemaError
from incident_rag.core.schemas import (
    CorpusDocument,
    GoldenQuery,
    ParentChunk,
    QueryPlan,
    QueryTrace,
    RAGResponse,
    RetrievedChunk,
    StageLatencyMs,
)
from incident_rag.core.tokens import count_tokens
from incident_rag.evals.dataset import (
    load_golden_dataset,
    summarize_stratification,
    validate_golden_dataset,
)
from incident_rag.evals.judge_calibration import (
    HumanAuditLabel,
    build_judge_calibration_report,
    compute_binary_alignment,
    format_calibration_markdown,
    select_stratified_audit_sample,
)
from incident_rag.evals.runner import (
    AblationRunner,
    EvaluatedQueryTrace,
    format_markdown_diff_table,
    write_report_artifacts,
)
from incident_rag.evals.tier1_metrics import (
    QueryTier1Result,
    aggregate_tier1_metrics,
    compute_mrr_at_k,
    compute_ndcg_at_k,
    compute_percentile,
    compute_recall_at_k,
    evaluate_rag_response,
    extract_ranked_parent_ids,
)
from incident_rag.evals.tier2_judge import Tier2Judge
from incident_rag.ingestion.chunker import ParentChildChunker
from incident_rag.ingestion.parsers import parse_document
from incident_rag.retrieval.pipeline import RetrievalResult

# ---------------------------------------------------------------------------
# Test Doubles
# ---------------------------------------------------------------------------


class FakeJudgeLLMClient:
    """Mock LLMClient returning JSON judge verdicts for testing."""

    def __init__(self, canned_verdict: str | None = None) -> None:
        self.canned_verdict = canned_verdict or json.dumps({
            "verdict": "PASS",
            "evidence_quote": "Exact evidence quote",
            "reason": "Clear justification",
        })
        self.call_history: list[dict[str, str]] = []

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        response_format: dict[str, str] | None = None,
    ) -> tuple[str, int, int]:
        self.call_history.append({"system": system_prompt, "user": user_prompt})
        return self.canned_verdict, 50, 20

    async def stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> AsyncIterator[str]:
        yield self.canned_verdict


class FakeRetrievalPipelineForRunner:
    """Mock RetrievalPipeline returning predictable RetrievalResults."""

    def __init__(self, parent_ids: list[str]) -> None:
        self.parent_ids = parent_ids
        # In-memory parent store mock
        self.parent_store = self

    def get_parents(self, parent_ids: list[str]) -> list[ParentChunk]:
        return [
            ParentChunk(
                parent_id=pid,
                doc_id="doc_1",
                doc_type="postmortem",
                entity="cloudflare",
                section_path="Root",
                text=f"Text for {pid}",
                token_count=50,
                has_ascii_diagram=False,
                content_hash="h1",
            )
            for pid in parent_ids
        ]

    async def retrieve(self, query: str, config: AblationConfig) -> RetrievalResult:
        chunks = [
            RetrievedChunk(
                chunk_id=f"{pid}_c001",
                parent_id=pid,
                doc_id="doc_1",
                score=0.9,
                rerank_score=0.95,
                source_stage="reranked",
                text=f"Text for {pid}",
                section_path="Root",
                entity="cloudflare",
                doc_type="postmortem",
            )
            for pid in self.parent_ids
        ]
        return RetrievalResult(
            query_plan=QueryPlan(original_query=query, sub_queries=[query]),
            child_chunks=chunks,
            hydrated_parents=self.get_parents(self.parent_ids),
            rerank_scores={c.chunk_id: 0.95 for c in chunks},
            passed_confidence_gate=True,
            latencies=StageLatencyMs(total_ms=15.0),
            used_filter_fallback=False,
        )


class FakeGenerationPipelineForRunner:
    """Mock GenerationPipeline returning valid RAGResponses."""

    def __init__(self, retrieval_pipeline: FakeRetrievalPipelineForRunner) -> None:
        self.retrieval_pipeline = retrieval_pipeline

    async def run(
        self,
        query: str,
        version: AblationVersion,
        config: AblationConfig | None = None,
    ) -> RAGResponse:
        pids = self.retrieval_pipeline.parent_ids
        child_ids = [f"doc_1_c{i:04d}" for i in range(len(pids))]
        trace = QueryTrace(
            trace_id="test_trace",
            ablation_version=version,
            query_plan=QueryPlan(original_query=query, sub_queries=[query]),
            retrieved_child_ids=child_ids,
            ranked_parent_ids=pids,
            rerank_scores={cid: 0.9 for cid in child_ids},
            passed_confidence_gate=True,
            hydrated_parent_ids=pids,
            cited_ids=pids[:1],
            invalid_cited_ids=[],
            latencies=StageLatencyMs(
                total_ms=45.0,
                generate_ms=30.0,
                search_ms=10.0,
                rerank_ms=5.0,
            ),
            prompt_tokens=100,
            completion_tokens=25,
        )
        return RAGResponse(
            answer=f"Answer with citation [{pids[0] if pids else 'none'}]",
            refused=False,
            citations=pids[:1],
            trace=trace,
        )


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------


def test_golden_set_integrity_and_stratification() -> None:
    """Verify that evals/golden_set.jsonl exists, is stratified, and references real corpus IDs."""
    dataset_path = Path("evals/golden_set.jsonl")
    assert dataset_path.is_file(), "evals/golden_set.jsonl must exist"

    queries = load_golden_dataset(dataset_path)
    assert len(queries) == 50

    # Verify exact 10 queries per category
    stratification = summarize_stratification(queries)
    assert stratification == {
        "single_incident": 10,
        "exact_identifier": 10,
        "multi_doc_comparison": 10,
        "rfc_bridge": 10,
        "adversarial_unanswerable": 10,
    }

    # Verify all referenced doc_ids and parent_ids exist in local parsed corpus
    manifest_path = Path("data/corpus/manifest.jsonl")
    docs_by_id: dict[str, CorpusDocument] = {}
    with manifest_path.open("r", encoding="utf-8") as f:
        for line in f:
            doc = CorpusDocument.model_validate(json.loads(line.strip()))
            docs_by_id[doc.doc_id] = doc

    chunker = ParentChildChunker()
    all_parent_ids: set[str] = set()
    for doc in docs_by_id.values():
        sections = parse_document(doc)
        parents, _ = chunker.chunk_document(doc, sections)
        for p in parents:
            all_parent_ids.add(p.parent_id)

    # validate_golden_dataset raises EvalSchemaError if any invariant or reference is broken
    validate_golden_dataset(
        queries,
        valid_doc_ids=set(docs_by_id.keys()),
        valid_parent_ids=all_parent_ids,
    )


def test_holdout_set_integrity_and_stratification() -> None:
    """Verify evals/holdout_set.jsonl has 20 distinct queries grounded in real corpus IDs."""
    holdout_path = Path("evals/holdout_set.jsonl")
    assert holdout_path.is_file(), "evals/holdout_set.jsonl must exist"

    holdout_queries = load_golden_dataset(holdout_path)
    assert len(holdout_queries) == 20

    stratification = summarize_stratification(holdout_queries)
    assert stratification == {
        "single_incident": 4,
        "exact_identifier": 4,
        "multi_doc_comparison": 3,
        "rfc_bridge": 3,
        "adversarial_unanswerable": 6,
    }

    golden_queries = load_golden_dataset(Path("evals/golden_set.jsonl"))
    golden_ids = {q.query_id for q in golden_queries}
    golden_texts = {q.query.strip().lower() for q in golden_queries}
    for query in holdout_queries:
        assert query.query_id not in golden_ids
        assert query.query.strip().lower() not in golden_texts

    manifest_path = Path("data/corpus/manifest.jsonl")
    docs_by_id: dict[str, CorpusDocument] = {}
    with manifest_path.open("r", encoding="utf-8") as f:
        for line in f:
            doc = CorpusDocument.model_validate(json.loads(line.strip()))
            docs_by_id[doc.doc_id] = doc

    chunker = ParentChildChunker()
    all_parent_ids: set[str] = set()
    for doc in docs_by_id.values():
        sections = parse_document(doc)
        parents, _ = chunker.chunk_document(doc, sections)
        for p in parents:
            all_parent_ids.add(p.parent_id)

    validate_golden_dataset(
        holdout_queries,
        valid_doc_ids=set(docs_by_id.keys()),
        valid_parent_ids=all_parent_ids,
    )


def test_golden_dataset_validation_invariants(tmp_path: Path) -> None:
    """Verify validate_golden_dataset raises EvalSchemaError on invariant violations."""
    # 1. Answerable query missing gold references
    bad_answerable = [
        GoldenQuery(
            query_id="q1",
            query="test",
            category="single_incident",
            gold_doc_ids=[],
            gold_parent_ids=[],
            reference_answer="ans",
            must_refuse=False,
        )
    ]
    with pytest.raises(EvalSchemaError, match="must provide non-empty"):
        validate_golden_dataset(bad_answerable)

    # 2. Unanswerable query containing gold references
    bad_unanswerable = [
        GoldenQuery(
            query_id="q2",
            query="test",
            category="adversarial_unanswerable",
            gold_doc_ids=["doc_1"],
            gold_parent_ids=["p_1"],
            reference_answer="ans",
            must_refuse=True,
        )
    ]
    with pytest.raises(EvalSchemaError, match="must have empty gold_doc_ids"):
        validate_golden_dataset(bad_unanswerable)

    # 3. Missing file raises EvalSchemaError
    with pytest.raises(EvalSchemaError, match="does not exist"):
        load_golden_dataset(tmp_path / "nonexistent.jsonl")


def test_tier1_ir_math_functions() -> None:
    """Verify Recall@k, MRR@k, NDCG@k, and percentile calculations against hand-solved math."""
    # Recall@k
    assert compute_recall_at_k(["p1", "p2", "p3"], ["p1", "p4"], k=2) == 0.5
    assert compute_recall_at_k(["p1", "p4"], ["p1", "p4"], k=2) == 1.0
    assert compute_recall_at_k([], ["p1"], k=5) == 0.0

    # MRR@k (rank 2 -> 1/2 = 0.5)
    assert compute_mrr_at_k(["p3", "p1", "p2"], ["p1"], k=5) == 0.5
    # Beyond k=2 cutoff
    assert compute_mrr_at_k(["p3", "p4", "p1"], ["p1"], k=2) == 0.0

    # NDCG@k binary relevance
    # Ranked: ["p3", "p1"], Gold: ["p1"] -> DCG = 1/log2(3), IDCG = 1/log2(2) = 1.0
    expected_ndcg = (1.0 / math.log2(3)) / 1.0
    assert abs(compute_ndcg_at_k(["p3", "p1"], ["p1"], k=5) - expected_ndcg) < 1e-5
    assert compute_ndcg_at_k(["p1"], ["p1"], k=5) == 1.0

    # Percentiles
    vals = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert compute_percentile(vals, 50.0) == 30.0
    assert compute_percentile(vals, 95.0) == 50.0
    assert compute_percentile([], 95.0) == 0.0


def test_extract_ranked_parent_ids_preserves_order_and_deduplicates() -> None:
    """Verify deduplication preserves first-seen retrieval ranking order."""
    chunks = [
        RetrievedChunk(
            chunk_id=f"c_{i}",
            parent_id=pid,
            doc_id="d1",
            score=1.0,
            source_stage="dense",
            text="t",
            section_path="s",
            entity="cloudflare",
            doc_type="postmortem",
        )
        for i, pid in enumerate(["p1", "p1", "p2", "p3", "p2", "p4"])
    ]
    ranked = extract_ranked_parent_ids(chunks)
    assert ranked == ["p1", "p2", "p3", "p4"]


def test_tier1_aggregation_and_refusal_rates() -> None:
    """Verify aggregation excludes unanswerable queries from IR math and calculates rates."""
    results = [
        # Answerable: 1 successful, 1 falsely refused
        QueryTier1Result(
            query_id="a1",
            category="single_incident",
            must_refuse=False,
            refused=False,
            recall_at_20=1.0,
            mrr_at_5=1.0,
            ndcg_at_5=1.0,
            citation_all_valid=True,
            retrieval_ms=10.0,
        ),
        QueryTier1Result(
            query_id="a2",
            category="single_incident",
            must_refuse=False,
            refused=True,
            recall_at_20=0.0,
            mrr_at_5=0.0,
            ndcg_at_5=0.0,
            citation_all_valid=None,
            retrieval_ms=10.0,
        ),
        # Unanswerable: both correctly refused
        QueryTier1Result(
            query_id="u1",
            category="adversarial_unanswerable",
            must_refuse=True,
            refused=True,
            retrieval_ms=5.0,
        ),
        QueryTier1Result(
            query_id="u2",
            category="adversarial_unanswerable",
            must_refuse=True,
            refused=True,
            retrieval_ms=5.0,
        ),
    ]

    agg = aggregate_tier1_metrics(results)
    assert agg.total_queries == 4
    assert agg.answerable_queries == 2
    assert agg.unanswerable_queries == 2
    # IR metrics computed over answerable (1.0 and 0.0 -> average 0.5)
    assert agg.mean_recall_at_20 == 0.5
    assert agg.unanswerable_refusal_rate == 1.0  # 2/2 refused
    assert agg.false_refusal_rate == 0.5        # 1/2 falsely refused
    assert agg.refusal_accuracy == 0.75         # 3/4 correct decisions


def test_tier2_judge_json_parsing_and_error_handling() -> None:
    """Verify Tier2Judge parses raw and Markdown-fenced JSON and raises on invalid output."""
    judge = Tier2Judge(llm_client=FakeJudgeLLMClient())

    # Raw JSON
    raw = '{"verdict": "PASS", "evidence_quote": "q", "reason": "r"}'
    v1 = judge._parse_judge_verdict(raw)
    assert v1.verdict == "PASS"

    # Markdown-fenced JSON
    fenced = '```json\n{"verdict": "FAIL", "evidence_quote": "none", "reason": "bad"}\n```'
    v2 = judge._parse_judge_verdict(fenced)
    assert v2.verdict == "FAIL"

    # Malformed JSON
    with pytest.raises(EvalSchemaError, match="Failed to parse"):
        judge._parse_judge_verdict("Not a JSON object")


@pytest.mark.asyncio
async def test_tier2_judge_refusal_skips_faithfulness() -> None:
    """Verify refused response skips faithfulness judging and evaluates correctness only."""
    fake_llm = FakeJudgeLLMClient()
    judge = Tier2Judge(llm_client=fake_llm)

    golden = GoldenQuery(
        query_id="u1",
        query="Out of corpus question?",
        category="adversarial_unanswerable",
        reference_answer="Refusal expected",
        must_refuse=True,
    )
    refused_response = RAGResponse(
        answer="I cannot answer this based on the corpus.",
        refused=True,
        refusal_reason="confidence_gate_rejected",
        citations=[],
        trace=QueryTrace(
            trace_id="t1",
            ablation_version=AblationVersion.V3_RERANK_GATE,
            query_plan=QueryPlan(original_query="q", sub_queries=["q"]),
            passed_confidence_gate=False,
        ),
    )

    res = await judge.evaluate_one(golden, refused_response, evidence_parents=[])
    assert res.faithfulness is None
    assert res.correctness.verdict == "PASS"
    # Faithfulness LLM call skipped, only 1 correctness call executed
    assert len(fake_llm.call_history) == 1


@pytest.mark.asyncio
async def test_ablation_runner_markdown_table_and_report_artifacts(tmp_path: Path) -> None:
    """Verify AblationRunner produces valid Markdown diff tables and persisted files."""
    retrieval_pipe = FakeRetrievalPipelineForRunner(parent_ids=["pm_cloudflare_2022_f57174_p001"])
    gen_pipe = FakeGenerationPipelineForRunner(retrieval_pipe)
    judge = Tier2Judge(llm_client=FakeJudgeLLMClient())

    runner = AblationRunner(
        retrieval_pipeline=retrieval_pipe,  # type: ignore[arg-type]
        generation_pipeline=gen_pipe,        # type: ignore[arg-type]
        tier2_judge=judge,
    )

    queries = [
        GoldenQuery(
            query_id="si_01",
            query="Cloudflare 2022 outage?",
            category="single_incident",
            gold_doc_ids=["pm_cloudflare_2022_f57174"],
            gold_parent_ids=["pm_cloudflare_2022_f57174_p001"],
            reference_answer="Route withdrawal",
            must_refuse=False,
        )
    ]

    suite = await runner.run_ladder(
        queries=queries,
        versions=[AblationVersion.V0_NAIVE, AblationVersion.V4_FULL],
        run_tier2=True,
    )

    assert "V0_NAIVE" in suite.version_reports
    assert "V4_FULL" in suite.version_reports
    assert suite.version_reports["V0_NAIVE"].tier1_metrics.mean_recall_at_20 == 1.0
    assert suite.version_reports["V4_FULL"].tier1_metrics.mean_recall_at_20 == 1.0
    assert suite.version_reports["V0_NAIVE"].tier1_metrics.p95_retrieval_ms == 15.0
    assert len(suite.version_reports["V4_FULL"].evaluated_traces) == 1
    persisted_trace = suite.version_reports["V4_FULL"].evaluated_traces[0]
    assert persisted_trace.query_id == "si_01"
    assert persisted_trace.correctness_verdict == "PASS"
    assert persisted_trace.faithfulness_verdict == "PASS"

    table_md = format_markdown_diff_table(suite)
    assert "| Version | Recall@20 |" in table_md
    assert "**V0_NAIVE**" in table_md
    assert "**V4_FULL**" in table_md

    md_path, json_path = write_report_artifacts(suite, tmp_path)
    assert md_path.is_file()
    assert json_path.is_file()

    saved_json = json.loads(json_path.read_text(encoding="utf-8"))
    assert saved_json["total_queries"] == 1


@pytest.mark.asyncio
async def test_tier2_judge_truncates_oversized_evidence_context() -> None:
    """Verify Tier2Judge bounds evidence prompt size when given massive parent chunks."""
    fake_llm = FakeJudgeLLMClient()
    # Configure judge with max_context_tokens=1000 (~3500 chars)
    judge = Tier2Judge(llm_client=fake_llm, max_context_tokens=1000)

    golden = GoldenQuery(
        query_id="si_01",
        query="Explain outage",
        category="single_incident",
        gold_doc_ids=["doc_1"],
        gold_parent_ids=["p_massive_1"],
        reference_answer="Root cause",
        must_refuse=False,
    )
    rag_response = RAGResponse(
        answer="Answer based on evidence [p_massive_1].",
        refused=False,
        citations=["p_massive_1"],
        trace=QueryTrace(
            trace_id="t1",
            ablation_version=AblationVersion.V4_FULL,
            query_plan=QueryPlan(original_query="q", sub_queries=["q"]),
            passed_confidence_gate=True,
        ),
    )

    # 3 massive parents totaling ~25,000 characters
    massive_parents = [
        ParentChunk(
            parent_id=f"p_massive_{i}",
            doc_id=f"doc_{i}",
            entity="ietf",
            doc_type="rfc",
            rfc_number="9999",
            text="RFC specification technical content with tables and diagrams. " * 150,
            section_path="4.2 Protocol Format",
            content_hash="h",
            token_count=1500,
            has_ascii_diagram=False,
        )
        for i in range(3)
    ]

    await judge.evaluate_one(golden, rag_response, massive_parents)

    assert len(fake_llm.call_history) == 2
    faithfulness_call = next(
        c for c in fake_llm.call_history if "Evidence Chunks" in c["user"]
    )
    user_prompt = faithfulness_call["user"]

    assert "[... truncated to fit context budget]" in user_prompt
    assert "### User Question\nExplain outage\n\n" in user_prompt
    assert count_tokens(user_prompt) <= 1050


def test_evaluate_rag_response_isolates_retrieval_latency() -> None:
    """Verify evaluate_rag_response sums pure retrieval sub-stages excluding generate_ms."""
    golden = GoldenQuery(
        query_id="q1",
        query="What happened?",
        category="single_incident",
        gold_doc_ids=["doc_1"],
        gold_parent_ids=["p1"],
        reference_answer="Answer",
        must_refuse=False,
    )
    trace = QueryTrace(
        trace_id="t1",
        ablation_version=AblationVersion.V4_FULL,
        query_plan=QueryPlan(original_query="q", sub_queries=["q"]),
        retrieved_child_ids=["c1"],
        ranked_parent_ids=["p1"],
        passed_confidence_gate=True,
        latencies=StageLatencyMs(
            analyze_ms=5.0,
            embed_ms=10.0,
            search_ms=15.0,
            rerank_ms=20.0,
            hydrate_ms=2.0,
            generate_ms=5000.0,  # simulate 5-second LLM generation
            total_ms=5052.0,
        ),
    )
    response = RAGResponse(
        answer="Answer [p1]",
        refused=False,
        citations=["p1"],
        trace=trace,
    )

    t1 = evaluate_rag_response(golden, response, ["p1"])
    # Pure retrieval: 5.0 + 10.0 + 15.0 + 20.0 + 2.0 = 52.0 ms
    assert t1.retrieval_ms == 52.0
    assert t1.recall_at_20 == 1.0


def test_judge_calibration_alignment_math_and_edge_cases() -> None:
    """Verify hand-calculated TPR, TNR, Balanced Accuracy, and Cohen's kappa."""
    # 1. Perfect agreement
    perfect = compute_binary_alignment(
        ["PASS", "PASS", "FAIL", "FAIL"],
        ["PASS", "PASS", "FAIL", "FAIL"],
    )
    assert perfect.tp == 2
    assert perfect.tn == 2
    assert perfect.fp == 0
    assert perfect.fn == 0
    assert perfect.agreement_rate == 1.0
    assert perfect.tpr == 1.0
    assert perfect.tnr == 1.0
    assert perfect.balanced_accuracy == 1.0
    assert perfect.cohens_kappa == 1.0

    # 2. Agreeableness bias: judge predicts PASS on every item -> TPR=1.0, TNR=0.0
    agreeable = compute_binary_alignment(["PASS", "FAIL"], ["PASS", "PASS"])
    assert agreeable.tp == 1
    assert agreeable.fp == 1
    assert agreeable.tpr == 1.0
    assert agreeable.tnr == 0.0
    assert agreeable.balanced_accuracy == 0.5
    assert agreeable.cohens_kappa == 0.0

    # 3. Known partial agreement: TP=2, FN=1, TN=2, FP=1 -> Po=4/6, Pe=0.5 -> kappa=1/3
    partial = compute_binary_alignment(
        ["PASS", "PASS", "PASS", "FAIL", "FAIL", "FAIL"],
        ["PASS", "PASS", "FAIL", "FAIL", "FAIL", "PASS"],
    )
    assert partial.tpr == 0.6667
    assert partial.tnr == 0.6667
    assert partial.balanced_accuracy == 0.6667
    assert partial.cohens_kappa == 0.3333

    # 4. Single-class edge cases (zero negatives or zero positives or empty)
    all_pos = compute_binary_alignment(["PASS", "PASS"], ["PASS", "PASS"])
    assert all_pos.tpr == 1.0
    assert all_pos.tnr is None
    assert all_pos.balanced_accuracy is None
    assert all_pos.cohens_kappa is None

    all_neg = compute_binary_alignment(["FAIL", "FAIL"], ["FAIL", "FAIL"])
    assert all_neg.tpr is None
    assert all_neg.tnr == 1.0
    assert all_neg.balanced_accuracy is None
    assert all_neg.cohens_kappa is None

    empty = compute_binary_alignment([], [])
    assert empty.n_samples == 0
    assert empty.tpr is None
    assert empty.cohens_kappa is None


def test_select_stratified_audit_sample_and_markdown_report() -> None:
    """Verify audit sampling balances PASS/FAIL and report builds valid Markdown table."""
    traces = [
        EvaluatedQueryTrace(
            query_id=f"pass_{i}",
            category="single_incident",
            query_text=f"Q pass {i}",
            reference_answer="Ref",
            generated_answer="Gen [p1]",
            refused=False,
            retrieved_parent_ids=["p1"],
            faithfulness_verdict="PASS",
            faithfulness_reason="Grounded",
            correctness_verdict="PASS",
            correctness_reason="Matches ref",
        )
        for i in range(15)
    ] + [
        EvaluatedQueryTrace(
            query_id=f"fail_{i}",
            category="single_incident",
            query_text=f"Q fail {i}",
            reference_answer="Ref",
            generated_answer="Bad gen",
            refused=False,
            retrieved_parent_ids=["p1"],
            faithfulness_verdict="FAIL",
            faithfulness_reason="Unsupported claim",
            correctness_verdict="FAIL",
            correctness_reason="Wrong answer",
        )
        for i in range(5)
    ]

    sample = select_stratified_audit_sample(traces, sample_size=6, seed=42)
    assert len(sample) == 6
    fail_count = sum(1 for item in sample if item.correctness_verdict == "FAIL")
    pass_count = sum(1 for item in sample if item.correctness_verdict == "PASS")
    assert fail_count == 3
    assert pass_count == 3

    labels = [
        HumanAuditLabel(
            query_id="q1",
            human_faithfulness="PASS",
            judge_faithfulness="PASS",
            human_correctness="PASS",
            judge_correctness="PASS",
        ),
        HumanAuditLabel(
            query_id="q2",
            human_faithfulness=None,
            judge_faithfulness=None,
            human_correctness="FAIL",
            judge_correctness="FAIL",
        ),
    ]
    report = build_judge_calibration_report(
        labels=labels,
        report_source="reports/ablation_report.json",
        version="V4_FULL",
    )
    md = format_calibration_markdown(report)
    assert "| Dimension | N | TP / TN / FP / FN |" in md
    assert "**Faithfulness**" in md
    assert "**Correctness**" in md


