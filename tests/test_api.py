"""Offline unit tests for Typer CLI commands and FastAPI REST/SSE endpoints."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from incident_rag.api.cli import app as cli_app
from incident_rag.api.server import create_app
from incident_rag.config import AblationConfig, AblationVersion
from incident_rag.core.exceptions import IncidentRAGError, StorageConnectionError
from incident_rag.core.schemas import (
    GoldenQuery,
    QueryPlan,
    QueryTrace,
    RAGResponse,
    RetrievedChunk,
    StageLatencyMs,
)
from incident_rag.evals.runner import (
    AblationSuiteReport,
    EvaluatedQueryTrace,
    VersionEvalReport,
)
from incident_rag.evals.tier1_metrics import Tier1AggregateMetrics
from incident_rag.ingestion.pipeline import IngestionStats
from incident_rag.retrieval.pipeline import RetrievalResult

# ---------------------------------------------------------------------------
# Test Doubles & Fixtures
# ---------------------------------------------------------------------------


def make_fake_rag_response(
    answer: str = "BGP route leak caused network isolation [pm_cloudflare_2022_p001].",
    refusal_reason: str | None = None,
    valid_citations: list[str] | None = None,
    invalid_citations: list[str] | None = None,
) -> RAGResponse:
    """Build a synthetic RAGResponse for offline unit testing."""
    trace = QueryTrace(
        trace_id="tr_001",
        ablation_version=AblationVersion.V4_FULL,
        query_plan=QueryPlan(original_query="What caused the incident?"),
        retrieved_child_ids=["pm_cloudflare_2022_c001"],
        rerank_scores={"pm_cloudflare_2022_c001": 0.88 if not refusal_reason else 0.12},
        passed_confidence_gate=refusal_reason is None,
        hydrated_parent_ids=["pm_cloudflare_2022_p001"],
        cited_ids=valid_citations or ["pm_cloudflare_2022_p001"],
        invalid_cited_ids=invalid_citations or [],
        latencies=StageLatencyMs(
            analyze_ms=2.0,
            embed_ms=10.0,
            search_ms=15.0,
            rerank_ms=12.0,
            hydrate_ms=3.0,
            ttft_ms=25.0,
            generate_ms=50.0,
            total_ms=92.0,
        ),
        prompt_tokens=100,
        completion_tokens=25,
    )
    return RAGResponse(
        answer=answer,
        refused=refusal_reason is not None,
        refusal_reason=refusal_reason,
        citations=valid_citations or ["pm_cloudflare_2022_p001"],
        trace=trace,
    )


class FakeGenerationPipeline:
    """Mock GenerationPipeline returning controlled sync and streaming outputs."""

    def __init__(
        self,
        response: RAGResponse | None = None,
        error_to_raise: Exception | None = None,
    ) -> None:
        self.response = response or make_fake_rag_response()
        self.error_to_raise = error_to_raise

    async def run(
        self,
        query: str,
        version: AblationVersion,
        config: AblationConfig | None = None,
    ) -> RAGResponse:
        """Return canned RAG response or raise simulated error."""
        if self.error_to_raise:
            raise self.error_to_raise
        return self.response

    async def stream(
        self,
        query: str,
        version: AblationVersion,
        config: AblationConfig | None = None,
    ) -> AsyncIterator[str | RAGResponse]:
        """Yield text token chunks and terminal RAG response."""
        if self.error_to_raise:
            raise self.error_to_raise
        if self.response.refusal_reason:
            yield self.response
            return
        yield "BGP route "
        yield "leak caused "
        yield "isolation. "
        yield self.response


class FakeIngestionPipeline:
    """Mock IngestionPipeline returning synthetic indexing statistics."""

    def __init__(
        self,
        stats: IngestionStats | None = None,
        error_to_raise: Exception | None = None,
    ) -> None:
        self.stats = stats or IngestionStats(
            total_docs=10,
            processed_docs=8,
            skipped_docs=2,
            parent_chunks_written=32,
            child_chunks_written=96,
            elapsed_ms=350.0,
        )
        self.error_to_raise = error_to_raise

    def run(
        self,
        manifest_path: Path,
        force_reindex: bool = False,
        batch_size: int = 16,
    ) -> IngestionStats:
        """Return canned ingestion statistics or raise error."""
        if self.error_to_raise:
            raise self.error_to_raise
        return self.stats


class FakeAblationRunner:
    """Mock AblationRunner returning pre-configured comparative reports."""

    def __init__(self, report: AblationSuiteReport) -> None:
        self.report = report

    async def run_ladder(
        self,
        queries: list[GoldenQuery],
        versions: list[AblationVersion] | None = None,
        run_tier2: bool = False,
    ) -> AblationSuiteReport:
        """Return preset ablation report."""
        return self.report


class FakeRetrievalPipeline:
    """Mock RetrievalPipeline returning distinct top scores by query type."""

    async def retrieve(
        self,
        query: str,
        config: AblationConfig | None = None,
    ) -> RetrievalResult:
        """Return synthetic retrieval result with score reflecting query intention."""
        is_unanswerable = "unanswerable" in query.lower() or "missing" in query.lower()
        score = 0.15 if is_unanswerable else 0.85
        chunk = RetrievedChunk(
            chunk_id="chunk_001",
            parent_id="parent_001",
            doc_id="doc_001",
            score=score,
            rerank_score=score,
            source_stage="reranked",
            text="Simulated chunk evidence.",
            section_path="Root Cause",
            entity="Cloudflare",
            doc_type="postmortem",
        )
        return RetrievalResult(
            query_plan=QueryPlan(original_query=query),
            child_chunks=[chunk],
            hydrated_parents=[],
            rerank_scores={"chunk_001": score},
            passed_confidence_gate=not is_unanswerable,
        )


def _build_sample_ablation_report() -> AblationSuiteReport:
    """Construct minimal valid AblationSuiteReport for CLI tests."""
    v0_metrics = Tier1AggregateMetrics(
        total_queries=10,
        answerable_queries=8,
        unanswerable_queries=2,
        mean_recall_at_20=0.60,
        mean_mrr_at_5=0.50,
        mean_ndcg_at_5=0.55,
        citation_validity_rate=0.70,
        refusal_accuracy=0.50,
        unanswerable_refusal_rate=0.0,
        false_refusal_rate=0.0,
        p50_retrieval_ms=80.0,
        p95_retrieval_ms=120.0,
    )
    v4_metrics = Tier1AggregateMetrics(
        total_queries=10,
        answerable_queries=8,
        unanswerable_queries=2,
        mean_recall_at_20=0.92,
        mean_mrr_at_5=0.88,
        mean_ndcg_at_5=0.90,
        citation_validity_rate=0.98,
        refusal_accuracy=0.95,
        unanswerable_refusal_rate=1.0,
        false_refusal_rate=0.0,
        p50_retrieval_ms=190.0,
        p95_retrieval_ms=280.0,
    )
    return AblationSuiteReport(
        run_timestamp_utc="2026-11-22T22:00:00Z",
        total_queries=10,
        version_reports={
            AblationVersion.V0_NAIVE.value: VersionEvalReport(
                version=AblationVersion.V0_NAIVE,
                tier1_metrics=v0_metrics,
            ),
            AblationVersion.V4_FULL.value: VersionEvalReport(
                version=AblationVersion.V4_FULL,
                tier1_metrics=v4_metrics,
            ),
        },
    )


# ---------------------------------------------------------------------------
# CLI Command Unit Tests
# ---------------------------------------------------------------------------


def test_cli_ingest_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify 'incident-rag ingest' invokes pipeline and prints statistics table."""
    manifest_file = tmp_path / "manifest.jsonl"
    manifest_file.write_text('{"doc_id": "test"}\n', encoding="utf-8")

    fake_pipeline = FakeIngestionPipeline()
    monkeypatch.setattr(
        "incident_rag.api.cli.build_ingestion_pipeline",
        lambda *args, **kwargs: fake_pipeline,
    )

    runner = CliRunner()
    result = runner.invoke(cli_app, ["ingest", "--manifest", str(manifest_file)])

    assert result.exit_code == 0
    assert "Ingestion Complete" in result.output
    assert "Total documents" in result.output
    assert "10" in result.output


