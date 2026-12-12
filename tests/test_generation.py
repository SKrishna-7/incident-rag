"""Offline unit tests for LLM adapter, grounded prompts, citation verifier, and pipeline."""

import time
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from openai import RateLimitError

from incident_rag.config import AblationConfig, AblationVersion
from incident_rag.core.exceptions import CitationVerificationError, GenerationError
from incident_rag.core.protocols import LLMClient
from incident_rag.core.schemas import (
    ParentChunk,
    QueryPlan,
    RAGResponse,
    RetrievedChunk,
    StageLatencyMs,
)
from incident_rag.core.tokens import count_tokens
from incident_rag.generation.llm_client import OpenAICompatibleLLMClient
from incident_rag.generation.pipeline import GenerationPipeline
from incident_rag.generation.prompts import (
    GATE_REFUSAL_MESSAGE,
    INSUFFICIENT_EVIDENCE_PREFIX,
    build_user_prompt,
    format_evidence_context,
)
from incident_rag.generation.verifier import CitationVerifier
from incident_rag.retrieval.pipeline import RetrievalResult

# ---------------------------------------------------------------------------
# In-Memory Test Doubles
# ---------------------------------------------------------------------------


class FakeLLMClient:
    """Mock LLMClient satisfying protocol with customizable outputs."""

    def __init__(
        self,
        canned_response: str = "Identified root cause [pm_cloudflare_2022_p001].",
        prompt_tokens: int = 120,
        completion_tokens: int = 25,
        stream_tokens: list[str] | None = None,
    ) -> None:
        self.canned_response = canned_response
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.stream_tokens = stream_tokens or ["Identified ", "root ", "cause."]
        self.complete_calls: list[dict[str, object]] = []
        self.stream_calls: list[dict[str, object]] = []

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        response_format: dict[str, str] | None = None,
    ) -> tuple[str, int, int]:
        self.complete_calls.append({
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "temperature": temperature,
        })
        return self.canned_response, self.prompt_tokens, self.completion_tokens

    async def stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> AsyncIterator[str]:
        self.stream_calls.append({
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "temperature": temperature,
        })
        for token in self.stream_tokens:
            yield token


class FakeRetrievalPipeline:
    """Mock RetrievalPipeline returning pre-determined RetrievalResult."""

    def __init__(self, result: RetrievalResult) -> None:
        self.result = result
        self.calls: list[tuple[str, AblationConfig]] = []

    async def retrieve(self, query: str, config: AblationConfig) -> RetrievalResult:
        self.calls.append((query, config))
        return self.result


def make_test_parent(
    parent_id: str,
    entity: str = "cloudflare",
    has_ascii: bool = False,
    text: str = "Evidence text",
) -> ParentChunk:
    """Construct parent chunk for generation tests."""
    return ParentChunk(
        parent_id=parent_id,
        doc_id="doc_1",
        doc_type="postmortem",
        entity=entity,
        incident_year=2022,
        section_path="Root Cause > Analysis",
        text=text,
        token_count=100,
        has_ascii_diagram=has_ascii,
        content_hash="hash_abc",
    )


def make_test_retrieval_result(
    parents: list[ParentChunk],
    passed_gate: bool = True,
) -> RetrievalResult:
    """Construct RetrievalResult instance for generation pipeline testing."""
    child_chunks = [
        RetrievedChunk(
            chunk_id=f"{p.parent_id}_c001",
            parent_id=p.parent_id,
            doc_id=p.doc_id,
            score=0.9,
            rerank_score=0.95,
            source_stage="reranked",
            text=p.text,
            section_path=p.section_path,
            entity=p.entity,
            doc_type=p.doc_type,
        )
        for p in parents
    ]
    return RetrievalResult(
        query_plan=QueryPlan(original_query="test query", sub_queries=["test query"]),
        child_chunks=child_chunks,
        hydrated_parents=parents,
        rerank_scores={c.chunk_id: 0.95 for c in child_chunks},
        passed_confidence_gate=passed_gate,
        latencies=StageLatencyMs(search_ms=12.0, rerank_ms=5.0, hydrate_ms=2.0),
        used_filter_fallback=False,
    )


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------


