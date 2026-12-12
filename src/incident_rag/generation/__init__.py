"""Generation pipeline components for grounded synthesis, citation verification, and tracing."""

from incident_rag.generation.llm_client import OpenAICompatibleLLMClient
from incident_rag.generation.pipeline import GenerationPipeline
from incident_rag.generation.prompts import (
    GATE_REFUSAL_MESSAGE,
    GROUNDED_SYSTEM_PROMPT,
    INSUFFICIENT_EVIDENCE_PREFIX,
    build_user_prompt,
    format_evidence_context,
)
from incident_rag.generation.verifier import CitationVerificationResult, CitationVerifier

__all__ = [
    "GATE_REFUSAL_MESSAGE",
    "GROUNDED_SYSTEM_PROMPT",
    "INSUFFICIENT_EVIDENCE_PREFIX",
    "CitationVerificationResult",
    "CitationVerifier",
    "GenerationPipeline",
    "OpenAICompatibleLLMClient",
    "build_user_prompt",
    "format_evidence_context",
]
