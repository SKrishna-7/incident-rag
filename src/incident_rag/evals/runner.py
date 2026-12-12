"""Ablation ladder runner, Markdown comparison tables, and failure diagnostic reports."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from incident_rag.config import AblationConfig, AblationVersion, get_ablation_config
from incident_rag.core.exceptions import EvalSchemaError
from incident_rag.core.schemas import EvalCategory, GoldenQuery, ParentChunk, RAGResponse
from incident_rag.evals.tier1_metrics import (
    QueryTier1Result,
    Tier1AggregateMetrics,
    aggregate_tier1_metrics,
    evaluate_rag_response,
    evaluate_retrieval_query,
)
from incident_rag.evals.tier2_judge import (
    QueryTier2Result,
    Tier2AggregateMetrics,
    Tier2Judge,
)
from incident_rag.generation.pipeline import GenerationPipeline
from incident_rag.retrieval.pipeline import RetrievalPipeline


class EvaluatedQueryTrace(BaseModel):
    """Per-query Tier 2 evaluation trace persisted for both passing and failing queries."""

    model_config = ConfigDict(extra="forbid")

    query_id: str
    category: EvalCategory
    query_text: str
    reference_answer: str
    generated_answer: str
    refused: bool
    retrieved_parent_ids: list[str] = Field(default_factory=list)
    faithfulness_verdict: Literal["PASS", "FAIL"] | None = None
    faithfulness_reason: str | None = None
    correctness_verdict: Literal["PASS", "FAIL"]
    correctness_reason: str = ""


class FailedQueryRecord(BaseModel):
    """Detailed failure diagnostic for a query missing quality thresholds."""

    model_config = ConfigDict(extra="forbid")

    query_id: str
    category: EvalCategory
    failure_reasons: list[str]
    query_text: str
    generated_answer: str | None = None
    retrieved_parent_ids: list[str] = Field(default_factory=list)
    gold_parent_ids: list[str] = Field(default_factory=list)


class VersionEvalReport(BaseModel):
    """Evaluation summary and diagnostic failures for a specific ablation version."""

    model_config = ConfigDict(extra="forbid")

    version: AblationVersion
    tier1_metrics: Tier1AggregateMetrics
    tier2_metrics: Tier2AggregateMetrics | None = None
    category_tier1_breakdowns: dict[str, Tier1AggregateMetrics] = Field(
        default_factory=dict
    )
    query_tier1_results: list[QueryTier1Result] = Field(default_factory=list)
    query_tier2_results: list[QueryTier2Result] = Field(default_factory=list)
    evaluated_traces: list[EvaluatedQueryTrace] = Field(default_factory=list)
    failed_queries: list[FailedQueryRecord] = Field(default_factory=list)


class AblationSuiteReport(BaseModel):
    """Comparative report across multiple ablation versions with timestamp."""

    model_config = ConfigDict(extra="forbid")

    run_timestamp_utc: str
    total_queries: int
    version_reports: dict[str, VersionEvalReport] = Field(default_factory=dict)


class AblationRunner:
    """Executes evaluation ladders across ablation versions and generates reports."""

    def __init__(
        self,
        retrieval_pipeline: RetrievalPipeline,
        generation_pipeline: GenerationPipeline | None = None,
        tier2_judge: Tier2Judge | None = None,
        config_overrides: dict[AblationVersion, AblationConfig] | None = None,
    ) -> None:
        """Configure runner with pipelines, judge, and optional version overrides."""
        self.retrieval_pipeline = retrieval_pipeline
        self.generation_pipeline = generation_pipeline
        self.tier2_judge = tier2_judge
        self.config_overrides = config_overrides or {}

    async def run_version(
        self,
        version: AblationVersion,
        queries: list[GoldenQuery],
        run_tier2: bool = False,
    ) -> VersionEvalReport:
        """Run benchmark evaluation for a single ablation version."""
        config = self.config_overrides.get(version) or get_ablation_config(version)

        if not run_tier2:
            return await self._run_tier1_only(version, config, queries)

        if self.generation_pipeline is None or self.tier2_judge is None:
            raise EvalSchemaError(
                "Both GenerationPipeline and Tier2Judge must be provided when run_tier2=True"
            )

        return await self._run_two_tier(version, config, queries)

    async def run_ladder(
        self,
        queries: list[GoldenQuery],
        versions: list[AblationVersion] | None = None,
        run_tier2: bool = False,
    ) -> AblationSuiteReport:
        """Execute full ablation ladder across all requested versions."""
        ladder_versions = versions or list(AblationVersion)
        version_reports: dict[str, VersionEvalReport] = {}

        for version in ladder_versions:
            report = await self.run_version(version, queries, run_tier2=run_tier2)
            version_reports[version.value] = report

        return AblationSuiteReport(
            run_timestamp_utc=datetime.now(UTC).isoformat(),
            total_queries=len(queries),
            version_reports=version_reports,
        )

    async def _run_tier1_only(
        self,
        version: AblationVersion,
        config: AblationConfig,
        queries: list[GoldenQuery],
    ) -> VersionEvalReport:
        """Fast Tier 1 retrieval-only evaluation without LLM inference."""
        tier1_results: list[QueryTier1Result] = []
        failed_records: list[FailedQueryRecord] = []

        for golden in queries:
            result = await self.retrieval_pipeline.retrieve(golden.query, config)
            t1 = evaluate_retrieval_query(golden, result)
            tier1_results.append(t1)

            failures = self._check_tier1_failures(golden, t1)
            if failures:
                failed_records.append(
                    FailedQueryRecord(
                        query_id=golden.query_id,
                        category=golden.category,
                        failure_reasons=failures,
                        query_text=golden.query,
                        retrieved_parent_ids=t1.retrieved_parent_ids,
                        gold_parent_ids=golden.gold_parent_ids,
                    )
                )

        aggregates = aggregate_tier1_metrics(tier1_results)
        category_breakdowns = self._compute_category_breakdowns(queries, tier1_results)

        return VersionEvalReport(
            version=version,
            tier1_metrics=aggregates,
            tier2_metrics=None,
            category_tier1_breakdowns=category_breakdowns,
            query_tier1_results=tier1_results,
            query_tier2_results=[],
            failed_queries=failed_records,
        )

    async def _run_two_tier(
        self,
        version: AblationVersion,
        config: AblationConfig,
        queries: list[GoldenQuery],
    ) -> VersionEvalReport:
        """Full two-tier evaluation executing generation and LLM judge."""
        assert self.generation_pipeline is not None
        assert self.tier2_judge is not None

        tier1_results: list[QueryTier1Result] = []
        judge_inputs: list[tuple[GoldenQuery, RAGResponse, list[ParentChunk]]] = []

        for golden in queries:
            rag_res = await self.generation_pipeline.run(golden.query, version, config)
            # Ranked parents are pre-extracted in generation pipeline preserving retrieval order
            ranked_parents = rag_res.trace.ranked_parent_ids
            t1 = evaluate_rag_response(golden, rag_res, ranked_parents)
            tier1_results.append(t1)

            # Retrieve evidence parent chunks for faithfulness judge
            parent_store = self.generation_pipeline.retrieval_pipeline.parent_store
            evidence_parents = parent_store.get_parents(
                rag_res.trace.hydrated_parent_ids
            )
            judge_inputs.append((golden, rag_res, evidence_parents))

        t2_results, t2_aggregates = await self.tier2_judge.evaluate_batch(judge_inputs)

        evaluated_traces = self._build_evaluated_traces(
            queries, tier1_results, t2_results, judge_inputs
        )
        # Collect failure records across Tier 1 and Tier 2
        failed_records = self._audit_two_tier_failures(
            queries, tier1_results, t2_results, judge_inputs
        )
        aggregates = aggregate_tier1_metrics(tier1_results)
        category_breakdowns = self._compute_category_breakdowns(queries, tier1_results)

        return VersionEvalReport(
            version=version,
            tier1_metrics=aggregates,
            tier2_metrics=t2_aggregates,
            category_tier1_breakdowns=category_breakdowns,
            query_tier1_results=tier1_results,
            query_tier2_results=t2_results,
            evaluated_traces=evaluated_traces,
            failed_queries=failed_records,
        )

    def _build_evaluated_traces(
        self,
        queries: list[GoldenQuery],
        t1_results: list[QueryTier1Result],
        t2_results: list[QueryTier2Result],
        judge_inputs: list[tuple[GoldenQuery, RAGResponse, list[ParentChunk]]],
    ) -> list[EvaluatedQueryTrace]:
        """Persist per-query traces for both passing and failing Tier 2 items."""
        traces: list[EvaluatedQueryTrace] = []
        for golden, t1, t2, (_, rag_res, _) in zip(
            queries, t1_results, t2_results, judge_inputs, strict=True
        ):
            faith_verdict = t2.faithfulness.verdict if t2.faithfulness else None
            faith_reason = t2.faithfulness.reason if t2.faithfulness else None
            traces.append(
                EvaluatedQueryTrace(
                    query_id=golden.query_id,
                    category=golden.category,
                    query_text=golden.query,
                    reference_answer=golden.reference_answer,
                    generated_answer=rag_res.answer,
                    refused=rag_res.refused,
                    retrieved_parent_ids=t1.retrieved_parent_ids,
                    faithfulness_verdict=faith_verdict,
                    faithfulness_reason=faith_reason,
                    correctness_verdict=t2.correctness.verdict,
                    correctness_reason=t2.correctness.reason,
                )
            )
        return traces

    def _check_tier1_failures(
        self, golden: GoldenQuery, t1: QueryTier1Result
    ) -> list[str]:
        """Audit retrieval failures for missed recall or incorrect gate refusals."""
        failures: list[str] = []
        if not golden.must_refuse and t1.recall_at_20 is not None and t1.recall_at_20 < 1.0:
            failures.append(f"Incomplete recall@20 ({t1.recall_at_20:.2f})")
        if golden.must_refuse and not t1.refused:
            failures.append("Failed to refuse unanswerable query")
        if not golden.must_refuse and t1.refused:
            failures.append("False refusal on answerable query")
        return failures

    def _audit_two_tier_failures(
        self,
        queries: list[GoldenQuery],
        t1_results: list[QueryTier1Result],
        t2_results: list[QueryTier2Result],
        judge_inputs: list[tuple[GoldenQuery, RAGResponse, list[ParentChunk]]],
    ) -> list[FailedQueryRecord]:
        """Compile comprehensive failure report across Tier 1 and Tier 2 metrics."""
        failed: list[FailedQueryRecord] = []
        for golden, t1, t2, (_, rag_res, _) in zip(
            queries, t1_results, t2_results, judge_inputs, strict=True
        ):
            reasons = self._check_tier1_failures(golden, t1)
            if t1.citation_all_valid is False:
                reasons.append("Invalid or hallucinated citation IDs detected")
            if t2.faithfulness and t2.faithfulness.verdict == "FAIL":
                reasons.append(f"Faithfulness FAIL: {t2.faithfulness.reason}")
            if t2.correctness.verdict == "FAIL":
                reasons.append(f"Correctness FAIL: {t2.correctness.reason}")

            if reasons:
                failed.append(
                    FailedQueryRecord(
                        query_id=golden.query_id,
                        category=golden.category,
                        failure_reasons=reasons,
                        query_text=golden.query,
                        generated_answer=getattr(rag_res, "answer", None),
                        retrieved_parent_ids=t1.retrieved_parent_ids,
                        gold_parent_ids=golden.gold_parent_ids,
                    )
                )
        return failed

    def _compute_category_breakdowns(
        self,
        queries: list[GoldenQuery],
        tier1_results: list[QueryTier1Result],
    ) -> dict[str, Tier1AggregateMetrics]:
        """Compute aggregated Tier 1 metrics stratified by evaluation category."""
        grouped: dict[str, list[QueryTier1Result]] = {}
        for query, t1 in zip(queries, tier1_results, strict=True):
            cat = str(query.category)
            grouped.setdefault(cat, []).append(t1)

        return {cat: aggregate_tier1_metrics(res) for cat, res in grouped.items()}


def format_markdown_diff_table(report: AblationSuiteReport) -> str:
    """Format comparative ablation report into an interview-ready Markdown table."""
    headers = [
        "Version",
        "Recall@20",
        "MRR@5",
        "NDCG@5",
        "Refusal Acc",
        "Faithfulness",
        "Correctness",
        "P95 Retrieval (ms)",
    ]
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]

    v0_report = report.version_reports.get(AblationVersion.V0_NAIVE.value)
    v0_t1 = v0_report.tier1_metrics if v0_report else None

    for v_name, v_rep in report.version_reports.items():
        t1 = v_rep.tier1_metrics
        t2 = v_rep.tier2_metrics

        # Calculate deltas relative to V0 baseline
        r_diff = _format_delta(t1.mean_recall_at_20, v0_t1.mean_recall_at_20 if v0_t1 else None)
        m_diff = _format_delta(t1.mean_mrr_at_5, v0_t1.mean_mrr_at_5 if v0_t1 else None)
        n_diff = _format_delta(t1.mean_ndcg_at_5, v0_t1.mean_ndcg_at_5 if v0_t1 else None)

        faith_str = f"{t2.faithfulness_pass_rate:.2f}" if t2 else "N/A"
        corr_str = f"{t2.correctness_pass_rate:.2f}" if t2 else "N/A"

        row = [
            f"**{v_name}**",
            f"{t1.mean_recall_at_20:.2f}{r_diff}",
            f"{t1.mean_mrr_at_5:.2f}{m_diff}",
            f"{t1.mean_ndcg_at_5:.2f}{n_diff}",
            f"{t1.refusal_accuracy:.2f}",
            faith_str,
            corr_str,
            f"{t1.p95_retrieval_ms:.1f}",
        ]
        lines.append("| " + " | ".join(row) + " |")

    return "\n".join(lines)


def _format_delta(val: float, baseline: float | None) -> str:
    """Format delta string relative to baseline, omitting delta if baseline is absent."""
    if baseline is None:
        return ""
    diff = val - baseline
    if abs(diff) < 0.001:
        return ""
    sign = "+" if diff > 0 else ""
    return f" ({sign}{diff:.2f})"


def write_report_artifacts(
    report: AblationSuiteReport,
    output_dir: Path | str,
) -> tuple[Path, Path]:
    """Persist Markdown diff table and JSON evaluation report to output directory."""
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    md_file = out_path / "ablation_diff.md"
    json_file = out_path / "ablation_report.json"

    md_content = (
        f"# Ablation Ladder Comparison Report\n\n"
        f"**Run Timestamp (UTC):** `{report.run_timestamp_utc}`  \n"
        f"**Total Benchmark Queries:** `{report.total_queries}`\n\n"
        f"{format_markdown_diff_table(report)}\n"
    )
    md_file.write_text(md_content, encoding="utf-8")
    json_file.write_text(report.model_dump_json(indent=2), encoding="utf-8")

    return md_file, json_file