def test_openai_client_protocol_compliance() -> None:
    """Verify OpenAICompatibleLLMClient conforms to LLMClient Protocol."""
    client = OpenAICompatibleLLMClient(model="gpt-4o", api_key="dummy-key")
    assert isinstance(client, LLMClient)


@pytest.mark.asyncio
async def test_openai_client_empty_api_key_guard() -> None:
    """Verify client raises GenerationError on empty key when calling complete or stream."""
    client = OpenAICompatibleLLMClient(model="gpt-4o", api_key="")

    with pytest.raises(GenerationError, match="API key cannot be empty"):
        await client.complete("sys", "user")

    with pytest.raises(GenerationError, match="API key cannot be empty"):
        async for _ in client.stream("sys", "user"):
            pass


@pytest.mark.asyncio
async def test_openai_client_completion_with_mocked_sdk() -> None:
    """Verify completion delegates to SDK and extracts message content and token counts."""
    mock_choice = MagicMock()
    mock_choice.message.content = "Answer with [pm_test_p001]"
    mock_usage = MagicMock()
    mock_usage.prompt_tokens = 50
    mock_usage.completion_tokens = 12

    mock_completion = MagicMock()
    mock_completion.choices = [mock_choice]
    mock_completion.usage = mock_usage

    mock_openai = MagicMock()
    mock_openai.chat.completions.create = AsyncMock(return_value=mock_completion)

    client = OpenAICompatibleLLMClient(
        model="gpt-4o",
        api_key="valid-key",
        client=mock_openai,
    )
    text, prompt_t, comp_t = await client.complete("System prompt", "User prompt")

    assert text == "Answer with [pm_test_p001]"
    assert prompt_t == 50
    assert comp_t == 12


@pytest.mark.asyncio
async def test_openai_client_rate_limit_retry_success() -> None:
    """Verify simulated RateLimitError retries cleanly and succeeds on subsequent attempt."""
    mock_choice = MagicMock()
    mock_choice.message.content = "Answer after rate limit retry"
    mock_completion = MagicMock()
    mock_completion.choices = [mock_choice]
    mock_completion.usage = MagicMock(prompt_tokens=40, completion_tokens=10)

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    res = httpx.Response(429, request=req, headers={"retry-after": "0.01"})
    rate_limit_err = RateLimitError("Rate limit exceeded", response=res, body=None)

    mock_create = AsyncMock(side_effect=[rate_limit_err, mock_completion])
    mock_openai = MagicMock()
    mock_openai.chat.completions.create = mock_create

    client = OpenAICompatibleLLMClient(
        model="openai/gpt-oss-20b",
        api_key="valid-key",
        client=mock_openai,
    )

    text, prompt_t, comp_t = await client.complete("System", "User")
    assert text == "Answer after rate limit retry"
    assert prompt_t == 40
    assert comp_t == 10
    assert mock_create.call_count == 2


@pytest.mark.asyncio
async def test_openai_client_rate_limit_retry_exhausted() -> None:
    """Verify exceeding max retries raises GenerationError."""
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    res = httpx.Response(429, request=req, headers={"retry-after": "0.001"})
    rate_limit_err = RateLimitError("Rate limit exceeded", response=res, body=None)

    mock_create = AsyncMock(side_effect=rate_limit_err)
    mock_openai = MagicMock()
    mock_openai.chat.completions.create = mock_create

    client = OpenAICompatibleLLMClient(
        model="openai/gpt-oss-20b",
        api_key="valid-key",
        client=mock_openai,
    )

    with pytest.raises(GenerationError, match="exceeded maximum 429 rate limit retries"):
        await client.complete("System", "User")

    assert mock_create.call_count == 5  # Initial attempt + 4 retries


def test_prompt_formatting_and_ascii_diagram() -> None:
    """Verify user prompt builds structured evidence and fences ASCII diagrams."""
    p1 = make_test_parent("p1", entity="cloudflare", has_ascii=False, text="Standard prose")
    p2 = make_test_parent("p2", entity="fastly", has_ascii=True, text="+---+\n| A |\n+---+")

    prompt = build_user_prompt("What caused the outage?", [p1, p2])

    assert "### Evidence Context" in prompt
    assert "--- Evidence Block [p1] ---" in prompt
    assert "Standard prose" in prompt
    assert "--- Evidence Block [p2] ---" in prompt
    # ASCII diagram must be fenced in ```text block
    assert "```text\n+---+\n| A |\n+---+\n```" in prompt
    assert "### Question\nWhat caused the outage?" in prompt

    # Empty parents test
    empty_ctx = format_evidence_context([])
    assert empty_ctx == "No evidence blocks available."


