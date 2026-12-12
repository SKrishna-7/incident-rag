"""Local cross-encoder reranker coupled with a calibrated score gate for refusal decisions."""

from typing import Any

from incident_rag.core.exceptions import EmbeddingError, RetrievalError
from incident_rag.core.schemas import RetrievedChunk
from incident_rag.storage.providers import (
    CUDA_PROVIDER,
    InferenceDevice,
    ensure_cuda_libraries_loaded,
    extract_session_providers,
    resolve_onnx_providers,
    verify_requested_device,
)


class FastEmbedReranker:
    """Local cross-encoder reranker adapter powered by FastEmbed's ONNX runtime."""

    def __init__(
        self,
        model_name: str = "Xenova/ms-marco-MiniLM-L-6-v2",
        device: InferenceDevice = "auto",
    ) -> None:
        """Configure model identifier and target ONNX execution device."""
        self.model_name = model_name
        self.device = device
        self._model: Any = None
        self._active_providers: list[str] = []

    @property
    def active_providers(self) -> list[str]:
        """Return resolved or active ONNX execution providers for this reranker."""
        if self._active_providers:
            return list(self._active_providers)
        return resolve_onnx_providers(self.device)

    @property
    def model(self) -> Any:
        """Lazily initialize TextCrossEncoder on first scoring invocation."""
        if self._model is None:
            providers = resolve_onnx_providers(self.device)
            if CUDA_PROVIDER in providers:
                ensure_cuda_libraries_loaded()

            try:
                from fastembed.rerank.cross_encoder import TextCrossEncoder

                loaded = TextCrossEncoder(
                    model_name=self.model_name, providers=providers
                )
                session_providers = extract_session_providers(loaded)
                resolved_active = session_providers or providers
                verify_requested_device(self.device, resolved_active, self.model_name)
                self._active_providers = resolved_active
                self._model = loaded
            except EmbeddingError:
                raise
            except Exception as error:
                raise RetrievalError(
                    f"Failed to load cross-encoder '{self.model_name}': {error}"
                ) from error
        return self._model

    def score(self, query: str, passages: list[str]) -> list[float]:
        """Compute cross-encoder relevance scores for query-passage pairs."""
        if not passages:
            return []

        try:
            scores_generator = self.model.rerank(query=query, documents=passages)
            return [float(score) for score in scores_generator]
        except Exception as error:
            raise RetrievalError(
                f"Cross-encoder reranking failed with '{self.model_name}': {error}"
            ) from error


class ConfidenceGate:
    """Calibrated score gate determining whether retrieved context warrants answering."""

    def __init__(
        self,
        threshold: float,
        min_chunk_score: float | None = None,
    ) -> None:
        """Initialize gate with minimum top-chunk threshold and trailing score cutoff."""
        self.threshold = threshold
        self.min_chunk_score = min_chunk_score

    def evaluate(
        self,
        ranked_chunks: list[RetrievedChunk],
    ) -> tuple[bool, list[RetrievedChunk]]:
        """Evaluate ranked candidates against threshold; short-circuit if ungrounded."""
        if not ranked_chunks:
            return False, []

        top_chunk = ranked_chunks[0]
        top_score = (
            top_chunk.rerank_score
            if top_chunk.rerank_score is not None
            else top_chunk.score
        )

        # Short-circuit if top candidate fails the calibrated confidence threshold
        if top_score < self.threshold:
            return False, []

        # Filter trailing low-confidence candidates if min_chunk_score is specified
        if self.min_chunk_score is not None:
            surviving: list[RetrievedChunk] = []
            for chunk in ranked_chunks:
                score = (
                    chunk.rerank_score
                    if chunk.rerank_score is not None
                    else chunk.score
                )
                if score >= self.min_chunk_score:
                    surviving.append(chunk)

            # Ensure at least the top passing chunk is preserved
            return True, surviving if surviving else [top_chunk]

        return True, ranked_chunks
