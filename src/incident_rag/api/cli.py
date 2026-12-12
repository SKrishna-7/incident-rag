"""Command line interface for corpus ingestion, interactive querying, evals, and calibration."""

import asyncio
import statistics
from pathlib import Path
from typing import Annotated, Literal

import typer

from incident_rag.api.dependencies import (
    build_ablation_runner,
    build_generation_pipeline,
    build_ingestion_pipeline,
    build_retrieval_pipeline,
)
from incident_rag.config import AblationConfig, AblationVersion, Settings, get_ablation_config
from incident_rag.core.exceptions import EvalSchemaError, IncidentRAGError
from incident_rag.core.schemas import GoldenQuery, RAGResponse
from incident_rag.evals.dataset import load_golden_dataset
from incident_rag.evals.judge_calibration import (
    HumanAuditLabel,
    JudgeCalibrationReport,
    build_judge_calibration_report,
    find_disagreements,
    format_calibration_markdown,
    select_stratified_audit_sample,
)
from incident_rag.evals.runner import (
    AblationSuiteReport,
    EvaluatedQueryTrace,
    format_markdown_diff_table,
    write_report_artifacts,
)
from incident_rag.storage.providers import InferenceDevice

app = typer.Typer(
    name="incident-rag",
    help="Framework-free Advanced RAG and decoupled evaluation engine for Postmortems & RFCs.",
    no_args_is_help=True,
)