def test_citation_verifier_extractions_and_partitioning() -> None:
    """Verify bracketed extraction, prose bracket filtering, and strict validation."""
    verifier = CitationVerifier()
    answer = (
        "Root cause identified in [pm_cloudflare_2022_p001]. "
        "Corroborated by [rfc_9113_p002, pm_fastly_2021_p003]. "
        "Reference [Page 12] and HTTP status [503] are ignored."
    )
    allowed = ["pm_cloudflare_2022_p001", "rfc_9113_p002"]

    # Non-strict verification
    result = verifier.verify(answer=answer, allowed_parent_ids=allowed, strict=False)

    assert result.cited_ids == [
        "pm_cloudflare_2022_p001",
        "rfc_9113_p002",
        "pm_fastly_2021_p003",
    ]
    assert result.valid_cited_ids == ["pm_cloudflare_2022_p001", "rfc_9113_p002"]
    assert result.invalid_cited_ids == ["pm_fastly_2021_p003"]
    assert not result.all_valid

    # Strict mode must raise CitationVerificationError listing the hallucinated ID
    with pytest.raises(CitationVerificationError, match="pm_fastly_2021_p003"):
        verifier.verify(answer=answer, allowed_parent_ids=allowed, strict=True)


@pytest.mark.asyncio
async def test_confidence_gate_short_circuit_in_generation() -> None:
    """Verify confidence gate refusal short-circuits without calling LLM."""
    retrieval_res = make_test_retrieval_result(
        parents=[make_test_parent("p1")],
        passed_gate=False,
    )
    fake_retrieval = FakeRetrievalPipeline(retrieval_res)
    fake_llm = FakeLLMClient()
    verifier = CitationVerifier()

    pipeline = GenerationPipeline(
        retrieval_pipeline=fake_retrieval,  # type: ignore[arg-type]
        llm_client=fake_llm,
        citation_verifier=verifier,
    )

    response = await pipeline.run("Unrelated query", AblationVersion.V3_RERANK_GATE)

    assert response.refused
    assert response.refusal_reason == "confidence_gate_rejected"
    assert response.answer == GATE_REFUSAL_MESSAGE
    assert response.citations == []
    # LLM complete must NOT be called on short-circuit
    assert len(fake_llm.complete_calls) == 0
    assert response.trace.prompt_tokens == 0
    assert response.trace.completion_tokens == 0


@pytest.mark.asyncio
async def test_grounded_happy_path_and_hallucination_tracking() -> None:
    """Verify valid grounded response, hallucination auditing, and model refusal."""
    parent = make_test_parent("pm_cloudflare_2022_p001")
    retrieval_res = make_test_retrieval_result([parent], passed_gate=True)
    fake_retrieval = FakeRetrievalPipeline(retrieval_res)

    # 1. Grounded happy path
    llm_happy = FakeLLMClient(
        canned_response="BGP configuration error occurred [pm_cloudflare_2022_p001]."
    )
    pipeline = GenerationPipeline(
        retrieval_pipeline=fake_retrieval,  # type: ignore[arg-type]
        llm_client=llm_happy,
        citation_verifier=CitationVerifier(),
    )
    resp = await pipeline.run("What happened?", AblationVersion.V4_FULL)

    assert not resp.refused
    assert resp.citations == ["pm_cloudflare_2022_p001"]
    assert resp.trace.invalid_cited_ids == []
    assert resp.trace.prompt_tokens == 120
    assert resp.trace.completion_tokens == 25
    assert resp.trace.latencies.generate_ms > 0

    # 2. Hallucinated citation audit (non-strict mode records invalid IDs in trace)
    llm_hallucination = FakeLLMClient(
        canned_response="BGP route flap [pm_fabricated_p999]."
    )
    pipeline_audit = GenerationPipeline(
        retrieval_pipeline=fake_retrieval,  # type: ignore[arg-type]
        llm_client=llm_hallucination,
        citation_verifier=CitationVerifier(),
        strict_citations=False,
    )
    audit_resp = await pipeline_audit.run("What happened?", AblationVersion.V4_FULL)
    assert not audit_resp.refused
    assert audit_resp.citations == []
    assert audit_resp.trace.invalid_cited_ids == ["pm_fabricated_p999"]

    # 3. Model-level refusal with INSUFFICIENT_EVIDENCE prefix
    llm_refusal = FakeLLMClient(
        canned_response=f"{INSUFFICIENT_EVIDENCE_PREFIX} The corpus lacks internal postmortem data."
    )
    pipeline_refusal = GenerationPipeline(
        retrieval_pipeline=fake_retrieval,  # type: ignore[arg-type]
        llm_client=llm_refusal,
        citation_verifier=CitationVerifier(),
    )
    refusal_resp = await pipeline_refusal.run("Why?", AblationVersion.V4_FULL)
    assert refusal_resp.refused
    assert refusal_resp.refusal_reason == "insufficient_context_in_evidence"
    assert refusal_resp.answer == "The corpus lacks internal postmortem data."


