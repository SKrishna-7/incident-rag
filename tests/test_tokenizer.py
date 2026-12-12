"""Offline unit tests for FastEmbedSparseEncoder and tiktoken core helpers."""

from types import SimpleNamespace
from typing import Any

import pytest

from incident_rag.core.exceptions import EmbeddingError
from incident_rag.core.protocols import SparseEncoder
from incident_rag.core.tokens import count_tokens, truncate_to_tokens
from incident_rag.ingestion.tokenizer import FastEmbedSparseEncoder


class FakeSparseBackend:
    """Offline double mimicking FastEmbed's SparseTextEmbedding interface."""

    def __init__(self) -> None:
        self.embed_calls: list[list[str]] = []
        self.query_calls: list[list[str]] = []

    def embed(self, documents: list[str]) -> list[Any]:
        self.embed_calls.append(documents)
        # Return unsorted indices to verify _to_sparse_vector sorting & type coercion
        return [SimpleNamespace(indices=[42, 7, 19], values=[0.4, 1.8, 0.9])]

    def query_embed(self, query: list[str]) -> list[Any]:
        self.query_calls.append(query)
        return [SimpleNamespace(indices=[19, 7], values=[1.0, 1.0])]


class BrokenSparseBackend:
    """Offline failing backend verifying loud EmbeddingError propagation."""

    def embed(self, documents: list[str]) -> list[Any]:
        raise RuntimeError("Simulated ONNX/stemmer failure")

    def query_embed(self, query: list[str]) -> list[Any]:
        raise RuntimeError("Simulated query failure")


def test_tiktoken_count_and_exact_truncation() -> None:
    """Verify cl100k_base token counting, special-marker safety, and exact truncation."""
    assert count_tokens("") == 0
    sample = "RFC 9113 HTTP/2 SETTINGS_MAX_CONCURRENT_STREAMS 0x03 <|endoftext|>"
    total = count_tokens(sample)
    assert total > 5

    # No truncation when within budget
    assert truncate_to_tokens(sample, max_tokens=total) == sample
    assert truncate_to_tokens(sample, max_tokens=0) == ""

    # Exact token-bounded truncation appends suffix
    repeated = "Cloudflare BGP route leak outage timeline details. " * 40
    capped = truncate_to_tokens(repeated, max_tokens=30)
    assert "[... truncated to fit context budget]" in capped
    assert count_tokens(capped) <= 30


def test_fastembed_sparse_encoder_document_and_query_offline() -> None:
    """Verify FastEmbedSparseEncoder routes docs to embed(), queries to query_embed(), and sorts."""
    encoder = FastEmbedSparseEncoder(model_name="Qdrant/bm25")
    assert isinstance(encoder, SparseEncoder)
    # Must remain lazy until first encode call
    assert encoder._model is None

    backend = FakeSparseBackend()
    encoder._model = backend

    doc_vec = encoder.encode_document("ERR_CONNECTION_REFUSED on mysql1 master")
    assert backend.embed_calls == [["ERR_CONNECTION_REFUSED on mysql1 master"]]
    assert doc_vec.indices == [7, 19, 42]
    assert doc_vec.values == [1.8, 0.9, 0.4]

    query_vec = encoder.encode_query("ERR_CONNECTION_REFUSED")
    assert backend.query_calls == [["ERR_CONNECTION_REFUSED"]]
    assert query_vec.indices == [7, 19]
    assert query_vec.values == [1.0, 1.0]

    # Empty or whitespace text returns empty SparseVector without invoking backend
    assert encoder.encode_document("   ").indices == []
    assert encoder.encode_query("").values == []
    assert len(backend.embed_calls) == 1
    assert len(backend.query_calls) == 1


def test_fastembed_sparse_encoder_raises_loudly_on_backend_error() -> None:
    """Verify backend failures surface as EmbeddingError instead of returning empty vectors."""
    encoder = FastEmbedSparseEncoder()
    encoder._model = BrokenSparseBackend()

    with pytest.raises(EmbeddingError, match="Failed to encode sparse document"):
        encoder.encode_document("non-empty passage")

    with pytest.raises(EmbeddingError, match="Failed to encode sparse query"):
        encoder.encode_query("non-empty query")
