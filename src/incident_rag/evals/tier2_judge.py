"""Async binary LLM-as-a-Judge for evaluating faithfulness and correctness."""

import asyncio

from pydantic import BaseModel, ConfigDict

from incident_rag.core.exceptions import EvalSchemaError
from incident_rag.core.protocols import LLMClient
from incident_rag.core.schemas import (
    EvalCategory,
    GoldenQuery,
    JudgeVerdict,
    ParentChunk,
    RAGResponse,
)
from incident_rag.generation.prompts import format_evidence_context

FAITHFULNESS_JUDGE_PROMPT = """### Role
You are an expert evaluator assessing the factual faithfulness of an AI assistant's answer.
Determine whether every single factual claim in the answer is strictly supported by the evidence.

### Rules
- Evaluate against the provided Evidence Chunks and User Question. Disregard outside
  world knowledge.
- If ANY new factual claim or technical assertion in the answer is unsupported by the evidence,
  verdict MUST be FAIL.
- Echoing neutral background framing, entity names, or technical terms already provided in the
  User Question is acceptable and NOT a hallucination.
- If all factual claims are directly supported by the evidence or framed directly from the question,
  verdict MUST be PASS.
- In "evidence_quote", provide the exact quote from the evidence supporting or failing the claim.
- In "reason", provide a concise 1-sentence justification.

### Output Format
Respond strictly with a valid JSON object matching:
{
  "verdict": "PASS" | "FAIL",
  "evidence_quote": "<quote from evidence or 'none'>",
  "reason": "<concise justification>"
}"""

CORRECTNESS_JUDGE_PROMPT = """### Role
You are an expert evaluator assessing the correctness of an AI assistant's answer against a
ground-truth reference answer.

### Rules
- Compare the Assistant Answer against the Reference Answer and the Question.
- If the question required refusal and the assistant cleanly refused, verdict is PASS.
- If the question contained a false premise and the assistant corrected it matching the reference,
  verdict is PASS.
- If the assistant matched the core factual points of the reference answer, verdict is PASS.
- If the assistant hallucinated, contradicted the reference, or failed to refuse, verdict is FAIL.

### Output Format
Respond strictly with a valid JSON object matching:
{
  "verdict": "PASS" | "FAIL",
  "evidence_quote": "<quote from answer or reference>",
  "reason": "<concise justification>"
}"""


class QueryTier2Result(BaseModel):
    """Tier 2 judge verdicts for a single evaluated query."""

    model_config = ConfigDict(extra="forbid")

    query_id: str
    category: EvalCategory
    faithfulness: JudgeVerdict | None = None
    correctness: JudgeVerdict


class Tier2AggregateMetrics(BaseModel):
    """Aggregated Tier 2 pass rates across an evaluation run."""

    model_config = ConfigDict(extra="forbid")

    evaluated_queries: int = 0
    faithfulness_pass_rate: float = 0.0
    correctness_pass_rate: float = 0.0


