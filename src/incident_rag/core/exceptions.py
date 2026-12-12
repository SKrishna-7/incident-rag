"""Domain exceptions for Incident RAG pipeline stages."""


class IncidentRAGError(Exception):
    """Base exception for all domain errors in Incident RAG."""


class CorpusParseError(IncidentRAGError):
    """Raised when parsing a postmortem markdown or RFC plain-text document fails."""


class StorageConnectionError(IncidentRAGError):
    """Raised when connection to Qdrant or SQLite storage fails or drops."""


class EmbeddingError(IncidentRAGError):
    """Raised when dense embedding generation or sparse BM25 encoding fails."""


class RetrievalError(IncidentRAGError):
    """Raised when hybrid search, RRF fusion, or parent hydration encounters an error."""


class GenerationError(IncidentRAGError):
    """Raised when LLM synthesis or response streaming encounters an error."""


class CitationVerificationError(IncidentRAGError):
    """Raised when citation validation detects ungrounded or invalid chunk identifiers."""


class EvalSchemaError(IncidentRAGError):
    """Raised when an evaluation record or golden dataset query violates schema contracts."""