def test_cli_query_non_streaming_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify 'incident-rag query' prints grounded answer, citations, and trace."""
    fake_pipeline = FakeGenerationPipeline()
    monkeypatch.setattr(
        "incident_rag.api.cli.build_generation_pipeline",
        lambda *args, **kwargs: fake_pipeline,
    )

    runner = CliRunner()
    result = runner.invoke(cli_app, ["query", "What caused the outage?"])

    assert result.exit_code == 0
    assert "BGP route leak" in result.output
    assert "Status: ANSWERED" in result.output
    assert "Valid Citations" in result.output
    assert "pm_cloudflare_2022_p001" in result.output
    assert "Latency: total=92.0ms" in result.output


def test_cli_query_stream_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify 'incident-rag query --stream' streams tokens and prints trace."""
    fake_pipeline = FakeGenerationPipeline()
    monkeypatch.setattr(
        "incident_rag.api.cli.build_generation_pipeline",
        lambda *args, **kwargs: fake_pipeline,
    )

    runner = CliRunner()
    result = runner.invoke(cli_app, ["query", "Explain the outage", "--stream"])

    assert result.exit_code == 0
    assert "BGP route leak" in result.output
    assert "Status: ANSWERED" in result.output
    assert "Latency: total=92.0ms" in result.output


