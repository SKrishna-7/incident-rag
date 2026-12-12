"""Idempotent ingestion orchestrator coordinating parsing, chunking, and dual-store indexing."""

import json
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from incident_rag.core.exceptions import CorpusParseError
from incident_rag.core.protocols import Embedder, ParentStore, SparseEncoder, VectorStore
from incident_rag.core.schemas import ChildChunk, CorpusDocument, ParentChunk, SparseVector
from incident_rag.ingestion.chunker import ParentChildChunker
from incident_rag.ingestion.parsers import parse_document


class IngestionStats(BaseModel):
    """Execution statistics produced by an ingestion run."""

    model_config = ConfigDict(extra="forbid")

    total_docs: int = 0
    processed_docs: int = 0
    skipped_docs: int = 0
    parent_chunks_written: int = 0
    child_chunks_written: int = 0
    elapsed_ms: float = 0.0


class IngestionPipeline:
    """Orchestrates document parsing, parent-child chunking, and dual-store indexing."""

    def __init__(
        self,
        parent_store: ParentStore,
        vector_store: VectorStore,
        embedder: Embedder,
        sparse_encoder: SparseEncoder,
        chunker: ParentChildChunker,
        use_contextual_headers: bool = True,
    ) -> None:
        """Inject all pipeline dependencies."""
        self.parent_store = parent_store
        self.vector_store = vector_store
        self.embedder = embedder
        self.sparse_encoder = sparse_encoder
        self.chunker = chunker
        self.use_contextual_headers = use_contextual_headers

    def load_manifest(self, manifest_path: Path) -> list[CorpusDocument]:
        """Read and validate all JSON lines from the corpus manifest file."""
        if not manifest_path.exists():
            raise CorpusParseError(f"Corpus manifest not found: {manifest_path}")

        documents: list[CorpusDocument] = []
        with manifest_path.open("r", encoding="utf-8") as file:
            for line_idx, line in enumerate(file, start=1):
                raw_line = line.strip()
                if not raw_line:
                    continue
                try:
                    record_dict = json.loads(raw_line)
                    doc = CorpusDocument.model_validate(record_dict)
                    documents.append(doc)
                except Exception as error:
                    raise CorpusParseError(
                        f"Malformed manifest record at line {line_idx}: {error}"
                    ) from error

        if not documents:
            raise CorpusParseError(f"Corpus manifest is empty: {manifest_path}")

        return documents

    def run(
        self,
        manifest_path: Path,
        force_reindex: bool = False,
    ) -> IngestionStats:
        """Execute idempotent ingestion across all manifest documents."""
        start_time = time.perf_counter()
        documents = self.load_manifest(manifest_path)

        # Initialize storage layers before checking documents
        self.parent_store.init_schema()
        self.vector_store.ensure_collection(self.embedder.dimension)

        # Identify documents needing update via SHA-256 content hashes
        changed_docs = self._filter_changed_docs(documents, force_reindex)
        skipped_count = len(documents) - len(changed_docs)

        # Short-circuit when every document's SHA-256 hash matches SQLite
        if not changed_docs:
            elapsed = (time.perf_counter() - start_time) * 1000.0
            return IngestionStats(
                total_docs=len(documents),
                processed_docs=0,
                skipped_docs=skipped_count,
                parent_chunks_written=0,
                child_chunks_written=0,
                elapsed_ms=round(elapsed, 2),
            )

        # Parse and chunk all changed documents
        prepared_docs = self._parse_and_chunk_docs(changed_docs)

        # Index dense and sparse vectors and persist parent chunks
        parent_count = 0
        child_count = 0
        for doc, parents, children in prepared_docs:
            self._index_document(doc, parents, children)
            parent_count += len(parents)
            child_count += len(children)

        elapsed = (time.perf_counter() - start_time) * 1000.0
        return IngestionStats(
            total_docs=len(documents),
            processed_docs=len(changed_docs),
            skipped_docs=skipped_count,
            parent_chunks_written=parent_count,
            child_chunks_written=child_count,
            elapsed_ms=round(elapsed, 2),
        )

    def _filter_changed_docs(
        self,
        documents: list[CorpusDocument],
        force_reindex: bool,
    ) -> list[CorpusDocument]:
        """Compare SHA-256 hashes against SQLite to filter documents needing indexing."""
        if force_reindex:
            return documents

        changed: list[CorpusDocument] = []
        for doc in documents:
            stored_hash = self.parent_store.get_doc_hash(doc.doc_id)
            if stored_hash != doc.content_hash:
                changed.append(doc)

        return changed

    def _parse_and_chunk_docs(
        self,
        documents: list[CorpusDocument],
    ) -> list[tuple[CorpusDocument, list[ParentChunk], list[ChildChunk]]]:
        """Parse documents into semantic sections and split into parent/child chunks."""
        prepared: list[tuple[CorpusDocument, list[ParentChunk], list[ChildChunk]]] = []
        for doc in documents:
            sections = parse_document(doc)
            parents, children = self.chunker.chunk_document(doc, sections)
            prepared.append((doc, parents, children))
        return prepared

    def _index_document(
        self,
        doc: CorpusDocument,
        parents: list[ParentChunk],
        children: list[ChildChunk],
    ) -> None:
        """Compute vectors and persist chunks to Qdrant and SQLite stores."""
        if not children:
            return

        # Select text body based on ablation contextual header toggle
        child_texts = [
            c.indexed_text if self.use_contextual_headers else c.raw_text
            for c in children
        ]

        dense_vectors = self.embedder.embed_documents(child_texts)
        sparse_vectors: list[SparseVector] = [
            self.sparse_encoder.encode_document(text) for text in child_texts
        ]

        # Purge existing Qdrant points first to prevent stale vector drift
        self.vector_store.delete_by_doc_id(doc.doc_id)
        self.vector_store.upsert_chunks(children, dense_vectors, sparse_vectors)

        # Atomically replace parent chunks in SQLite
        self.parent_store.upsert_document_and_parents(doc, parents)
