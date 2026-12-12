"""Blind human-vs-judge alignment calibration (TPR, TNR, Balanced Accuracy, Cohen's kappa)."""

import random
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from incident_rag.core.exceptions import EvalSchemaError
from incident_rag.evals.runner import EvaluatedQueryTrace

BinaryVerdict = Literal["PASS", "FAIL"]


class HumanAuditLabel(BaseModel):
    """Paired human and LLM judge binary verdicts for one audited query."""

    model_config = ConfigDict(extra="forbid")

    query_id: str
    human_faithfulness: BinaryVerdict | None = None
    judge_faithfulness: BinaryVerdict | None = None
    human_correctness: BinaryVerdict
    judge_correctness: BinaryVerdict
    notes: str = ""


class BinaryAlignmentMetrics(BaseModel):
    """Confusion matrix and chance-adjusted agreement between human and LLM judge."""

    model_config = ConfigDict(extra="forbid")

    n_samples: int = 0
    tp: int = 0
    tn: int = 0
    fp: int = 0
    fn: int = 0
    agreement_rate: float = 0.0
    # TPR and TNR measure human-PASS vs human-FAIL alignment separately so agreeableness
    # bias (a judge predicting PASS on everything) is caught even under class imbalance.
    tpr: float | None = None
    tnr: float | None = None
    balanced_accuracy: float | None = None
    cohens_kappa: float | None = None


class JudgeCalibrationReport(BaseModel):
    """Complete blind audit artifact pairing alignment metrics with per-query labels."""

    model_config = ConfigDict(extra="forbid")

    report_source: str
    version: str
    sample_size: int
    faithfulness: BinaryAlignmentMetrics
    correctness: BinaryAlignmentMetrics
    labels: list[HumanAuditLabel] = Field(default_factory=list)


def _validate_binary_pair_lists(
    human_labels: list[str],
    judge_labels: list[str],
) -> None:
    """Validate paired binary label lists contain only 'PASS' or 'FAIL'."""
    if len(human_labels) != len(judge_labels):
        raise EvalSchemaError(
            f"Label length mismatch: human={len(human_labels)} vs judge={len(judge_labels)}"
        )

    valid_values = {"PASS", "FAIL"}
    for idx, (human, judge) in enumerate(zip(human_labels, judge_labels, strict=True)):
        if human not in valid_values or judge not in valid_values:
            raise EvalSchemaError(
                f"Invalid verdict at index {idx}: human='{human}', judge='{judge}'. "
                "Expected 'PASS' or 'FAIL'."
            )


def _compute_cohens_kappa(
    n_samples: int,
    tp: int,
    tn: int,
    fp: int,
    fn: int,
) -> float | None:
    """Compute Cohen's kappa, returning None when chance agreement denominator is zero."""
    if n_samples == 0:
        return None

    observed_agreement = (tp + tn) / n_samples
    p_human_pass = (tp + fn) / n_samples
    p_judge_pass = (tp + fp) / n_samples
    p_human_fail = (tn + fp) / n_samples
    p_judge_fail = (tn + fn) / n_samples

    expected_agreement = (p_human_pass * p_judge_pass) + (p_human_fail * p_judge_fail)
    denominator = 1.0 - expected_agreement
    if abs(denominator) < 1e-12:
        return None

    return round((observed_agreement - expected_agreement) / denominator, 4)


def compute_binary_alignment(
    human_labels: list[str],
    judge_labels: list[str],
) -> BinaryAlignmentMetrics:
    """Compute TPR, TNR, Balanced Accuracy, and Cohen's kappa from paired PASS/FAIL labels."""
    _validate_binary_pair_lists(human_labels, judge_labels)
    n_samples = len(human_labels)
    if n_samples == 0:
        return BinaryAlignmentMetrics()

    tp = 0
    tn = 0
    fp = 0
    fn = 0

    for human, judge in zip(human_labels, judge_labels, strict=True):
        if human == "PASS" and judge == "PASS":
            tp += 1
        elif human == "FAIL" and judge == "FAIL":
            tn += 1
        elif human == "FAIL" and judge == "PASS":
            fp += 1
        else:
            fn += 1

    agreement_rate = round((tp + tn) / n_samples, 4)
    total_positives = tp + fn
    total_negatives = tn + fp

    tpr = round(tp / total_positives, 4) if total_positives > 0 else None
    tnr = round(tn / total_negatives, 4) if total_negatives > 0 else None
    balanced_accuracy = (
        round((tpr + tnr) / 2.0, 4) if tpr is not None and tnr is not None else None
    )
    cohens_kappa = _compute_cohens_kappa(n_samples, tp, tn, fp, fn)

    return BinaryAlignmentMetrics(
        n_samples=n_samples,
        tp=tp,
        tn=tn,
        fp=fp,
        fn=fn,
        agreement_rate=agreement_rate,
        tpr=tpr,
        tnr=tnr,
        balanced_accuracy=balanced_accuracy,
        cohens_kappa=cohens_kappa,
    )