def test_cli_query_storage_error_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify storage connection failures yield concise error and exit code 1."""
    def raise_storage_err(*args: Any, **kwargs: Any) -> Any:
        raise StorageConnectionError("Unable to connect to Qdrant cluster at localhost:6333")

    monkeypatch.setattr("incident_rag.api.cli.build_generation_pipeline", raise_storage_err)

    runner = CliRunner()
    result = runner.invoke(cli_app, ["query", "Test query"])

    assert result.exit_code == 1
    assert "Query execution failed" in result.output
    assert "localhost:6333" in result.output


def test_cli_eval_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify 'incident-rag eval' produces markdown table and report artifacts."""
    dataset_file = tmp_path / "golden.jsonl"
    record = {
        "query_id": "q1",
        "query": "BGP route leak details",
        "category": "single_incident",
        "gold_doc_ids": ["doc1"],
        "gold_parent_ids": ["p1"],
        "reference_answer": "Valid reference answer",
        "must_refuse": False,
    }
    dataset_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    out_dir = tmp_path / "reports"
    fake_report = _build_sample_ablation_report()
    fake_runner = FakeAblationRunner(fake_report)

    monkeypatch.setattr(
        "incident_rag.api.cli.build_ablation_runner",
        lambda *args, **kwargs: fake_runner,
    )

    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        ["eval", "--dataset", str(dataset_file), "--output-dir", str(out_dir)],
    )

    assert result.exit_code == 0
    assert "Recall@20" in result.output
    assert "V4_FULL" in result.output
    assert (out_dir / "ablation_diff.md").is_file()
    assert (out_dir / "ablation_report.json").is_file()


