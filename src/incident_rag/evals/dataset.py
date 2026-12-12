"""Golden evaluation dataset loader, schema validator, and stratification reporter."""

import json
from pathlib import Path

from pydantic import ValidationError

from incident_rag.core.exceptions import EvalSchemaError
from incident_rag.core.schemas import GoldenQuery


def load_golden_dataset(path: Path | str) -> list[GoldenQuery]:
    """Load and validate JSONL evaluation records into strongly-typed GoldenQuery models."""
    dataset_path = Path(path)
    if not dataset_path.is_file():
        raise EvalSchemaError(f"Golden dataset file does not exist at: {dataset_path}")

    queries: list[GoldenQuery] = []
    seen_query_ids: set[str] = set()

    with dataset_path.open("r", encoding="utf-8") as file:
        for line_num, raw_line in enumerate(file, start=1):
            line = raw_line.strip()
            if not line:
                continue

            try:
                data = json.loads(line)
                query = GoldenQuery.model_validate(data)
            except (json.JSONDecodeError, ValidationError) as error:
                raise EvalSchemaError(
                    f"Invalid record at line {line_num} in '{dataset_path}': {error}"
                ) from error

            if query.query_id in seen_query_ids:
                raise EvalSchemaError(
                    f"Duplicate query_id '{query.query_id}' detected at line {line_num}"
                )

            seen_query_ids.add(query.query_id)
            queries.append(query)

    return queries


def validate_golden_dataset(
    queries: list[GoldenQuery],
    valid_doc_ids: set[str] | None = None,
    valid_parent_ids: set[str] | None = None,
) -> None:
    """Validate query invariants and ensure ground-truth IDs exist in the indexed corpus."""
    missing_docs: list[str] = []
    missing_parents: list[str] = []

    for query in queries:
        # Enforce invariant: answerable queries must provide gold references
        if not query.must_refuse and (not query.gold_doc_ids or not query.gold_parent_ids):
            raise EvalSchemaError(
                f"Answerable query '{query.query_id}' must provide non-empty "
                f"gold_doc_ids and gold_parent_ids."
            )

        # Enforce invariant: unanswerable queries must not specify gold references
        if query.must_refuse and (query.gold_doc_ids or query.gold_parent_ids):
            raise EvalSchemaError(
                f"Unanswerable query '{query.query_id}' (must_refuse=True) must have "
                f"empty gold_doc_ids and gold_parent_ids."
            )

        # Verify doc IDs exist in indexed corpus
        if valid_doc_ids is not None:
            for doc_id in query.gold_doc_ids:
                if doc_id not in valid_doc_ids:
                    missing_docs.append(f"{query.query_id}:{doc_id}")

        # Verify parent chunk IDs exist in indexed corpus
        if valid_parent_ids is not None:
            for parent_id in query.gold_parent_ids:
                if parent_id not in valid_parent_ids:
                    missing_parents.append(f"{query.query_id}:{parent_id}")

    if missing_docs:
        raise EvalSchemaError(
            f"Golden dataset references unknown doc_ids: {missing_docs[:5]}"
        )
    if missing_parents:
        raise EvalSchemaError(
            f"Golden dataset references unknown parent_ids: {missing_parents[:5]}"
        )


def summarize_stratification(queries: list[GoldenQuery]) -> dict[str, int]:
    """Compute count of queries belonging to each evaluation category."""
    counts: dict[str, int] = {}
    for query in queries:
        category_name = str(query.category)
        counts[category_name] = counts.get(category_name, 0) + 1
    return counts