@pytest.mark.asyncio
async def test_streaming_and_ttft_measurement() -> None:
    """Verify token streaming, TTFT latency tracking, and terminal RAGResponse yield."""
    parent = make_test_parent("pm_cloudflare_2022_p001")
    retrieval_res = make_test_retrieval_result([parent], passed_gate=True)
    fake_retrieval = FakeRetrievalPipeline(retrieval_res)

    token_stream = ["BGP ", "withdrawal ", "propagated [pm_cloudflare_2022_p001]."]
    fake_llm = FakeLLMClient(stream_tokens=token_stream)

    pipeline = GenerationPipeline(
        retrieval_pipeline=fake_retrieval,  # type: ignore[arg-type]
        llm_client=fake_llm,
        citation_verifier=CitationVerifier(),
    )

    yielded_items: list[str | RAGResponse] = []
    async for item in pipeline.stream("Explain the outage", AblationVersion.V4_FULL):
        yielded_items.append(item)

    # First items must be string token deltas
    tokens = [item for item in yielded_items if isinstance(item, str)]
    assert tokens == token_stream

    # Terminal item must be full RAGResponse
    final_response = yielded_items[-1]
    assert isinstance(final_response, RAGResponse)
    assert not final_response.refused
    assert final_response.citations == ["pm_cloudflare_2022_p001"]
    assert final_response.trace.latencies.ttft_ms > 0
    assert (
        final_response.trace.latencies.generate_ms
        >= final_response.trace.latencies.ttft_ms
    )


@pytest.mark.asyncio
async def test_streaming_refusal_short_circuit() -> None:
    """Verify streaming short-circuits on gate rejection, yielding only terminal response."""
    retrieval_res = make_test_retrieval_result(
        parents=[make_test_parent("p1")],
        passed_gate=False,
    )
    fake_retrieval = FakeRetrievalPipeline(retrieval_res)
    fake_llm = FakeLLMClient()

    pipeline = GenerationPipeline(
        retrieval_pipeline=fake_retrieval,  # type: ignore[arg-type]
        llm_client=fake_llm,
        citation_verifier=CitationVerifier(),
    )

    yielded_items: list[str | RAGResponse] = []
    async for item in pipeline.stream("Unrelated query", AblationVersion.V3_RERANK_GATE):
        yielded_items.append(item)

    # No string tokens streamed; only the refused RAGResponse
    assert len(yielded_items) == 1
    terminal = yielded_items[0]
    assert isinstance(terminal, RAGResponse)
    assert terminal.refused
    assert terminal.refusal_reason == "confidence_gate_rejected"
    assert len(fake_llm.stream_calls) == 0