def test_cli_calibrate_gate_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify 'incident-rag calibrate-gate' computes and displays threshold."""
    dataset_file = tmp_path / "golden.jsonl"
    records = [
        {
            "query_id": "q1",
            "query": "Valid BGP postmortem query",
            "category": "single_incident",
            "gold_doc_ids": ["doc1"],
            "gold_parent_ids": ["p1"],
            "reference_answer": "Valid reference answer",
            "must_refuse": False,
        },
        {
            "query_id": "q2",
            "query": "Missing incident unanswerable",
            "category": "adversarial_unanswerable",
            "gold_doc_ids": [],
            "gold_parent_ids": [],
            "reference_answer": "Cannot be answered",
            "must_refuse": True,
        },
    ]
    with open(dataset_file, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")

    fake_retriever = FakeRetrievalPipeline()
    monkeypatch.setattr(
        "incident_rag.api.cli.build_retrieval_pipeline",
        lambda *args, **kwargs: fake_retriever,
    )

    runner = CliRunner()
    result = runner.invoke(cli_app, ["calibrate-gate", "--dataset", str(dataset_file)])

    assert result.exit_code == 0
    assert "Confidence Gate Calibration" in result.output
    assert "Suggested Threshold:" in result.output
    assert "0.5" in result.output


def test_cli_device_and_rerank_model_options_forwarded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify --device and --rerank-model options propagate cleanly without live GPU."""
    dataset_file = tmp_path / "golden.jsonl"
    record = {
        "query_id": "q1",
        "query": "BGP route leak details",
        "category": "single_incident",
        "gold_doc_ids": ["doc1"],
        "gold_parent_ids": ["p1"],
        "reference_answer": "Valid reference answer",
        "must_refuse": False,
    }
    dataset_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    captured: dict[str, Any] = {}
    fake_report = _build_sample_ablation_report()
    fake_runner = FakeAblationRunner(fake_report)

    def fake_build_runner(*args: Any, **kwargs: Any) -> FakeAblationRunner:
        captured["eval_kwargs"] = kwargs
        return fake_runner

    def fake_build_gen(*args: Any, **kwargs: Any) -> FakeGenerationPipeline:
        captured["query_kwargs"] = kwargs
        return FakeGenerationPipeline()

    monkeypatch.setattr("incident_rag.api.cli.build_ablation_runner", fake_build_runner)
    monkeypatch.setattr("incident_rag.api.cli.build_generation_pipeline", fake_build_gen)

    runner = CliRunner()
    eval_res = runner.invoke(
        cli_app,
        [
            "eval",
            "--dataset",
            str(dataset_file),
            "--output-dir",
            str(tmp_path / "reports"),
            "--device",
            "cpu",
            "--rerank-model",
            "BAAI/bge-reranker-base",
        ],
    )
    assert eval_res.exit_code == 0
    assert captured["eval_kwargs"]["device"] == "cpu"
    assert captured["eval_kwargs"]["rerank_model"] == "BAAI/bge-reranker-base"
    assert "Execution Device: cpu" in eval_res.output

    query_res = runner.invoke(cli_app, ["query", "Test question", "--device", "cuda"])
    assert query_res.exit_code == 0
    assert captured["query_kwargs"]["device"] == "cuda"

    invalid_res = runner.invoke(cli_app, ["query", "Test question", "--device", "tpu"])
    assert invalid_res.exit_code == 2


def test_cli_audit_judge_blind_interaction_and_output(tmp_path: Path) -> None:
    """Verify 'incident-rag audit-judge' hides judge output during labeling and saves audit JSON."""
    report = _build_sample_ablation_report()
    traces = [
        EvaluatedQueryTrace(
            query_id="q1",
            category="single_incident",
            query_text="What triggered the 2022 outage?",
            reference_answer="BGP prefix withdrawal.",
            generated_answer="BGP prefix withdrawal [p1].",
            refused=False,
            retrieved_parent_ids=["p1"],
            faithfulness_verdict="PASS",
            faithfulness_reason="HIDDEN_FAITH_REASON",
            correctness_verdict="PASS",
            correctness_reason="HIDDEN_CORR_REASON_1",
        ),
        EvaluatedQueryTrace(
            query_id="q2",
            category="exact_identifier",
            query_text="What is frame 0x07?",
            reference_answer="GOAWAY frame.",
            generated_answer="SETTINGS frame.",
            refused=False,
            retrieved_parent_ids=["p2"],
            faithfulness_verdict="PASS",
            faithfulness_reason="Grounded in wrong chunk",
            correctness_verdict="FAIL",
            correctness_reason="HIDDEN_CORR_REASON_2",
        ),
    ]
    report.version_reports[AblationVersion.V4_FULL.value].evaluated_traces = traces

    report_path = tmp_path / "ablation_report.json"
    audit_output_path = tmp_path / "human_audit.json"
    report_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    runner = CliRunner()
    # Provide labels for 2 non-refused traces: Faithfulness, Correctness, Notes
    simulated_stdin = "p\np\naccurate\np\np\nhuman saw match\n"
    result = runner.invoke(
        cli_app,
        [
            "audit-judge",
            "--report",
            str(report_path),
            "--version",
            "V4_FULL",
            "--sample-size",
            "2",
            "--output",
            str(audit_output_path),
            "--seed",
            "42",
        ],
        input=simulated_stdin,
    )

    assert result.exit_code == 0, result.output
    assert "Judge Calibration Summary" in result.output
    assert "Disagreements (1):" in result.output
    assert "HIDDEN_CORR_REASON_2" in result.output

    # Ensure hidden reason did NOT leak into prompt display before summary
    summary_start = result.output.index("Judge Calibration Summary")
    prompt_phase = result.output[:summary_start]
    assert "HIDDEN_FAITH_REASON" not in prompt_phase
    assert "HIDDEN_CORR_REASON_1" not in prompt_phase
    assert "HIDDEN_CORR_REASON_2" not in prompt_phase

    assert audit_output_path.is_file()
    saved = json.loads(audit_output_path.read_text(encoding="utf-8"))
    assert saved["sample_size"] == 2
    assert len(saved["labels"]) == 2
    assert saved["correctness"]["agreement_rate"] == 0.5


