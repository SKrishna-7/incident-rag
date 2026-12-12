"""Contract tests verifying data schemas, ablation configurations, and settings."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from incident_rag.config import AblationVersion, Settings, get_ablation_config
from incident_rag.core.exceptions import EmbeddingError
from incident_rag.core.schemas import CorpusDocument, SparseVector
from incident_rag.storage.providers import resolve_onnx_providers


def test_manifest_records_validate_against_corpus_document_schema() -> None:
    """Verify that every record in data/corpus/manifest.jsonl conforms to CorpusDocument."""
    manifest_path = Path("data/corpus/manifest.jsonl")
    assert manifest_path.exists(), f"Corpus manifest missing at {manifest_path}"

    postmortem_count = 0
    rfc_count = 0

    with manifest_path.open("r", encoding="utf-8") as file:
        for raw_line in file:
            stripped_line = raw_line.strip()
            if not stripped_line:
                continue

            record_data = json.loads(stripped_line)
            document = CorpusDocument.model_validate(record_data)

            if document.doc_type == "postmortem":
                postmortem_count += 1
            elif document.doc_type == "rfc":
                rfc_count += 1

    assert postmortem_count > 0, "Expected at least one valid postmortem in manifest"
    assert rfc_count > 0, "Expected at least one valid RFC in manifest"
    assert postmortem_count + rfc_count == 102, "Expected exactly 102 validated documents"


def test_ablation_ladder_presets_produce_exact_expected_flags() -> None:
    """Verify that get_ablation_config correctly configures flags for V0 through V4."""
    # V0: Naive dense-only baseline (all advanced toggles False)
    v0_config = get_ablation_config(AblationVersion.V0_NAIVE)
    assert not v0_config.enable_hybrid
    assert not v0_config.enable_contextual_headers
    assert not v0_config.enable_parent_hydration
    assert not v0_config.enable_reranker
    assert not v0_config.enable_confidence_gate
    assert not v0_config.enable_metadata_filter
    assert not v0_config.enable_query_decomposition

    # V1: Adds hybrid BM25 + dense search
    v1_config = get_ablation_config(AblationVersion.V1_HYBRID)
    assert v1_config.enable_hybrid
    assert not v1_config.enable_contextual_headers
    assert not v1_config.enable_parent_hydration
    assert not v1_config.enable_reranker
    assert not v1_config.enable_confidence_gate
    assert not v1_config.enable_metadata_filter
    assert not v1_config.enable_query_decomposition

    # V2: Adds contextual headers and parent-child hydration
    v2_config = get_ablation_config(AblationVersion.V2_CONTEXTUAL_PARENT)
    assert v2_config.enable_hybrid
    assert v2_config.enable_contextual_headers
    assert v2_config.enable_parent_hydration
    assert not v2_config.enable_reranker
    assert not v2_config.enable_confidence_gate
    assert not v2_config.enable_metadata_filter
    assert not v2_config.enable_query_decomposition

    # V3: Adds cross-encoder reranker and confidence gate
    v3_config = get_ablation_config(AblationVersion.V3_RERANK_GATE)
    assert v3_config.enable_hybrid
    assert v3_config.enable_contextual_headers
    assert v3_config.enable_parent_hydration
    assert v3_config.enable_reranker
    assert v3_config.enable_confidence_gate
    assert not v3_config.enable_metadata_filter
    assert not v3_config.enable_query_decomposition

    # V4: Full advanced RAG with metadata filter and query decomposition
    v4_config = get_ablation_config(AblationVersion.V4_FULL)
    assert v4_config.enable_hybrid
    assert v4_config.enable_contextual_headers
    assert v4_config.enable_parent_hydration
    assert v4_config.enable_reranker
    assert v4_config.enable_confidence_gate
    assert v4_config.enable_metadata_filter
    assert v4_config.enable_query_decomposition


def test_sparse_vector_dimension_mismatch_raises_validation_error() -> None:
    """Verify that SparseVector rejects mismatched lengths for indices and values."""
    # Valid matching lengths should succeed
    valid_vector = SparseVector(indices=[1, 5, 12], values=[0.5, 1.2, 0.8])
    assert len(valid_vector.indices) == 3
    assert len(valid_vector.values) == 3

    # Mismatched lengths must raise ValidationError
    with pytest.raises(ValidationError):
        SparseVector(indices=[1, 5], values=[0.5])


def test_settings_loads_cleanly_without_env_file() -> None:
    """Verify that Settings can instantiate default values without requiring a .env file."""
    # Instantiating Settings directly with no env file must not raise
    settings = Settings(_env_file=None)
    assert settings.qdrant_url == "http://localhost:6333"
    assert settings.qdrant_collection == "incident_rag"
    assert settings.confidence_gate_threshold >= 0.0
    assert settings.corpus_manifest_path == Path("./data/corpus/manifest.jsonl")
    assert settings.max_context_tokens == 4200
    assert settings.inference_device == "auto"


def test_resolve_onnx_providers_cpu_auto_and_cuda_behavior() -> None:
    """Verify resolve_onnx_providers handles cpu, auto, and fail-loud cuda checks offline."""
    cpu_only = ["CPUExecutionProvider"]
    gpu_and_cpu = ["CUDAExecutionProvider", "CPUExecutionProvider"]

    # Explicit CPU always returns CPU even when CUDA is available
    assert resolve_onnx_providers("cpu", available_providers=gpu_and_cpu) == [
        "CPUExecutionProvider"
    ]

    # Auto selects CUDA when available, and falls back to CPU when absent
    assert resolve_onnx_providers("auto", available_providers=gpu_and_cpu) == [
        "CUDAExecutionProvider",
        "CPUExecutionProvider",
    ]
    assert resolve_onnx_providers("auto", available_providers=cpu_only) == [
        "CPUExecutionProvider"
    ]

    # Explicit CUDA succeeds when available and fails loudly when absent
    assert resolve_onnx_providers("cuda", available_providers=gpu_and_cpu) == [
        "CUDAExecutionProvider",
        "CPUExecutionProvider",
    ]
    with pytest.raises(EmbeddingError, match="CUDAExecutionProvider"):
        resolve_onnx_providers("cuda", available_providers=cpu_only)


def test_settings_llm_api_keys_parsing_and_fallback() -> None:
    """Verify parsing comma-separated LLM_API_KEYS, deduplication, and fallback."""
    # 1. Comma-separated string with whitespace and duplicates
    settings_multi = Settings(_env_file=None, llm_api_keys="  key1 , key2, key1 , key3 ,  ")
    assert settings_multi.get_llm_api_keys() == ["key1", "key2", "key3"]

    # 2. Empty llm_api_keys falls back to llm_api_key
    settings_single = Settings(_env_file=None, llm_api_keys="", llm_api_key="  single_key  ")
    assert settings_single.get_llm_api_keys() == ["single_key"]

    # 3. Both empty returns empty list
    settings_empty = Settings(_env_file=None, llm_api_keys="", llm_api_key="")
    assert settings_empty.get_llm_api_keys() == []

    # 4. Whitespace-only keys are dropped, falling back to llm_api_key
    settings_whitespace = Settings(
        _env_file=None,
        llm_api_keys=" ,  , ",
        llm_api_key="fallback_key",
    )
    assert settings_whitespace.get_llm_api_keys() == ["fallback_key"]
