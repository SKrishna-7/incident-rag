"""Offline unit and integration tests for storage, chunking, and ingestion pipeline."""

import json
from pathlib import Path
from unittest.mock import MagicMock

from qdrant_client import models

from incident_rag.core.protocols import Embedder, SparseEncoder, VectorStore
from incident_rag.core.schemas import (
    ChildChunk,
    CorpusDocument,
    MetadataFilter,
    ParentChunk,
    RetrievedChunk,
    SparseVector,
)
from incident_rag.ingestion.chunker import ParentChildChunker, extract_technical_identifiers
from incident_rag.ingestion.parsers import ParsedSection
from incident_rag.ingestion.pipeline import IngestionPipeline
from incident_rag.ingestion.tokenizer import FastEmbedSparseEncoder
from incident_rag.storage.qdrant_store import QdrantVectorStore
from incident_rag.storage.sqlite_store import SQLiteParentStore


class FakeSparseEncoder:
    """In-memory mock SparseEncoder for 100% offline ingestion testing."""

    def encode_document(self, text: str) -> SparseVector:
        return SparseVector(indices=[1, 3], values=[0.8, 0.4])

    def encode_query(self, text: str) -> SparseVector:
        return SparseVector(indices=[1, 3], values=[1.0, 1.0])


class FakeVectorStore:
    """In-memory mock VectorStore for deterministic offline testing."""

    def __init__(self) -> None:
        self.ensured_dim: int | None = None
        self.deleted_doc_ids: list[str] = []
        self.stored_chunks: list[ChildChunk] = []

    def ensure_collection(self, dense_dim: int) -> None:
        self.ensured_dim = dense_dim

    def delete_by_doc_id(self, doc_id: str) -> None:
        self.deleted_doc_ids.append(doc_id)
        self.stored_chunks = [c for c in self.stored_chunks if c.doc_id != doc_id]

    def upsert_chunks(
        self,
        chunks: list[ChildChunk],
        dense_vectors: list[list[float]],
        sparse_vectors: list[SparseVector],
    ) -> None:
        self.stored_chunks.extend(chunks)

    def search_dense(
        self,
        query_vector: list[float],
        top_k: int,
        filter_criteria: MetadataFilter | None = None,
    ) -> list[RetrievedChunk]:
        return []

    def search_hybrid(
        self,
        dense_vector: list[float],
        sparse_vector: SparseVector,
        dense_top_k: int,
        sparse_top_k: int,
        rrf_k: int,
        filter_criteria: MetadataFilter | None = None,
    ) -> list[RetrievedChunk]:
        return []


class FakeEmbedder:
    """In-memory mock Embedder returning fixed dimension float vectors."""

    @property
    def dimension(self) -> int:
        return 4

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]


def test_sqlite_parent_store_crud_and_order_preservation(tmp_path: Path) -> None:
    """Verify SQLiteParentStore schema init, atomic upsert, ordered fetch, and cascade delete."""
    db_file = tmp_path / "test_store.db"
    store = SQLiteParentStore(db_file)
    store.init_schema()

    doc = CorpusDocument(
        doc_id="pm_test_001",
        doc_type="postmortem",
        entity="cloudflare",
        title="Sample Outage",
        incident_date="2023-01-01",
        incident_year=2023,
        rfc_number=None,
        categories=["networking"],
        source_url="https://example.com",
        fetched_from="origin",
        word_count=500,
        content_hash="sha256:hash_v1",
        filepath="data/dummy.md",
    )

    parents = [
        ParentChunk(
            parent_id="pm_test_001_p000",
            doc_id="pm_test_001",
            doc_type="postmortem",
            entity="cloudflare",
            incident_year=2023,
            rfc_number=None,
            section_path="Section A",
            text="Text for parent 0",
            token_count=100,
            has_ascii_diagram=False,
            content_hash="sha256:p0",
        ),
        ParentChunk(
            parent_id="pm_test_001_p001",
            doc_id="pm_test_001",
            doc_type="postmortem",
            entity="cloudflare",
            incident_year=2023,
            rfc_number=None,
            section_path="Section B",
            text="Text for parent 1",
            token_count=120,
            has_ascii_diagram=True,
            content_hash="sha256:p1",
        ),
    ]

    # Test upsert
    store.upsert_document_and_parents(doc, parents)
    assert store.get_doc_hash("pm_test_001") == "sha256:hash_v1"

    # Test ordered retrieval
    retrieved_reverse = store.get_parents(["pm_test_001_p001", "pm_test_001_p000"])
    assert len(retrieved_reverse) == 2
    assert retrieved_reverse[0].parent_id == "pm_test_001_p001"
    assert retrieved_reverse[1].parent_id == "pm_test_001_p000"

    # Test missing IDs are skipped without crashing
    retrieved_with_missing = store.get_parents(["pm_test_001_p000", "nonexistent"])
    assert len(retrieved_with_missing) == 1
    assert retrieved_with_missing[0].parent_id == "pm_test_001_p000"

    # Test cascade delete
    store.delete_document("pm_test_001")
    assert store.get_doc_hash("pm_test_001") is None
    assert store.get_parents(["pm_test_001_p000"]) == []


