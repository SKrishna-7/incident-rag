"""Deterministic extraction and validation of inline bracketed citation IDs."""

import re

from pydantic import BaseModel, ConfigDict

from incident_rag.core.exceptions import CitationVerificationError


class CitationVerificationResult(BaseModel):
    """Result of validating inline citations against retrieved parent identifiers."""

    model_config = ConfigDict(extra="forbid")

    cited_ids: list[str]
    valid_cited_ids: list[str]
    invalid_cited_ids: list[str]
    all_valid: bool


class CitationVerifier:
    """Extracts and verifies inline [parent_id] citations against hydrated context."""

    BRACKET_PATTERN = re.compile(r"\[([^\]]+)\]")
    CITATION_ID_PATTERN = re.compile(r"^(?:pm|rfc)_[a-zA-Z0-9_]+$")

    def extract_citations(self, text: str) -> list[str]:
        """Extract all valid bracketed citation IDs in first-seen order without duplicates."""
        extracted: list[str] = []
        seen: set[str] = set()

        for match in self.BRACKET_PATTERN.finditer(text):
            inner_content = match.group(1)
            # Handle comma-separated citations inside a single bracket pair
            tokens = [token.strip() for token in inner_content.split(",")]
            for token in tokens:
                if self.CITATION_ID_PATTERN.match(token) and token not in seen:
                    seen.add(token)
                    extracted.append(token)

        return extracted

    def verify(
        self,
        answer: str,
        allowed_parent_ids: list[str],
        strict: bool = False,
    ) -> CitationVerificationResult:
        """Partition citations into valid and hallucinated; raise if strict and invalid."""
        cited_ids = self.extract_citations(answer)
        allowed_set = set(allowed_parent_ids)

        valid_cited_ids: list[str] = []
        invalid_cited_ids: list[str] = []

        # Why partition: Distinguishes grounded evidence from hallucinated parent IDs
        for citation_id in cited_ids:
            if citation_id in allowed_set:
                valid_cited_ids.append(citation_id)
            else:
                invalid_cited_ids.append(citation_id)

        all_valid = len(invalid_cited_ids) == 0

        if strict and not all_valid:
            raise CitationVerificationError(
                f"Generated answer contains ungrounded citation IDs: {invalid_cited_ids}"
            )

        return CitationVerificationResult(
            cited_ids=cited_ids,
            valid_cited_ids=valid_cited_ids,
            invalid_cited_ids=invalid_cited_ids,
            all_valid=all_valid,
        )