@pytest.mark.asyncio
async def test_key_rotator_round_robin_distribution() -> None:
    """Verify round-robin rotation spreads successive calls across all healthy keys."""
    client = OpenAICompatibleLLMClient(
        model="test_model",
        api_keys=["key_0", "key_1", "key_2"],
    )
    mock_clients = [AsyncMock(), AsyncMock(), AsyncMock()]
    for i, mock_cli in enumerate(mock_clients):
        resp = MagicMock()
        resp.choices = [MagicMock(message=MagicMock(content=f"answer_{i}"))]
        resp.usage = MagicMock(prompt_tokens=10, completion_tokens=5)
        mock_cli.chat.completions.create = AsyncMock(return_value=resp)
        client._client_cache[i] = mock_cli

    ans0, _, _ = await client.complete("sys", "user0")
    ans1, _, _ = await client.complete("sys", "user1")
    ans2, _, _ = await client.complete("sys", "user2")

    assert ans0 == "answer_0"
    assert ans1 == "answer_1"
    assert ans2 == "answer_2"
    assert mock_clients[0].chat.completions.create.call_count == 1
    assert mock_clients[1].chat.completions.create.call_count == 1
    assert mock_clients[2].chat.completions.create.call_count == 1


@pytest.mark.asyncio
async def test_key_rotation_failover_on_rate_limit() -> None:
    """Verify immediate failover to next healthy key on RateLimitError with zero sleep."""
    client = OpenAICompatibleLLMClient(
        model="test_model",
        api_keys=["key_0", "key_1"],
    )
    mock0 = AsyncMock()
    mock1 = AsyncMock()

    rate_limit_err = RateLimitError(
        message="Rate limit reached for TPM",
        response=MagicMock(status_code=429, headers={"retry-after": "5"}),
        body=None,
    )
    mock0.chat.completions.create = AsyncMock(side_effect=rate_limit_err)

    resp1 = MagicMock()
    resp1.choices = [MagicMock(message=MagicMock(content="recovered_answer"))]
    resp1.usage = MagicMock(prompt_tokens=10, completion_tokens=5)
    mock1.chat.completions.create = AsyncMock(return_value=resp1)

    client._client_cache[0] = mock0
    client._client_cache[1] = mock1

    ans, _, _ = await client.complete("sys", "user")
    assert ans == "recovered_answer"
    assert mock0.chat.completions.create.call_count == 1
    assert mock1.chat.completions.create.call_count == 1
    assert client.rotator.cooldown_until[0] > 0.0


@pytest.mark.asyncio
async def test_tpd_exhaustion_sidelining() -> None:
    """Verify key hitting tokens per day (TPD) is sidelined while other key continues serving."""
    client = OpenAICompatibleLLMClient(
        model="test_model",
        api_keys=["key_0", "key_1"],
    )
    mock0 = AsyncMock()
    mock1 = AsyncMock()

    tpd_err = RateLimitError(
        message="Rate limit reached on tokens per day (TPD): Limit 200000, Used 200000",
        response=MagicMock(status_code=429, headers={}),
        body=None,
    )
    mock0.chat.completions.create = AsyncMock(side_effect=tpd_err)

    resp1 = MagicMock()
    resp1.choices = [MagicMock(message=MagicMock(content="served_by_key_1"))]
    resp1.usage = MagicMock(prompt_tokens=10, completion_tokens=5)
    mock1.chat.completions.create = AsyncMock(return_value=resp1)

    client._client_cache[0] = mock0
    client._client_cache[1] = mock1

    # First call: key 0 fails with TPD, immediately fails over to key 1
    ans1, _, _ = await client.complete("sys", "user1")
    assert ans1 == "served_by_key_1"
    assert client.rotator.cooldown_until[0] - time.monotonic() > 3000.0

    # Second call: key 0 is skipped completely; directly served by key 1
    ans2, _, _ = await client.complete("sys", "user2")
    assert ans2 == "served_by_key_1"
    assert mock0.chat.completions.create.call_count == 1
    assert mock1.chat.completions.create.call_count == 2


@pytest.mark.asyncio
async def test_all_keys_tpd_exhausted_raises_generation_error() -> None:
    """Verify GenerationError raised when all keys are in long TPD cooldown."""
    client = OpenAICompatibleLLMClient(
        model="test_model",
        api_keys=["key_0", "key_1"],
    )
    now = time.monotonic()
    client.rotator.cooldown_until = [now + 3600.0, now + 3600.0]

    with pytest.raises(GenerationError, match="All configured API keys are currently rate-limited"):
        await client.complete("sys", "user")


