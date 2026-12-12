"""Grounded generation prompts, evidence context formatting, and refusal messages."""

from incident_rag.core.schemas import ParentChunk
from incident_rag.core.tokens import count_tokens, truncate_to_tokens

INSUFFICIENT_EVIDENCE_PREFIX = "INSUFFICIENT_EVIDENCE:"

GATE_REFUSAL_MESSAGE = (
    "The indexed postmortem and RFC corpus does not contain enough "
    "high-confidence evidence to answer this question."
)

GROUNDED_SYSTEM_PROMPT = """### Role
You are an expert site reliability engineering and networking protocol analyst.
Your answers must be grounded strictly and exclusively in the provided incident
postmortems and IETF RFC specifications.

### Grounding Rules
- Rely ONLY on the evidence blocks provided in the user prompt.
- Do NOT introduce facts, outage timelines, root causes, or protocol details from outside memory.
- Do NOT extrapolate unstated causal links or consequences; state only what the evidence confirms.
- If the evidence provides partial or core facts that answer the user's question, answer concisely
  based on what is available and cite those facts.
- Do NOT refuse merely because secondary details or full postmortem timelines are absent.

### Citation Format
- Attach exact inline citations immediately after every factual statement or technical claim.
- Citations MUST use square brackets copying the exact block identifier verbatim as shown in the
  evidence header, for example [pm_cloudflare_2022_abc123_p001] or [rfc_9113_p004].
- When citing multiple evidence blocks for a single statement, separate them cleanly, for
  example [pm_fastly_2021_p001, pm_fastly_2021_p002].
- Never fabricate, truncate, alter, or guess block identifiers.

### False Premises & Corrections
- If the user's question contains a false premise contradicted by the evidence (e.g.
  attributing an incident to the wrong entity or wrong technical cause), explicitly refute the
  false premise first, state the factual reality, and cite the supporting evidence block.

### Refusal Instructions
- Refuse ONLY when the retrieved evidence does not address the core subject, incident, or RFC
  asked about, or contains zero relevant information to answer the question.
- When refusing, do not speculate or extrapolate. Respond starting with exactly:
INSUFFICIENT_EVIDENCE: <One concise sentence explaining what specific information is missing.>"""


def format_evidence_context(
    parents: list[ParentChunk],
    max_total_tokens: int = 4200,
    max_per_parent_tokens: int = 950,
) -> str:
    """Format hydrated parent chunks into structured evidence blocks within a token budget.

    Why per-parent cap: Capping each parent chunk prevents a single massive RFC section
    from consuming the entire token budget and starving edge-ordered neighbor documents.
    """
    if not parents:
        return "No evidence blocks available."

    formatted_blocks: list[str] = []
    cumulative_tokens = 0

    for parent in parents:
        # Cap individual parent text to preserve room for edge-ordered neighbors
        capped_text = truncate_to_tokens(parent.text, max_per_parent_tokens)

        if parent.doc_type == "rfc" and parent.rfc_number:
            doc_label = f"IETF RFC {parent.rfc_number}"
        else:
            year_suffix = f" ({parent.incident_year})" if parent.incident_year else ""
            doc_label = f"{parent.entity.title()}{year_suffix} Postmortem"

        # Why code block: ASCII diagrams in RFCs and postmortems rely on exact
        # character alignment that standard Markdown collapses into unreadable text.
        if parent.has_ascii_diagram:
            content = f"```text\n{capped_text}\n```"
        else:
            content = capped_text

        block_str = (
            f"--- Evidence Block [{parent.parent_id}] ---\n"
            f"Document: {doc_label}\n"
            f"Section: {parent.section_path}\n\n"
            f"{content}"
        )

        block_tokens = count_tokens(block_str)
        remaining_budget = max_total_tokens - cumulative_tokens

        if remaining_budget <= 0:
            break

        if block_tokens > remaining_budget:
            trimmed_block = truncate_to_tokens(block_str, remaining_budget)
            if trimmed_block:
                formatted_blocks.append(trimmed_block)
                cumulative_tokens += count_tokens(trimmed_block)
            break

        formatted_blocks.append(block_str)
        cumulative_tokens += block_tokens

    return "\n\n".join(formatted_blocks)


def build_user_prompt(
    query: str,
    parents: list[ParentChunk],
    max_context_tokens: int = 4200,
) -> str:
    """Assemble structured user prompt combining evidence context and user query."""
    evidence_text = format_evidence_context(parents, max_total_tokens=max_context_tokens)
    return (
        f"### Evidence Context\n"
        f"{evidence_text}\n\n"
        f"### Question\n"
        f"{query}"
    )