@app.command()
def ingest(
    manifest: Annotated[
        Path,
        typer.Option(
            "--manifest",
            "-m",
            help="Path to corpus manifest JSONL file.",
        ),
    ] = Path("data/corpus/manifest.jsonl"),
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Force re-indexing documents bypassing content hash check.",
        ),
    ] = False,
    contextual_headers: Annotated[
        bool,
        typer.Option(
            "--contextual-headers/--no-contextual-headers",
            help="Prepend section hierarchy breadcrumbs to child chunks.",
        ),
    ] = True,
    collection: Annotated[
        str | None,
        typer.Option(
            "--collection",
            "-c",
            help="Target Qdrant collection name override.",
        ),
    ] = None,
    device: Annotated[
        InferenceDevice | None,
        typer.Option(
            "--device",
            help="ONNX inference device override (auto, cuda, cpu).",
        ),
    ] = None,
) -> None:
    """Ingest, chunk, and index postmortems and RFCs into SQLite and Qdrant."""
    settings = Settings()
    effective_device: InferenceDevice = device or settings.inference_device
    try:
        pipeline = build_ingestion_pipeline(
            settings=settings,
            use_contextual_headers=contextual_headers,
            collection_name=collection,
            device=effective_device,
        )
        typer.secho(
            f"Starting ingestion from manifest: {manifest} (device={effective_device})",
            fg=typer.colors.CYAN,
        )
        stats = pipeline.run(manifest_path=manifest, force_reindex=force)
    except IncidentRAGError as error:
        typer.secho(f"Ingestion failed: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from error

    typer.secho("\n--- Ingestion Complete ---", fg=typer.colors.GREEN, bold=True)
    typer.echo(f"Total documents:         {stats.total_docs}")
    typer.echo(f"Processed documents:     {stats.processed_docs}")
    typer.echo(f"Skipped (unchanged):     {stats.skipped_docs}")
    typer.echo(f"Parent chunks stored:    {stats.parent_chunks_written}")
    typer.echo(f"Child chunks indexed:    {stats.child_chunks_written}")
    typer.echo(f"Elapsed time:            {stats.elapsed_ms:.1f} ms")


@app.command()
def query(
    question: Annotated[
        str,
        typer.Argument(help="Technical question to query against the corpus."),
    ],
    version: Annotated[
        AblationVersion,
        typer.Option(
            "--version",
            "-v",
            help="Ablation ladder version to run.",
        ),
    ] = AblationVersion.V4_FULL,
    stream: Annotated[
        bool,
        typer.Option(
            "--stream",
            "-s",
            help="Stream response tokens in real-time.",
        ),
    ] = False,
    show_trace: Annotated[
        bool,
        typer.Option(
            "--show-trace/--no-show-trace",
            help="Display latency breakdown and citation verification trace.",
        ),
    ] = True,
    threshold: Annotated[
        float | None,
        typer.Option(
            "--threshold",
            "-t",
            help="Confidence gate score threshold override.",
        ),
    ] = None,
    device: Annotated[
        InferenceDevice | None,
        typer.Option(
            "--device",
            help="ONNX inference device override (auto, cuda, cpu).",
        ),
    ] = None,
) -> None:
    """Execute grounded RAG query with citation auditing and latency tracing."""
    settings = Settings()
    effective_device: InferenceDevice = device or settings.inference_device
    config = get_ablation_config(version)
    if threshold is not None:
        config = config.model_copy(update={"confidence_threshold": threshold})

    try:
        pipeline = build_generation_pipeline(settings, device=effective_device)
        if stream:
            response = asyncio.run(_stream_and_echo(pipeline, question, version, config))
        else:
            response = asyncio.run(pipeline.run(question, version=version, config=config))
    except IncidentRAGError as error:
        typer.secho(f"Query execution failed: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from error

    if not stream:
        typer.echo(f"\n{response.answer}")

    _print_response_summary(response, show_trace)


async def _stream_and_echo(
    pipeline,
    question: str,
    version: AblationVersion,
    config: AblationConfig,
) -> RAGResponse:
    """Stream token deltas directly to terminal and return terminal RAGResponse."""
    terminal_res: RAGResponse | None = None
    typer.echo("")
    async for item in pipeline.stream(question, version=version, config=config):
        if isinstance(item, str):
            typer.echo(item, nl=False)
        elif isinstance(item, RAGResponse):
            terminal_res = item

    typer.echo("")
    if terminal_res is None:
        raise IncidentRAGError("Stream ended without yielding terminal RAGResponse")
    return terminal_res


def _print_response_summary(response: RAGResponse, show_trace: bool) -> None:
    """Format answer status, citations, and latency telemetry to stdout."""
    status_color = typer.colors.YELLOW if response.refused else typer.colors.GREEN
    status_label = "REFUSED" if response.refused else "ANSWERED"
    typer.secho(f"\nStatus: {status_label}", fg=status_color, bold=True)

    if response.refusal_reason:
        typer.echo(f"Refusal Reason: {response.refusal_reason}")

    if response.citations:
        typer.echo(f"Valid Citations: {', '.join(response.citations)}")

    if response.trace.invalid_cited_ids:
        typer.secho(
            f"Hallucinated Citations: {', '.join(response.trace.invalid_cited_ids)}",
            fg=typer.colors.RED,
        )

    if show_trace:
        lats = response.trace.latencies
        trace_line = (
            f"Latency: total={lats.total_ms:.1f}ms (search={lats.search_ms:.1f}ms, "
            f"rerank={lats.rerank_ms:.1f}ms, ttft={lats.ttft_ms:.1f}ms, "
            f"gen={lats.generate_ms:.1f}ms)"
        )
        typer.secho(trace_line, fg=typer.colors.MAGENTA)


@app.command()
def eval(
    dataset: Annotated[
        Path,
        typer.Option(
            "--dataset",
            "-d",
            help="Path to stratified golden dataset JSONL file.",
        ),
    ] = Path("evals/golden_set.jsonl"),
    versions: Annotated[
        str,
        typer.Option(
            "--versions",
            "-v",
            help="Comma-separated ladder versions (e.g. V0_NAIVE,V4_FULL) or 'all'.",
        ),
    ] = "all",
    tier2: Annotated[
        bool,
        typer.Option(
            "--tier2/--tier1-only",
            help="Run LLM-as-a-judge Tier 2 faithfulness and correctness evals.",
        ),
    ] = False,
    threshold: Annotated[
        float | None,
        typer.Option(
            "--threshold",
            "-t",
            help="Confidence gate score threshold override for evaluation.",
        ),
    ] = None,
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir",
            "-o",
            help="Directory to save markdown and JSON evaluation reports.",
        ),
    ] = Path("reports"),
    device: Annotated[
        InferenceDevice | None,
        typer.Option(
            "--device",
            help="ONNX inference device override (auto, cuda, cpu).",
        ),
    ] = None,
    rerank_model: Annotated[
        str | None,
        typer.Option(
            "--rerank-model",
            help="Cross-encoder reranker model identifier override.",
        ),
    ] = None,
) -> None:
    """Run V0-V4 ablation ladder benchmark and export comparative diff reports."""
    settings = Settings()
    effective_device: InferenceDevice = device or settings.inference_device
    try:
        queries = load_golden_dataset(dataset)
        target_versions = _parse_eval_versions(versions)
        runner = build_ablation_runner(
            settings=settings,
            run_tier2=tier2,
            confidence_threshold=threshold,
            device=effective_device,
            rerank_model=rerank_model,
        )
        report = asyncio.run(
            _execute_eval_with_warmup(
                runner=runner,
                queries=queries,
                target_versions=target_versions,
                run_tier2=tier2,
                effective_device=effective_device,
            )
        )
    except IncidentRAGError as error:
        typer.secho(f"Evaluation failed: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from error

    diff_table = format_markdown_diff_table(report)
    typer.echo(f"\n{diff_table}\n")

    md_path, json_path = write_report_artifacts(report, output_dir)
    typer.secho(
        f"Evaluation reports written to:\n- {md_path}\n- {json_path}",
        fg=typer.colors.GREEN,
    )


async def _execute_eval_with_warmup(
    runner: object,
    queries: list[GoldenQuery],
    target_versions: list[AblationVersion],
    run_tier2: bool,
    effective_device: InferenceDevice,
) -> AblationSuiteReport:
    """Run one untimed warmup retrieval before timing the ablation ladder."""
    retriever = getattr(runner, "retrieval_pipeline", None)
    if retriever is not None and queries:
        # Warm up ONNX/CUDA sessions once so first-call cuDNN init does not skew P50/P95
        use_reranker = any(
            get_ablation_config(version).enable_reranker for version in target_versions
        )
        warmup_config = get_ablation_config(AblationVersion.V4_FULL).model_copy(
            update={
                "enable_reranker": use_reranker,
                "enable_confidence_gate": False,
            }
        )
        await retriever.retrieve(queries[0].query, warmup_config)

    _echo_execution_device(effective_device, retriever)
    return await runner.run_ladder(  # type: ignore[attr-defined]
        queries=queries,
        versions=target_versions,
        run_tier2=run_tier2,
    )


def _echo_execution_device(
    device: InferenceDevice,
    retriever: object | None = None,
) -> None:
    """Display resolved execution device and active ONNX providers."""
    typer.secho(f"Execution Device: {device}", fg=typer.colors.CYAN, bold=True)
    if retriever is None:
        return

    embedder = getattr(retriever, "embedder", None)
    reranker = getattr(retriever, "reranker", None)
    embed_providers = getattr(embedder, "active_providers", None)
    rerank_model = getattr(reranker, "model_name", None)
    rerank_providers = getattr(reranker, "active_providers", None)

    if embed_providers:
        typer.echo(f"Embedder Providers: {embed_providers}")
    if rerank_model:
        typer.echo(f"Rerank Model: {rerank_model}")
    if rerank_providers:
        typer.echo(f"Reranker Providers: {rerank_providers}")


def _parse_eval_versions(versions_str: str) -> list[AblationVersion]:
    """Parse comma-separated version string into typed AblationVersion list."""
    if versions_str.strip().lower() == "all":
        return list(AblationVersion)

    parsed: list[AblationVersion] = []
    for token in versions_str.split(","):
        stripped = token.strip()
        if stripped:
            parsed.append(AblationVersion(stripped))
    return parsed


@app.command(name="calibrate-gate")
def calibrate_gate(
    dataset: Annotated[
        Path,
        typer.Option(
            "--dataset",
            "-d",
            help="Path to golden benchmark dataset JSONL.",
        ),
    ] = Path("evals/golden_set.jsonl"),
    version: Annotated[
        AblationVersion,
        typer.Option(
            "--version",
            "-v",
            help="Retrieval configuration mode to use for calibration.",
        ),
    ] = AblationVersion.V4_FULL,
    device: Annotated[
        InferenceDevice | None,
        typer.Option(
            "--device",
            help="ONNX inference device override (auto, cuda, cpu).",
        ),
    ] = None,
    rerank_model: Annotated[
        str | None,
        typer.Option(
            "--rerank-model",
            help="Cross-encoder reranker model identifier override.",
        ),
    ] = None,
) -> None:
    """Calibrate reranker confidence gate threshold against answerable vs unanswerable queries."""
    settings = Settings()
    effective_device: InferenceDevice = device or settings.inference_device
    try:
        queries = load_golden_dataset(dataset)
        retriever = build_retrieval_pipeline(
            settings,
            device=effective_device,
            rerank_model=rerank_model,
        )
        scores_task = _collect_calibration_scores(
            retriever, queries, version, effective_device
        )
        ans_scores, unans_scores = asyncio.run(scores_task)
    except IncidentRAGError as error:
        typer.secho(f"Calibration failed: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from error

    _print_calibration_report(ans_scores, unans_scores)


async def _collect_calibration_scores(
    retriever,
    queries: list[GoldenQuery],
    version: AblationVersion,
    effective_device: InferenceDevice = "auto",
) -> tuple[list[float], list[float]]:
    """Retrieve top-1 reranker scores across queries with confidence gate disabled."""
    calib_config = get_ablation_config(version).model_copy(
        update={"enable_reranker": True, "enable_confidence_gate": False}
    )
    ans_scores: list[float] = []
    unans_scores: list[float] = []

    if queries:
        await retriever.retrieve(queries[0].query, calib_config)
    _echo_execution_device(effective_device, retriever)

    for query in queries:
        result = await retriever.retrieve(query.query, calib_config)
        top_score = 0.0
        if result.child_chunks:
            top_chunk = result.child_chunks[0]
            top_score = (
                top_chunk.rerank_score
                if top_chunk.rerank_score is not None
                else top_chunk.score
            )

        if query.must_refuse:
            unans_scores.append(top_score)
        else:
            ans_scores.append(top_score)

    return ans_scores, unans_scores


def _print_calibration_report(ans: list[float], unans: list[float]) -> None:
    """Render calibration score percentiles and suggested threshold to terminal."""
    typer.secho("\n--- Confidence Gate Calibration ---", fg=typer.colors.CYAN, bold=True)
    if ans:
        typer.echo(
            f"Answerable Queries (N={len(ans)}):    "
            f"min={min(ans):.4f}, median={statistics.median(ans):.4f}, max={max(ans):.4f}"
        )
    if unans:
        typer.echo(
            f"Unanswerable Traps (N={len(unans)}):    "
            f"min={min(unans):.4f}, median={statistics.median(unans):.4f}, max={max(unans):.4f}"
        )

    if ans and unans:
        max_unans = max(unans)
        min_ans = min(ans)
        if max_unans < min_ans:
            suggested = round((max_unans + min_ans) / 2.0, 3)
            typer.secho(
                f"\nOptimal Clean Separation! Suggested Threshold: {suggested}",
                fg=typer.colors.GREEN,
                bold=True,
            )
        else:
            p25_ans = sorted(ans)[max(0, len(ans) // 4)]
            suggested = round((max_unans + p25_ans) / 2.0, 3)
            typer.secho(
                f"\nDistributions overlap. Recommended Tuned Threshold: {suggested}",
                fg=typer.colors.YELLOW,
                bold=True,
            )


@app.command(name="audit-judge")
def audit_judge(
    report: Annotated[
        Path,
        typer.Option(
            "--report",
            "-r",
            help="Path to ablation_report.json produced by a --tier2 eval run.",
        ),
    ] = Path("reports/ablation_report.json"),
    version: Annotated[
        AblationVersion,
        typer.Option(
            "--version",
            "-v",
            help="Ablation version traces to audit.",
        ),
    ] = AblationVersion.V4_FULL,
    sample_size: Annotated[
        int,
        typer.Option(
            "--sample-size",
            "-n",
            help="Stratified number of queries to audit.",
        ),
    ] = 20,
    output: Annotated[
        Path,
        typer.Option(
            "--output",
            "-o",
            help="Path to save the human calibration JSON report.",
        ),
    ] = Path("reports/human_audit.json"),
    seed: Annotated[
        int,
        typer.Option(
            "--seed",
            help="Random seed for stratified blind sampling.",
        ),
    ] = 42,
) -> None:
    """Interactively label a blind stratified sample to measure LLM-judge alignment."""
    try:
        traces = _load_traces_for_audit(report, version)
    except IncidentRAGError as error:
        typer.secho(f"Audit setup failed: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from error

    sampled = select_stratified_audit_sample(traces, sample_size=sample_size, seed=seed)
    typer.secho(
        f"\nStarting blind judge audit ({len(sampled)} queries from {version.value})...\n"
        "Judge verdicts and reasons are hidden until labeling completes.",
        fg=typer.colors.CYAN,
        bold=True,
    )

    labels: list[HumanAuditLabel] = []
    for index, trace in enumerate(sampled, start=1):
        labels.append(_collect_single_human_label(index, len(sampled), trace))

    calibration_report = build_judge_calibration_report(
        labels=labels,
        report_source=str(report),
        version=version.value,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(calibration_report.model_dump_json(indent=2), encoding="utf-8")

    _print_calibration_summary(calibration_report, sampled, output)


def _load_traces_for_audit(
    report_path: Path,
    version: AblationVersion,
) -> list[EvaluatedQueryTrace]:
    """Load persisted Tier 2 traces from an ablation report JSON file."""
    if not report_path.is_file():
        raise EvalSchemaError(f"Ablation report file not found at '{report_path}'.")

    try:
        suite = AblationSuiteReport.model_validate_json(
            report_path.read_text(encoding="utf-8")
        )
    except Exception as error:
        raise EvalSchemaError(
            f"Failed to parse ablation report '{report_path}': {error}"
        ) from error

    version_report = suite.version_reports.get(version.value)
    if version_report is None:
        available = list(suite.version_reports.keys())
        raise EvalSchemaError(
            f"Version '{version.value}' not found in '{report_path}' (available: {available})."
        )

    if not version_report.evaluated_traces:
        raise EvalSchemaError(
            f"No persisted evaluated_traces found for '{version.value}'. "
            "Re-run 'incident-rag eval --tier2' to persist per-query traces."
        )
    return version_report.evaluated_traces


def _prompt_binary_verdict(prompt_label: str) -> Literal["PASS", "FAIL"]:
    """Prompt human annotator until a valid PASS/FAIL verdict is entered."""
    while True:
        raw = typer.prompt(f"{prompt_label} (p=PASS / f=FAIL)").strip().lower()
        if raw in ("p", "pass"):
            return "PASS"
        if raw in ("f", "fail"):
            return "FAIL"
        typer.secho("Please enter 'p' (PASS) or 'f' (FAIL).", fg=typer.colors.YELLOW)


def _collect_single_human_label(
    index: int,
    total: int,
    trace: EvaluatedQueryTrace,
) -> HumanAuditLabel:
    """Display blind query context (hiding judge output) and record human labels."""
    typer.secho(f"\n=== [{index}/{total}] {trace.query_id} ({trace.category}) ===", bold=True)
    typer.echo(f"Query:             {trace.query_text}")
    typer.echo(f"Reference Answer:  {trace.reference_answer}")
    typer.echo(f"Generated Answer:  {trace.generated_answer}")
    typer.echo(f"Retrieved Parents: {', '.join(trace.retrieved_parent_ids) or 'none'}")

    human_faithfulness: Literal["PASS", "FAIL"] | None = None
    if trace.refused:
        typer.echo("Answer was refused -> Faithfulness skipped.")
    else:
        human_faithfulness = _prompt_binary_verdict("Faithfulness")

    human_correctness = _prompt_binary_verdict("Correctness")
    notes = typer.prompt("Notes (optional)", default="", show_default=False)

    return HumanAuditLabel(
        query_id=trace.query_id,
        human_faithfulness=human_faithfulness,
        judge_faithfulness=trace.faithfulness_verdict,
        human_correctness=human_correctness,
        judge_correctness=trace.correctness_verdict,
        notes=notes.strip(),
    )


def _fmt_optional_metric(value: float | None) -> str:
    """Format optional alignment metric for terminal output."""
    return f"{value:.4f}" if value is not None else "N/A"


def _print_calibration_summary(
    calibration_report: JudgeCalibrationReport,
    traces: list[EvaluatedQueryTrace],
    output_path: Path,
) -> None:
    """Display alignment table, TPR/TNR/kappa summary, and human-vs-judge disagreements."""
    typer.secho("\n--- Judge Calibration Summary ---", fg=typer.colors.GREEN, bold=True)
    typer.echo(f"\n{format_calibration_markdown(calibration_report)}\n")

    for name, metrics in (
        ("Faithfulness", calibration_report.faithfulness),
        ("Correctness", calibration_report.correctness),
    ):
        typer.echo(
            f"{name}: TPR={_fmt_optional_metric(metrics.tpr)}, "
            f"TNR={_fmt_optional_metric(metrics.tnr)}, "
            f"BalancedAcc={_fmt_optional_metric(metrics.balanced_accuracy)}, "
            f"Kappa={_fmt_optional_metric(metrics.cohens_kappa)}"
        )

    trace_lookup = {trace.query_id: trace for trace in traces}
    disagreements = find_disagreements(calibration_report.labels, trace_lookup)
    if disagreements:
        typer.secho(f"\nDisagreements ({len(disagreements)}):", fg=typer.colors.YELLOW, bold=True)
        for item in disagreements:
            typer.echo(
                f"- {item['query_id']} [{item['dimension']}]: "
                f"human={item['human']} vs judge={item['judge']} "
                f"({item['judge_reason']})"
            )
    else:
        typer.secho("\nZero human-vs-judge disagreements.", fg=typer.colors.GREEN)

    typer.secho(f"\nHuman audit saved to: {output_path}", fg=typer.colors.GREEN)