# ---------------------------------------------------------------------------
# FastAPI REST & SSE Unit Tests
# ---------------------------------------------------------------------------


def test_fastapi_health_endpoint() -> None:
    """Verify 'GET /health' returns 200 with service metadata without live stores."""
    app = create_app()
    client = TestClient(app)

    response = client.get("/health")
    assert response.status_code == 200

    data = response.json()
    assert data["status"] == "ok"
    assert "collection_name" in data
    assert "dense_embed_model" in data
    assert "rerank_model" in data
    assert "generator_model" in data


def test_fastapi_query_post_success() -> None:
    """Verify 'POST /query' executes grounded query and returns valid RAGResponse."""
    fake_pipeline = FakeGenerationPipeline()
    app = create_app(generation_pipeline=fake_pipeline)
    client = TestClient(app)

    payload = {"query": "Explain the 2022 Cloudflare incident", "version": "V4_FULL"}
    response = client.post("/query", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert "answer" in data
    assert "BGP route leak" in data["answer"]
    assert data["refusal_reason"] is None
    assert data["trace"]["passed_confidence_gate"] is True


def test_fastapi_query_post_refused() -> None:
    """Verify 'POST /query' correctly returns gate-refused RAGResponse."""
    refusal_response = make_fake_rag_response(
        answer="I cannot answer this question based on the provided incident documents.",
        refusal_reason="confidence_gate_rejected",
    )
    fake_pipeline = FakeGenerationPipeline(response=refusal_response)
    app = create_app(generation_pipeline=fake_pipeline)
    client = TestClient(app)

    response = client.post("/query", json={"query": "Unanswerable query"})

    assert response.status_code == 200
    data = response.json()
    assert data["refusal_reason"] == "confidence_gate_rejected"
    assert data["trace"]["passed_confidence_gate"] is False


def test_fastapi_query_stream_sse() -> None:
    """Verify 'POST /query/stream' returns valid text/event-stream frames."""
    fake_pipeline = FakeGenerationPipeline()
    app = create_app(generation_pipeline=fake_pipeline)
    client = TestClient(app)

    response = client.post("/query/stream", json={"query": "Stream test"})

    assert response.status_code == 200
    assert "text/event-stream" in response.headers["content-type"]

    body = response.text
    assert "event: token" in body
    assert 'data: {"token": "BGP route "}' in body
    assert "event: done" in body
    assert '"passed_confidence_gate":true' in body


def test_fastapi_storage_error_mapping_503() -> None:
    """Verify StorageConnectionError maps cleanly to HTTP 503 JSON response."""
    error = StorageConnectionError("Qdrant service unreachable")
    fake_pipeline = FakeGenerationPipeline(error_to_raise=error)
    app = create_app(generation_pipeline=fake_pipeline)
    client = TestClient(app)

    response = client.post("/query", json={"query": "Test error"})

    assert response.status_code == 503
    data = response.json()
    assert data["error"] == "storage_unavailable"
    assert "Qdrant service unreachable" in data["detail"]


def test_fastapi_domain_error_mapping_500() -> None:
    """Verify unhandled IncidentRAGError maps cleanly to HTTP 500 JSON response."""
    error = IncidentRAGError("Internal parsing failure")
    fake_pipeline = FakeGenerationPipeline(error_to_raise=error)
    app = create_app(generation_pipeline=fake_pipeline)
    client = TestClient(app)

    response = client.post("/query", json={"query": "Test internal error"})

    assert response.status_code == 500
    data = response.json()
    assert data["error"] == "pipeline_error"
    assert "Internal parsing failure" in data["detail"]
