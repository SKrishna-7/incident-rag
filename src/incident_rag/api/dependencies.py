"""Composition root wiring concrete storage, retrievers, generators, and evaluators."""

from incident_rag.config import AblationConfig, AblationVersion, Settings, get_ablation_config
from incident_rag.evals.runner import AblationRunner
from incident_rag.evals.tier2_judge import Tier2Judge
from incident_rag.generation.llm_client import OpenAICompatibleLLMClient
from incident_rag.generation.pipeline import GenerationPipeline
from incident_rag.generation.verifier import CitationVerifier
from incident_rag.ingestion.chunker import ParentChildChunker
from incident_rag.ingestion.pipeline import IngestionPipeline
from incident_rag.ingestion.tokenizer import FastEmbedSparseEncoder
from incident_rag.retrieval.pipeline import RetrievalPipeline
from incident_rag.retrieval.query_analyzer import QueryAnalyzer
from incident_rag.retrieval.reranker import FastEmbedReranker
from incident_rag.storage.embedder import FastEmbedEmbedder
from incident_rag.storage.providers import InferenceDevice
from incident_rag.storage.qdrant_store import QdrantVectorStore
from incident_rag.storage.sqlite_store import SQLiteParentStore


def build_ingestion_pipeline(
    settings: Settings,
    use_contextual_headers: bool = True,
    collection_name: str | None = None,
    device: InferenceDevice | None = None,
) -> IngestionPipeline:
    """Instantiate and wire concrete ingestion components."""
    collection = collection_name or settings.qdrant_collection
    target_device = device or settings.inference_device
    parent_store = SQLiteParentStore(db_path=settings.sqlite_db_path)
    vector_store = QdrantVectorStore(
        url=settings.qdrant_url,
        collection_name=collection,
    )
    embedder = FastEmbedEmbedder(
        model_name=settings.dense_embed_model,
        device=target_device,
    )
    sparse_encoder = FastEmbedSparseEncoder()
    chunker = ParentChildChunker()

    return IngestionPipeline(
        parent_store=parent_store,
        vector_store=vector_store,
        embedder=embedder,
        sparse_encoder=sparse_encoder,
        chunker=chunker,
        use_contextual_headers=use_contextual_headers,
    )


def build_retrieval_pipeline(
    settings: Settings,
    collection_name: str | None = None,
    device: InferenceDevice | None = None,
    rerank_model: str | None = None,
) -> RetrievalPipeline:
    """Instantiate and wire concrete hybrid retrieval components."""
    collection = collection_name or settings.qdrant_collection
    target_device = device or settings.inference_device
    target_rerank_model = rerank_model or settings.rerank_model

    vector_store = QdrantVectorStore(
        url=settings.qdrant_url,
        collection_name=collection,
    )
    parent_store = SQLiteParentStore(db_path=settings.sqlite_db_path)
    embedder = FastEmbedEmbedder(
        model_name=settings.dense_embed_model,
        device=target_device,
    )
    sparse_encoder = FastEmbedSparseEncoder()
    reranker = FastEmbedReranker(
        model_name=target_rerank_model,
        device=target_device,
    )
    query_analyzer = QueryAnalyzer()

    return RetrievalPipeline(
        vector_store=vector_store,
        parent_store=parent_store,
        embedder=embedder,
        sparse_encoder=sparse_encoder,
        reranker=reranker,
        query_analyzer=query_analyzer,
    )


def build_generation_pipeline(
    settings: Settings,
    retrieval_pipeline: RetrievalPipeline | None = None,
    strict_citations: bool = False,
    collection_name: str | None = None,
    device: InferenceDevice | None = None,
) -> GenerationPipeline:
    """Instantiate and wire concrete generation components with LLM client."""
    retriever = retrieval_pipeline or build_retrieval_pipeline(
        settings, collection_name=collection_name, device=device
    )
    llm_client = OpenAICompatibleLLMClient(
        model=settings.llm_generator_model,
        api_key=settings.llm_api_key,
        api_keys=settings.get_llm_api_keys(),
        base_url=settings.llm_base_url,
    )
    citation_verifier = CitationVerifier()

    return GenerationPipeline(
        retrieval_pipeline=retriever,
        llm_client=llm_client,
        citation_verifier=citation_verifier,
        strict_citations=strict_citations,
        max_context_tokens=settings.max_context_tokens,
    )


def build_ablation_runner(
    settings: Settings,
    run_tier2: bool = False,
    confidence_threshold: float | None = None,
    collection_name: str | None = None,
    judge_max_concurrency: int = 2,
    device: InferenceDevice | None = None,
    rerank_model: str | None = None,
) -> AblationRunner:
    """Instantiate and wire the multi-version ablation evaluation runner."""
    retriever = build_retrieval_pipeline(
        settings,
        collection_name=collection_name,
        device=device,
        rerank_model=rerank_model,
    )
    generator: GenerationPipeline | None = None
    judge: Tier2Judge | None = None

    if run_tier2:
        generator = build_generation_pipeline(
            settings,
            retrieval_pipeline=retriever,
            collection_name=collection_name,
            device=device,
        )
        judge_client = OpenAICompatibleLLMClient(
            model=settings.llm_judge_model,
            api_key=settings.llm_api_key,
            api_keys=settings.get_llm_api_keys(),
            base_url=settings.llm_base_url,
        )
        judge = Tier2Judge(
            llm_client=judge_client,
            max_concurrency=judge_max_concurrency,
            max_context_tokens=settings.max_context_tokens,
        )

    threshold = (
        confidence_threshold
        if confidence_threshold is not None
        else settings.confidence_gate_threshold
    )
    config_overrides: dict[AblationVersion, AblationConfig] = {
        AblationVersion.V3_RERANK_GATE: get_ablation_config(
            AblationVersion.V3_RERANK_GATE
        ).model_copy(update={"confidence_threshold": threshold}),
        AblationVersion.V4_FULL: get_ablation_config(
            AblationVersion.V4_FULL
        ).model_copy(update={"confidence_threshold": threshold}),
    }

    return AblationRunner(
        retrieval_pipeline=retriever,
        generation_pipeline=generator,
        tier2_judge=judge,
        config_overrides=config_overrides,
    )
