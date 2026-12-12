"""Exact token counting and context-budget truncation powered by tiktoken."""

from functools import lru_cache

import tiktoken

DEFAULT_ENCODING_NAME = "cl100k_base"
DEFAULT_TRUNCATION_SUFFIX = "\n[... truncated to fit context budget]"


@lru_cache(maxsize=1)
def _get_encoding() -> tiktoken.Encoding:
    """Lazily load and cache the cl100k_base BPE tokenizer."""
    return tiktoken.get_encoding(DEFAULT_ENCODING_NAME)


def count_tokens(text: str) -> int:
    """Count exact cl100k_base BPE tokens in text."""
    if not text:
        return 0
    encoding = _get_encoding()
    # Disable special-token exceptions so corpus text containing literal markers never crashes
    return len(encoding.encode(text, disallowed_special=()))


def truncate_to_tokens(
    text: str,
    max_tokens: int,
    suffix: str = DEFAULT_TRUNCATION_SUFFIX,
) -> str:
    """Truncate text cleanly at an exact token boundary without splitting characters."""
    if max_tokens <= 0 or not text:
        return ""

    encoding = _get_encoding()
    tokens = encoding.encode(text, disallowed_special=())
    if len(tokens) <= max_tokens:
        return text

    suffix_tokens = encoding.encode(suffix, disallowed_special=())
    content_budget = max_tokens - len(suffix_tokens)
    if content_budget <= 0:
        return encoding.decode(suffix_tokens[:max_tokens])

    truncated_body = encoding.decode(tokens[:content_budget])
    return truncated_body + suffix
