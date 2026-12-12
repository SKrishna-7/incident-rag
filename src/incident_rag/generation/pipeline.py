"""Grounded generation pipeline coordinating retrieval, synthesis, verification, and tracing."""

import logging
import time
import uuid
from collections.abc import AsyncIterator

from incident_rag.config import AblationConfig, AblationVersion, get_ablation_config
from incident_rag.core.protocols import LLMClient
from incident_rag.core.schemas import QueryTrace, RAGResponse, RetrievedChunk
from incident_rag.generation.prompts import (
    GATE_REFUSAL_MESSAGE,
    GROUNDED_SYSTEM_PROMPT,
    INSUFFICIENT_EVIDENCE_PREFIX,
    build_user_prompt,
)
from incident_rag.generation.verifier import CitationVerifier
from incident_rag.retrieval.pipeline import RetrievalPipeline, RetrievalResult

logger = logging.getLogger("incident_rag.generation.pipeline")


def _extract_ranked_parent_ids(child_chunks: list[RetrievedChunk]) -> list[str]:
    """Extract unique parent IDs from child chunks preserving original retrieval order."""
    seen: set[str] = set()
    parent_ids: list[str] = []
    for chunk in child_chunks:
        if chunk.parent_id not in seen:
            seen.add(chunk.parent_id)
            parent_ids.append(chunk.parent_id)
    return parent_ids