class Tier2Judge:
    """Evaluates RAG responses for faithfulness and correctness using an injected LLM."""

    def __init__(
        self,
        llm_client: LLMClient,
        max_concurrency: int = 5,
        max_context_tokens: int = 4200,
    ) -> None:
        """Initialize judge with model client, concurrency boundary, and token budget."""
        self.llm_client = llm_client
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.max_context_tokens = max_context_tokens

    def _parse_judge_verdict(self, raw_text: str) -> JudgeVerdict:
        """Parse and validate JSON judge verdict, stripping optional Markdown code fences."""
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if len(lines) >= 2 and lines[-1].strip() == "```":
                cleaned = "\n".join(lines[1:-1]).strip()

        try:
            return JudgeVerdict.model_validate_json(cleaned)
        except Exception as error:
            raise EvalSchemaError(
                f"Failed to parse LLM judge response as JudgeVerdict: {error}\n"
                f"Raw output: {raw_text[:200]}"
            ) from error

    async def evaluate_one(
        self,
        golden: GoldenQuery,
        response: RAGResponse,
        evidence_parents: list[ParentChunk],
    ) -> QueryTier2Result:
        """Evaluate a single query for faithfulness and correctness."""
        async with self.semaphore:
            # Why skip faithfulness on refusal: When an answer is refused, no factual
            # claims were generated over the evidence, so faithfulness is inapplicable.
            if response.refused:
                correctness_verdict = await self._judge_correctness(golden, response)
                return QueryTier2Result(
                    query_id=golden.query_id,
                    category=golden.category,
                    faithfulness=None,
                    correctness=correctness_verdict,
                )

            faithfulness_task = self._judge_faithfulness(
                golden.query, response, evidence_parents
            )
            correctness_task = self._judge_correctness(golden, response)
            faithfulness_verdict, correctness_verdict = await asyncio.gather(
                faithfulness_task, correctness_task
            )

            return QueryTier2Result(
                query_id=golden.query_id,
                category=golden.category,
                faithfulness=faithfulness_verdict,
                correctness=correctness_verdict,
            )

    async def evaluate_batch(
        self,
        items: list[tuple[GoldenQuery, RAGResponse, list[ParentChunk]]],
    ) -> tuple[list[QueryTier2Result], Tier2AggregateMetrics]:
        """Concurrently evaluate a batch of queries, preserving deterministic input order."""
        tasks = [
            self.evaluate_one(golden, response, parents)
            for golden, response, parents in items
        ]
        results = await asyncio.gather(*tasks)

        if not results:
            return [], Tier2AggregateMetrics()

        # Compute pass rates
        faithful_results = [r.faithfulness for r in results if r.faithfulness is not None]
        faithful_passes = sum(1 for v in faithful_results if v.verdict == "PASS")
        faithfulness_rate = (
            faithful_passes / len(faithful_results) if faithful_results else 0.0
        )

        correctness_passes = sum(1 for r in results if r.correctness.verdict == "PASS")
        correctness_rate = correctness_passes / len(results)

        aggregates = Tier2AggregateMetrics(
            evaluated_queries=len(results),
            faithfulness_pass_rate=round(faithfulness_rate, 4),
            correctness_pass_rate=round(correctness_rate, 4),
        )
        return results, aggregates

    async def _judge_faithfulness(
        self,
        query: str,
        response: RAGResponse,
        evidence_parents: list[ParentChunk],
    ) -> JudgeVerdict:
        """Query LLM judge to determine whether answer is fully supported by evidence."""
        evidence_text = format_evidence_context(
            evidence_parents,
            max_total_tokens=self.max_context_tokens,
        )
        user_prompt = (
            f"### User Question\n{query}\n\n"
            f"### Evidence Chunks\n{evidence_text}\n\n"
            f"### Assistant Answer\n{response.answer}"
        )
        raw_text, _, _ = await self.llm_client.complete(
            system_prompt=FAITHFULNESS_JUDGE_PROMPT,
            user_prompt=user_prompt,
            temperature=0.0,
            response_format={"type": "json_object"},
        )
        return self._parse_judge_verdict(raw_text)

    async def _judge_correctness(
        self,
        golden: GoldenQuery,
        response: RAGResponse,
    ) -> JudgeVerdict:
        """Query LLM judge to determine whether answer matches ground truth."""
        refusal_clause = (
            "Yes (Out-of-corpus / unanswerable query)"
            if golden.must_refuse
            else "No (Answerable from corpus)"
        )
        user_prompt = (
            f"### Question\n{golden.query}\n\n"
            f"### Must Refuse\n{refusal_clause}\n\n"
            f"### Reference Answer\n{golden.reference_answer}\n\n"
            f"### Assistant Answer\n{response.answer}\n"
            f"Assistant Refused: {response.refused}"
        )
        raw_text, _, _ = await self.llm_client.complete(
            system_prompt=CORRECTNESS_JUDGE_PROMPT,
            user_prompt=user_prompt,
            temperature=0.0,
            response_format={"type": "json_object"},
        )
        return self._parse_judge_verdict(raw_text)