@pytest.mark.asyncio
async def test_http_413_payload_too_large_fails_fast() -> None:
    """Verify HTTP 413 raises GenerationError immediately without wasting key rotations."""
    client = OpenAICompatibleLLMClient(
        model="test_model",
        api_keys=["key_0", "key_1"],
    )
    class MockHTTP413Error(Exception):
        status_code = 413

    http_413_err = MockHTTP413Error(
        "Request too large for model ... on tokens per minute (TPM): Limit 8000 (413)"
    )
    mock0 = AsyncMock()
    mock0.chat.completions.create = AsyncMock(side_effect=http_413_err)
    client._client_cache[0] = mock0

    with pytest.raises(GenerationError, match="Request exceeded model TPM limit"):
        await client.complete("sys", "user")

    assert 1 not in client._client_cache


def test_format_evidence_context_token_budget_preserves_edge_ordering() -> None:
    """Verify format_evidence_context caps oversized chunks and preserves edge documents."""
    p0 = make_test_parent("p0_rfc_massive", text="Massive RFC section " * 250)
    p1 = make_test_parent("p1_middle", text="Middle section " * 100)
    p2 = make_test_parent("p2_edge_rank2", text="Rank 2 edge document " * 50)

    formatted = format_evidence_context(
        [p0, p1, p2],
        max_total_tokens=1200,
        max_per_parent_tokens=500,
    )

    assert "[p0_rfc_massive]" in formatted
    assert "[p1_middle]" in formatted
    assert "[... truncated to fit context budget]" in formatted
    assert count_tokens(formatted) <= 1210


@pytest.mark.asyncio
async def test_generation_pipeline_populates_ranked_parent_ids_in_pre_edge_order() -> None:
    """Verify QueryTrace.ranked_parent_ids preserves unique pre-edge retrieval order."""
    p1 = make_test_parent("pm_fastly_2021_p001")
    p2 = make_test_parent("pm_fastly_2021_p002")
    p3 = make_test_parent("rfc_9113_p005")

    c1 = RetrievedChunk(
        chunk_id="c1",
        parent_id=p1.parent_id,
        doc_id=p1.doc_id,
        score=0.95,
        rerank_score=0.95,
        source_stage="reranked",
        text=p1.text,
        section_path=p1.section_path,
        entity=p1.entity,
        doc_type=p1.doc_type,
    )
    c2 = RetrievedChunk(
        chunk_id="c2",
        parent_id=p2.parent_id,
        doc_id=p2.doc_id,
        score=0.90,
        rerank_score=0.90,
        source_stage="reranked",
        text=p2.text,
        section_path=p2.section_path,
        entity=p2.entity,
        doc_type=p2.doc_type,
    )
    c3 = RetrievedChunk(
        chunk_id="c3",
        parent_id=p1.parent_id,
        doc_id=p1.doc_id,
        score=0.85,
        rerank_score=0.85,
        source_stage="reranked",
        text=p1.text,
        section_path=p1.section_path,
        entity=p1.entity,
        doc_type=p1.doc_type,
    )
    c4 = RetrievedChunk(
        chunk_id="c4",
        parent_id=p3.parent_id,
        doc_id=p3.doc_id,
        score=0.80,
        rerank_score=0.80,
        source_stage="reranked",
        text=p3.text,
        section_path=p3.section_path,
        entity=p3.entity,
        doc_type=p3.doc_type,
    )

    retrieval_res = RetrievalResult(
        query_plan=QueryPlan(original_query="query", sub_queries=["query"]),
        child_chunks=[c1, c2, c3, c4],
        hydrated_parents=[p1, p2, p3],
        rerank_scores={"c1": 0.95, "c2": 0.90, "c3": 0.85, "c4": 0.80},
        passed_confidence_gate=True,
        latencies=StageLatencyMs(total_ms=20.0),
        used_filter_fallback=False,
    )
    fake_retrieval = FakeRetrievalPipeline(retrieval_res)
    llm = FakeLLMClient(canned_response="Answer with citation [pm_fastly_2021_p001].")
    pipeline = GenerationPipeline(
        retrieval_pipeline=fake_retrieval,  # type: ignore[arg-type]
        llm_client=llm,
        citation_verifier=CitationVerifier(),
    )

    response = await pipeline.run("query", AblationVersion.V4_FULL)
    assert response.trace.ranked_parent_ids == [
        "pm_fastly_2021_p001",
        "pm_fastly_2021_p002",
        "rfc_9113_p005",
    ]
