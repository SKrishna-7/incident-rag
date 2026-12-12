"""Query analysis, metadata filter extraction, and comparative query decomposition."""

import re

from incident_rag.core.exceptions import RetrievalError
from incident_rag.core.protocols import LLMClient
from incident_rag.core.schemas import MetadataFilter, QueryPlan

# Default major infrastructure companies present in incident corpus
DEFAULT_KNOWN_ENTITIES = {
    "cloudflare",
    "fastly",
    "github",
    "gitlab",
    "meta",
    "facebook",
    "aws",
    "amazon",
    "google",
    "discord",
    "slack",
    "stripe",
    "datadog",
    "honeycomb",
    "incident_io",
    "zerodha",
    "chef_io",
}

# Alias normalization (e.g. facebook -> meta, aws -> amazon)
ENTITY_ALIASES = {
    "facebook": "meta",
    "aws": "amazon",
}


class QueryAnalyzer:
    """Extracts deterministic metadata filters and decomposes comparative queries."""

    def __init__(
        self,
        known_entities: set[str] | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        """Initialize analyzer with recognized domain entities and optional LLM client."""
        self.known_entities = known_entities or set(DEFAULT_KNOWN_ENTITIES)
        self.llm_client = llm_client

    def analyze(
        self,
        query: str,
        enable_metadata_filter: bool = True,
        enable_query_decomposition: bool = True,
    ) -> QueryPlan:
        """Decompose queries and extract metadata filter constraints."""
        if not query or not query.strip():
            raise RetrievalError("Query string cannot be empty or whitespace only")

        cleaned_query = query.strip()

        # Check for multi-incident or RFC-bridge query decomposition
        is_comparative = False
        sub_queries: list[str] = [cleaned_query]

        if enable_query_decomposition:
            is_comp, decomposed = self._decompose_query(cleaned_query)
            if is_comp:
                is_comparative = True
                sub_queries = decomposed

        # Extract top-level metadata filter if enabled and not multi-doc comparative
        top_filter: MetadataFilter | None = None
        if enable_metadata_filter and not is_comparative:
            top_filter = self.extract_subquery_filter(cleaned_query)

        return QueryPlan(
            original_query=cleaned_query,
            sub_queries=sub_queries,
            filters=top_filter,
            is_comparative=is_comparative,
            requires_retrieval=True,
        )

    def extract_subquery_filter(self, text: str) -> MetadataFilter | None:
        """Extract entity, year, and RFC constraints from an individual query or subquery."""
        lowered = text.lower()

        # Extract RFC number
        rfc_match = re.search(r"\brfc[\s-]?(\d{3,5})\b", lowered)
        rfc_number = int(rfc_match.group(1)) if rfc_match else None

        # Extract known entity with alias resolution
        matched_entity: str | None = None
        for entity in self.known_entities:
            pattern = r"\b" + re.escape(entity) + r"\b"
            if re.search(pattern, lowered):
                normalized = ENTITY_ALIASES.get(entity, entity)
                matched_entity = normalized
                break

        # Extract 4-digit incident year between 2010 and 2026
        year_match = re.search(r"\b(20[1-2][0-9])\b", lowered)
        incident_year = int(year_match.group(1)) if year_match else None

        # Case 1: Pure RFC query with no entity mentioned
        if rfc_number is not None and matched_entity is None:
            return MetadataFilter(
                doc_type="rfc",
                rfc_number=rfc_number,
            )

        # Case 2: Postmortem incident query with entity
        if matched_entity is not None:
            return MetadataFilter(
                doc_type="postmortem",
                entity=matched_entity,
                incident_year=incident_year,
            )

        # Case 3: Only year was detected
        if incident_year is not None:
            return MetadataFilter(incident_year=incident_year)

        return None

    def _decompose_query(self, query: str) -> tuple[bool, list[str]]:
        """Identify comparative or cross-domain patterns and split into two sub-queries."""
        # Pattern 1: 'compare X with/and Y'
        compare_match = re.search(
            r"^compare\s+(.+?)\s+(?:with|and|to)\s+(.+)$",
            query,
            re.IGNORECASE,
        )
        if compare_match:
            sub1 = compare_match.group(1).strip()
            sub2 = compare_match.group(2).strip()
            return True, [sub1, sub2]

        # Pattern 2: 'X vs Y' or 'X versus Y'
        vs_match = re.search(r"(.+?)\s+(?:vs\.?|versus)\s+(.+)", query, re.IGNORECASE)
        if vs_match:
            sub1 = vs_match.group(1).strip()
            sub2 = vs_match.group(2).strip()
            return True, [sub1, sub2]

        # Pattern 3: 'difference between X and Y'
        diff_match = re.search(
            r"difference\s+between\s+(.+?)\s+and\s+(.+)",
            query,
            re.IGNORECASE,
        )
        if diff_match:
            sub1 = diff_match.group(1).strip()
            sub2 = diff_match.group(2).strip()
            return True, [sub1, sub2]

        # Pattern 4: RFC-to-incident bridge query
        rfc_match = re.search(r"\bRFC[\s-]?(\d{3,5})\b", query, re.IGNORECASE)
        has_incident_term = any(
            term in query.lower()
            for term in ["outage", "incident", "attack", "exploit", "postmortem", "rapid reset"]
        )
        if rfc_match and has_incident_term:
            rfc_num = rfc_match.group(1)
            sub1 = f"RFC {rfc_num} protocol specification and requirements"
            # Focus sub2 on the incident postmortem by stripping RFC reference
            cleaned_sub2 = re.sub(
                r"\b(?:in\s+|under\s+)?RFC[\s-]?\d{3,5}\b",
                "",
                query,
                flags=re.IGNORECASE,
            ).strip()
            sub2 = f"{cleaned_sub2.rstrip('?')} incident postmortem"
            return True, [sub1, sub2]

        return False, [query]
