"""Stateless BM25 sparse vector encoder powered by FastEmbed Qdrant/bm25."""

from typing import Any

from incident_rag.core.exceptions import EmbeddingError
from incident_rag.core.schemas import SparseVector


class FastEmbedSparseEncoder:
    """Stateless BM25 sparse encoder paired with Qdrant server-side Modifier.IDF."""

    def __init__(self, model_name: str = "Qdrant/bm25") -> None:
        """Configure sparse model identifier without loading tokenizer assets."""
        self.model_name = model_name
        self._model: Any = None

    @property
    def model(self) -> Any:
        """Lazily initialize FastEmbed SparseTextEmbedding on first encoding request."""
        if self._model is None:
            try:
                from fastembed import SparseTextEmbedding

                self._model = SparseTextEmbedding(model_name=self.model_name)
            except Exception as error:
                raise EmbeddingError(
                    f"Failed to initialize FastEmbed sparse model '{self.model_name}': {error}"
                ) from error
        return self._model

    def encode_document(self, text: str) -> SparseVector:
        """Encode a document passage using BM25 term-frequency and length normalization."""
        if not text or not text.strip():
            return SparseVector(indices=[], values=[])

        try:
            # Why embed() vs query_embed(): document encoding applies BM25 term-frequency
            # saturation and document-length normalization; IDF is applied server-side in Qdrant.
            embedding = next(iter(self.model.embed([text])))
            return _to_sparse_vector(embedding)
        except EmbeddingError:
            raise
        except Exception as error:
            raise EmbeddingError(
                f"Failed to encode sparse document with '{self.model_name}': {error}"
            ) from error

    def encode_query(self, text: str) -> SparseVector:
        """Encode search query text into sparse query term weights."""
        if not text or not text.strip():
            return SparseVector(indices=[], values=[])

        try:
            # Why query_embed(): emits lightweight query-term weights without document length
            # normalization so Qdrant's Modifier.IDF handles collection-wide term rarity.
            embedding = next(iter(self.model.query_embed([text])))
            return _to_sparse_vector(embedding)
        except EmbeddingError:
            raise
        except Exception as error:
            raise EmbeddingError(
                f"Failed to encode sparse query with '{self.model_name}': {error}"
            ) from error


def _to_sparse_vector(sparse_embedding: Any) -> SparseVector:
    """Convert a FastEmbed SparseEmbedding into sorted Python lists on SparseVector."""
    raw_indices = [int(idx) for idx in sparse_embedding.indices]
    raw_values = [float(val) for val in sparse_embedding.values]
    if not raw_indices:
        return SparseVector(indices=[], values=[])

    sorted_pairs = sorted(zip(raw_indices, raw_values, strict=True))
    indices = [idx for idx, _ in sorted_pairs]
    values = [val for _, val in sorted_pairs]
    return SparseVector(indices=indices, values=values)