def test_chunker_parent_child_linkage_and_contextual_headers() -> None:
    """Verify ParentChildChunker builds valid parent/child hierarchies and headers."""
    chunker = ParentChildChunker(parent_token_target=500, child_token_target=100)
    doc = CorpusDocument(
        doc_id="pm_chunk_001",
        doc_type="postmortem",
        entity="meta",
        title="Meta BGP Outage",
        incident_date="2021-10-04",
        incident_year=2021,
        rfc_number=None,
        categories=["bgp", "dns"],
        source_url="https://engineering.fb.com",
        fetched_from="origin",
        word_count=400,
        content_hash="sha256:hash_meta",
        filepath="data/dummy.md",
    )

    sections = [
        ParsedSection(
            section_path="Impact",
            text="BGP withdrawal caused global DNS unreachability.",
            has_ascii_diagram=False,
        ),
        ParsedSection(
            section_path="BGP Diagram",
            text="+-+\n| BGP Router |\n+-+",
            has_ascii_diagram=True,
        ),
    ]

    parents, children = chunker.chunk_document(doc, sections)
    assert len(parents) == 2
    assert len(children) >= 2

    # Check child chunk linkage to parent
    first_child = children[0]
    assert first_child.parent_id == parents[0].parent_id
    assert first_child.doc_id == doc.doc_id
    assert "[Postmortem | meta | 2021-10-04 | Section: Impact]" == first_child.contextual_header
    assert first_child.indexed_text.startswith(first_child.contextual_header)

    # Check identifier extraction
    sample_text = "Encountered RST_STREAM on AS32934 following RFC 9113"
    ids = extract_technical_identifiers(sample_text)
    assert "RST_STREAM" in ids
    assert "AS32934" in ids
    assert "RFC 9113" in ids


def test_ingestion_pipeline_end_to_end_and_idempotency(tmp_path: Path) -> None:
    """Verify stateless IngestionPipeline execution, SHA-256 skipping, and reindexing."""
    db_file = tmp_path / "pipeline.db"
    manifest_file = tmp_path / "manifest.jsonl"

    # Create dummy postmortem file
    postmortem_file = tmp_path / "sample_pm.md"
    postmortem_file.write_text(
        "# Outage Report\n\n## Overview\n\nFatal ERR_CONNECTION_REFUSED in production.\n",
        encoding="utf-8",
    )

    doc_entry = {
        "doc_id": "pm_pipeline_01",
        "doc_type": "postmortem",
        "entity": "github",
        "title": "MySQL Failover Incident",
        "incident_date": "2018-10-21",
        "incident_year": 2018,
        "rfc_number": None,
        "categories": ["database"],
        "source_url": "https://github.blog",
        "fetched_from": "origin",
        "word_count": 200,
        "content_hash": "sha256:v1_hash",
        "filepath": str(postmortem_file),
    }
    manifest_file.write_text(json.dumps(doc_entry) + "\n", encoding="utf-8")

    parent_store = SQLiteParentStore(db_file)
    vector_store = FakeVectorStore()
    embedder = FakeEmbedder()
    sparse_encoder = FakeSparseEncoder()
    chunker = ParentChildChunker()

    pipeline = IngestionPipeline(
        parent_store=parent_store,
        vector_store=vector_store,
        embedder=embedder,
        sparse_encoder=sparse_encoder,
        chunker=chunker,
        use_contextual_headers=True,
    )

    # 1. First run: processes document cleanly without creating local BM25 state files
    stats1 = pipeline.run(manifest_file)
    assert stats1.total_docs == 1
    assert stats1.processed_docs == 1
    assert stats1.skipped_docs == 0
    assert len(vector_store.stored_chunks) > 0

    # 2. Second run: idempotency skips document
    stats2 = pipeline.run(manifest_file)
    assert stats2.total_docs == 1
    assert stats2.processed_docs == 0
    assert stats2.skipped_docs == 1

    # 3. Third run with updated content hash: triggers re-indexing
    doc_entry["content_hash"] = "sha256:v2_hash_updated"
    manifest_file.write_text(json.dumps(doc_entry) + "\n", encoding="utf-8")

    stats3 = pipeline.run(manifest_file)
    assert stats3.total_docs == 1
    assert stats3.processed_docs == 1
    assert stats3.skipped_docs == 0
    assert "pm_pipeline_01" in vector_store.deleted_doc_ids


def test_qdrant_store_configures_idf_modifier_for_sparse_vectors() -> None:
    """Verify QdrantVectorStore creates sparse collection config with Modifier.IDF."""
    mock_client = MagicMock()
    mock_client.collection_exists.return_value = False
    store = QdrantVectorStore(collection_name="test_collection", client=mock_client)

    store.ensure_collection(dense_dim=384)

    mock_client.create_collection.assert_called_once()
    kwargs = mock_client.create_collection.call_args.kwargs
    sparse_cfg = kwargs["sparse_vectors_config"]["sparse"]
    assert sparse_cfg.modifier == models.Modifier.IDF


def test_concrete_classes_satisfy_protocols() -> None:
    """Verify that all concrete implementations satisfy their respective Protocol interfaces."""
    from incident_rag.core.protocols import ParentStore
    from incident_rag.storage.embedder import FastEmbedEmbedder

    assert isinstance(SQLiteParentStore(":memory:"), ParentStore)
    assert isinstance(QdrantVectorStore(), VectorStore)
    assert isinstance(FastEmbedEmbedder(), Embedder)
    assert isinstance(FastEmbedSparseEncoder(), SparseEncoder)
    assert isinstance(FakeVectorStore(), VectorStore)
    assert isinstance(FakeEmbedder(), Embedder)
    assert isinstance(FakeSparseEncoder(), SparseEncoder)
