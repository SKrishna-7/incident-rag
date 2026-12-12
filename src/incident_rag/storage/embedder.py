"""Local dense embedder adapter powered by FastEmbed ONNX runtime."""

from typing import Any

from incident_rag.core.exceptions import EmbeddingError
from incident_rag.storage.providers import (
    CUDA_PROVIDER,
    InferenceDevice,
    ensure_cuda_libraries_loaded,
    extract_session_providers,
    resolve_onnx_providers,
    verify_requested_device,
)


class FastEmbedEmbedder:
    """Generates local dense embeddings using FastEmbed's ONNX runtime."""

    def __init__(
        self,
        model_name: str = "BAAI/bge-small-en-v1.5",
        device: InferenceDevice = "auto",
    ) -> None:
        """Configure the embedder with a model identifier and target ONNX device."""
        self.model_name = model_name
        self.device = device
        self._model: Any = None
        self._dimension: int | None = None
        self._active_providers: list[str] = []

    @property
    def active_providers(self) -> list[str]:
        """Return resolved or active ONNX execution providers for this embedder."""
        if self._active_providers:
            return list(self._active_providers)
        return resolve_onnx_providers(self.device)

    @property
    def model(self) -> Any:
        """Lazily instantiate the TextEmbedding model on first compute request."""
        if self._model is None:
            providers = resolve_onnx_providers(self.device)
            if CUDA_PROVIDER in providers:
                ensure_cuda_libraries_loaded()

            try:
                from fastembed import TextEmbedding

                loaded = TextEmbedding(model_name=self.model_name, providers=providers)
                session_providers = extract_session_providers(loaded)
                resolved_active = session_providers or providers
                verify_requested_device(self.device, resolved_active, self.model_name)
                self._active_providers = resolved_active
                self._model = loaded
            except EmbeddingError:
                raise
            except Exception as error:
                raise EmbeddingError(
                    f"Failed to initialize FastEmbed model '{self.model_name}': {error}"
                ) from error
        return self._model

    @property
    def dimension(self) -> int:
        """Return the dense vector dimension, resolved without downloading weights."""
        if self._dimension is not None:
            return self._dimension

        try:
            from fastembed import TextEmbedding

            self._dimension = TextEmbedding.get_embedding_size(self.model_name)
            return self._dimension
        except Exception:
            # Fallback to query probe if the model registry does not recognize the name
            probe_vector = self.embed_query("probe")
            self._dimension = len(probe_vector)
            return self._dimension

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Generate dense vectors for document passages using passage prefixing."""
        if not texts:
            raise EmbeddingError("Passage texts list cannot be empty for embedding")

        try:
            vector_generator = self.model.passage_embed(texts)
            return [vector.tolist() for vector in vector_generator]
        except Exception as error:
            raise EmbeddingError(
                f"Failed to generate passage embeddings with '{self.model_name}': {error}"
            ) from error

    def embed_query(self, text: str) -> list[float]:
        """Generate a dense vector for a search query using query prefixing."""
        if not text or not text.strip():
            raise EmbeddingError("Query text cannot be empty for embedding")

        try:
            vector_generator = self.model.query_embed([text])
            first_vector = next(iter(vector_generator))
            return first_vector.tolist()
        except Exception as error:
            raise EmbeddingError(
                f"Failed to generate query embedding with '{self.model_name}': {error}"
            ) from error