def select_stratified_audit_sample(
    traces: list[EvaluatedQueryTrace],
    sample_size: int = 20,
    seed: int = 42,
) -> list[EvaluatedQueryTrace]:
    """Select a shuffled audit sample balanced across judge PASS and judge FAIL outcomes.

    Shuffles final output order so the human auditor stays blind to judge predictions.
    """
    if sample_size <= 0 or not traces:
        return []

    rng = random.Random(seed)
    if len(traces) <= sample_size:
        all_items = list(traces)
        rng.shuffle(all_items)
        return all_items

    pass_pool: list[EvaluatedQueryTrace] = []
    fail_pool: list[EvaluatedQueryTrace] = []

    for trace in traces:
        judge_failed = (
            trace.correctness_verdict == "FAIL" or trace.faithfulness_verdict == "FAIL"
        )
        if judge_failed:
            fail_pool.append(trace)
        else:
            pass_pool.append(trace)

    rng.shuffle(pass_pool)
    rng.shuffle(fail_pool)

    # Target equal representation so both TPR and TNR have statistical support
    target_fail_count = sample_size // 2
    selected_fail = fail_pool[:target_fail_count]
    remaining_slots = sample_size - len(selected_fail)
    selected_pass = pass_pool[:remaining_slots]

    selected = selected_fail + selected_pass
    if len(selected) < sample_size:
        leftover_fail = fail_pool[len(selected_fail) :]
        needed = sample_size - len(selected)
        selected.extend(leftover_fail[:needed])

    rng.shuffle(selected)
    return selected


def build_judge_calibration_report(
    labels: list[HumanAuditLabel],
    report_source: str,
    version: str,
) -> JudgeCalibrationReport:
    """Aggregate HumanAuditLabels into faithfulness and correctness alignment metrics."""
    faith_human: list[str] = []
    faith_judge: list[str] = []
    corr_human: list[str] = []
    corr_judge: list[str] = []

    for label in labels:
        corr_human.append(label.human_correctness)
        corr_judge.append(label.judge_correctness)

        if label.human_faithfulness is not None and label.judge_faithfulness is not None:
            faith_human.append(label.human_faithfulness)
            faith_judge.append(label.judge_faithfulness)

    faithfulness_metrics = compute_binary_alignment(faith_human, faith_judge)
    correctness_metrics = compute_binary_alignment(corr_human, corr_judge)

    return JudgeCalibrationReport(
        report_source=report_source,
        version=version,
        sample_size=len(labels),
        faithfulness=faithfulness_metrics,
        correctness=correctness_metrics,
        labels=labels,
    )


def _fmt_metric(value: float | None) -> str:
    """Format optional metric float to 2 decimals or 'N/A'."""
    if value is None:
        return "N/A"
    return f"{value:.2f}"


def format_calibration_markdown(report: JudgeCalibrationReport) -> str:
    """Render a concise Markdown alignment table for human-vs-judge calibration."""
    headers = [
        "Dimension",
        "N",
        "TP / TN / FP / FN",
        "Agreement",
        "TPR",
        "TNR",
        "Balanced Acc",
        "Cohen's kappa",
    ]
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]

    for name, metrics in (
        ("Faithfulness", report.faithfulness),
        ("Correctness", report.correctness),
    ):
        counts = f"{metrics.tp} / {metrics.tn} / {metrics.fp} / {metrics.fn}"
        row = [
            f"**{name}**",
            str(metrics.n_samples),
            counts,
            f"{metrics.agreement_rate:.2f}",
            _fmt_metric(metrics.tpr),
            _fmt_metric(metrics.tnr),
            _fmt_metric(metrics.balanced_accuracy),
            _fmt_metric(metrics.cohens_kappa),
        ]
        lines.append("| " + " | ".join(row) + " |")

    return "\n".join(lines)


def find_disagreements(
    labels: list[HumanAuditLabel],
    trace_lookup: dict[str, EvaluatedQueryTrace] | None = None,
) -> list[dict[str, str]]:
    """Return structured mismatch summaries where human and judge verdicts disagreed."""
    mismatches: list[dict[str, str]] = []
    lookup = trace_lookup or {}

    for label in labels:
        trace = lookup.get(label.query_id)
        if (
            label.human_faithfulness is not None
            and label.judge_faithfulness is not None
            and label.human_faithfulness != label.judge_faithfulness
        ):
            mismatches.append(
                {
                    "query_id": label.query_id,
                    "dimension": "faithfulness",
                    "human": label.human_faithfulness,
                    "judge": label.judge_faithfulness,
                    "judge_reason": trace.faithfulness_reason or "" if trace else "",
                }
            )
        if label.human_correctness != label.judge_correctness:
            mismatches.append(
                {
                    "query_id": label.query_id,
                    "dimension": "correctness",
                    "human": label.human_correctness,
                    "judge": label.judge_correctness,
                    "judge_reason": trace.correctness_reason if trace else "",
                }
            )
    return mismatches
