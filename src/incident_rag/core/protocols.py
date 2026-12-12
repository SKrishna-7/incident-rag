"""Protocol interfaces for dependency injection across Incident RAG."""

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from incident_rag.core.schemas import (
    ChildChunk,
    CorpusDocument,
    MetadataFilter,
    ParentChunk,
    RetrievedChunk,
    SparseVector,
)


@runtime_checkable
class Embedder(Protocol):
    """Protocol for local dense embedding models."""

    @property
    def dimension(self) -> int:
        """Return the dense embedding vector dimension."""
        ...

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Generate dense embedding vectors for a batch of text passages."""
        ...

    def embed_query(self, text: str) -> list[float]:
        """Generate a dense embedding vector for a single query."""
        ...


@runtime_checkable
class SparseEncoder(Protocol):
    """Protocol for stateless BM25 sparse vectorization."""

    def encode_document(self, text: str) -> SparseVector:
        """Encode a document passage into non-zero sparse BM25 weights."""
        ...

    def encode_query(self, text: str) -> SparseVector:
        """Encode a search query into non-zero sparse term weights."""
        ...


@runtime_checkable
class Reranker(Protocol):
    """Protocol for local cross-encoder reranking models."""

    def score(self, query: str, passages: list[str]) -> list[float]:
        """Compute cross-encoder relevance scores for query-passage pairs."""
        ...


@runtime_checkable
class VectorStore(Protocol):
    """Protocol for dense, sparse, and hybrid vector storage operations."""

    def ensure_collection(self, dense_dim: int) -> None:
        """Create or configure the Qdrant collection with named vector spaces."""
        ...

    def delete_by_doc_id(self, doc_id: str) -> None:
        """Delete all indexed chunks belonging to a document identifier."""
        ...

    def upsert_chunks(
        self,
        chunks: list[ChildChunk],
        dense_vectors: list[list[float]],
        sparse_vectors: list[SparseVector],
    ) -> None:
        """Insert or update child chunks with named dense and sparse vectors."""
        ...

    def search_dense(
        self,
        query_vector: list[float],
        top_k: int,
        filter_criteria: MetadataFilter | None = None,
    ) -> list[RetrievedChunk]:
        """Execute a dense-only nearest neighbor vector search."""
        ...

    def search_hybrid(
        self,
        dense_vector: list[float],
        sparse_vector: SparseVector,
        dense_top_k: int,
        sparse_top_k: int,
        rrf_k: int,
        filter_criteria: MetadataFilter | None = None,
    ) -> list[RetrievedChunk]:
        """Execute prefetch-based dense and sparse search fused with RRF."""
        ...


@runtime_checkable
class ParentStore(Protocol):
    """Protocol for SQLite parent chunk hydration and idempotency tracking."""

    def init_schema(self) -> None:
        """Initialize SQLite database tables and indexes."""
        ...

    def get_doc_hash(self, doc_id: str) -> str | None:
        """Retrieve stored content hash for idempotency checking."""
        ...

    def upsert_document_and_parents(
        self,
        doc: CorpusDocument,
        parents: list[ParentChunk],
    ) -> None:
        """Atomically persist document metadata and its hydrated parent chunks."""
        ...

    def delete_document(self, doc_id: str) -> None:
        """Remove a document and its associated parent chunks from the store."""
        ...

    def get_parents(self, parent_ids: list[str]) -> list[ParentChunk]:
        """Retrieve full parent chunks by their identifiers."""
        ...


@runtime_checkable
class LLMClient(Protocol):
    """Protocol for interacting with any OpenAI-compatible language model."""

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        response_format: dict[str, str] | None = None,
    ) -> tuple[str, int, int]:
        """Generate text completion returning (text, prompt_tokens, completion_tokens)."""
        ...

    async def stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> AsyncIterator[str]:
        """Stream response tokens as an asynchronous iterator."""
        ...