class GenerationPipeline:
    """Coordinates retrieval context, LLM generation, citation auditing, and tracing."""

    def __init__(
        self,
        retrieval_pipeline: RetrievalPipeline,
        llm_client: LLMClient,
        citation_verifier: CitationVerifier,
        strict_citations: bool = False,
        temperature: float = 0.0,
        max_context_tokens: int = 4200,
    ) -> None:
        """Initialize pipeline with injected retrieval, LLM, and budgeting parameters."""
        self.retrieval_pipeline = retrieval_pipeline
        self.llm_client = llm_client
        self.citation_verifier = citation_verifier
        self.strict_citations = strict_citations
        self.temperature = temperature
        self.max_context_tokens = max_context_tokens

    async def run(
        self,
        query: str,
        version: AblationVersion,
        config: AblationConfig | None = None,
    ) -> RAGResponse:
        """Execute end-to-end RAG query returning verified answer and complete trace."""
        start_time = time.perf_counter()
        active_config = config or get_ablation_config(version)
        retrieval_res = await self.retrieval_pipeline.retrieve(query, active_config)

        # Why short-circuit: If retrieval confidence gate failed, calling the LLM
        # guarantees either a hallucinated answer or unnecessary inference cost.
        if not retrieval_res.passed_confidence_gate:
            return self._build_refusal_response(
                version, retrieval_res, "confidence_gate_rejected", start_time
            )
        if not retrieval_res.hydrated_parents:
            return self._build_refusal_response(
                version, retrieval_res, "no_context_retrieved", start_time
            )

        user_prompt = build_user_prompt(
            query,
            retrieval_res.hydrated_parents,
            max_context_tokens=self.max_context_tokens,
        )
        gen_start = time.perf_counter()
        raw_answer, prompt_tokens, completion_tokens = await self.llm_client.complete(
            system_prompt=GROUNDED_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=self.temperature,
        )
        generate_ms = (time.perf_counter() - gen_start) * 1000.0

        return self._build_rag_response(
            version=version,
            retrieval_result=retrieval_res,
            raw_answer=raw_answer,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            generate_ms=generate_ms,
            ttft_ms=generate_ms,
            start_time=start_time,
        )

    async def stream(
        self,
        query: str,
        version: AblationVersion,
        config: AblationConfig | None = None,
    ) -> AsyncIterator[str | RAGResponse]:
        """Stream generated response tokens, yielding terminal RAGResponse with trace."""
        start_time = time.perf_counter()
        active_config = config or get_ablation_config(version)
        retrieval_res = await self.retrieval_pipeline.retrieve(query, active_config)

        # Short-circuit directly to terminal refusal without calling LLM
        if not retrieval_res.passed_confidence_gate:
            yield self._build_refusal_response(
                version, retrieval_res, "confidence_gate_rejected", start_time
            )
            return
        if not retrieval_res.hydrated_parents:
            yield self._build_refusal_response(
                version, retrieval_res, "no_context_retrieved", start_time
            )
            return

        user_prompt = build_user_prompt(
            query,
            retrieval_res.hydrated_parents,
            max_context_tokens=self.max_context_tokens,
        )
        stream_start = time.perf_counter()
        ttft_ms = 0.0
        first_token_seen = False
        tokens: list[str] = []

        async for token in self.llm_client.stream(
            system_prompt=GROUNDED_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=self.temperature,
        ):
            if not first_token_seen and token.strip():
                # Why TTFT: First token arrival marks true perceived interactivity latency
                ttft_ms = (time.perf_counter() - stream_start) * 1000.0
                first_token_seen = True
            tokens.append(token)
            yield token

        generate_ms = (time.perf_counter() - stream_start) * 1000.0
        if not first_token_seen:
            ttft_ms = generate_ms

        final_response = self._build_rag_response(
            version=version,
            retrieval_result=retrieval_res,
            raw_answer="".join(tokens),
            prompt_tokens=len(user_prompt.split()),
            completion_tokens=len(tokens),
            generate_ms=generate_ms,
            ttft_ms=ttft_ms,
            start_time=start_time,
        )
        yield final_response

    def _build_refusal_response(
        self,
        version: AblationVersion,
        retrieval_result: RetrievalResult,
        refusal_reason: str,
        start_time: float,
    ) -> RAGResponse:
        """Construct deterministic refusal response when gate fails or context is missing."""
        latencies = retrieval_result.latencies.model_copy()
        latencies.total_ms = (time.perf_counter() - start_time) * 1000.0

        ranked_parents = _extract_ranked_parent_ids(retrieval_result.child_chunks)
        trace = QueryTrace(
            trace_id=str(uuid.uuid4()),
            ablation_version=version,
            query_plan=retrieval_result.query_plan,
            retrieved_child_ids=[c.chunk_id for c in retrieval_result.child_chunks],
            ranked_parent_ids=ranked_parents,
            rerank_scores=retrieval_result.rerank_scores,
            passed_confidence_gate=retrieval_result.passed_confidence_gate,
            hydrated_parent_ids=[
                p.parent_id for p in retrieval_result.hydrated_parents
            ],
            cited_ids=[],
            invalid_cited_ids=[],
            latencies=latencies,
            prompt_tokens=0,
            completion_tokens=0,
        )
        self._log_trace(trace)

        return RAGResponse(
            answer=GATE_REFUSAL_MESSAGE,
            refused=True,
            refusal_reason=refusal_reason,
            citations=[],
            trace=trace,
        )

    def _build_rag_response(
        self,
        version: AblationVersion,
        retrieval_result: RetrievalResult,
        raw_answer: str,
        prompt_tokens: int,
        completion_tokens: int,
        generate_ms: float,
        ttft_ms: float,
        start_time: float,
    ) -> RAGResponse:
        """Parse answer, run citation verification, record latencies, and assemble trace."""
        latencies = retrieval_result.latencies.model_copy()
        latencies.generate_ms = generate_ms
        latencies.ttft_ms = ttft_ms
        latencies.total_ms = (time.perf_counter() - start_time) * 1000.0

        # Detect model-level refusal starting with INSUFFICIENT_EVIDENCE:
        refused = False
        refusal_reason: str | None = None
        clean_answer = raw_answer
        if raw_answer.startswith(INSUFFICIENT_EVIDENCE_PREFIX):
            refused = True
            refusal_reason = "insufficient_context_in_evidence"
            clean_answer = raw_answer[len(INSUFFICIENT_EVIDENCE_PREFIX):].strip()

        allowed_ids = [p.parent_id for p in retrieval_result.hydrated_parents]
        citation_res = self.citation_verifier.verify(
            answer=raw_answer,
            allowed_parent_ids=allowed_ids,
            strict=self.strict_citations,
        )

        ranked_parents = _extract_ranked_parent_ids(retrieval_result.child_chunks)
        trace = QueryTrace(
            trace_id=str(uuid.uuid4()),
            ablation_version=version,
            query_plan=retrieval_result.query_plan,
            retrieved_child_ids=[c.chunk_id for c in retrieval_result.child_chunks],
            ranked_parent_ids=ranked_parents,
            rerank_scores=retrieval_result.rerank_scores,
            passed_confidence_gate=retrieval_result.passed_confidence_gate,
            hydrated_parent_ids=allowed_ids,
            cited_ids=citation_res.cited_ids,
            invalid_cited_ids=citation_res.invalid_cited_ids,
            latencies=latencies,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        self._log_trace(trace)

        return RAGResponse(
            answer=clean_answer,
            refused=refused,
            refusal_reason=refusal_reason,
            citations=citation_res.valid_cited_ids,
            trace=trace,
        )

    def _log_trace(self, trace: QueryTrace) -> None:
        """Log structured execution trace as JSON for offline observability."""
        logger.info("QUERY_TRACE: %s", trace.model_dump_json())
