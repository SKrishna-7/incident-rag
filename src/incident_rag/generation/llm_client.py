"""OpenAI-compatible async LLM adapter supporting key rotation, streaming, and retries."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    RateLimitError,
)

from incident_rag.core.exceptions import GenerationError

logger = logging.getLogger("incident_rag.generation.llm_client")
DEFAULT_BACKOFF_SCHEDULE: list[float] = [2.0, 4.0, 8.0, 16.0]


def _extract_retry_delay(error: RateLimitError, attempt: int) -> float:
    """Extract retry-after header value from response or fall back to exponential schedule."""
    fallback_delay = DEFAULT_BACKOFF_SCHEDULE[min(attempt, len(DEFAULT_BACKOFF_SCHEDULE) - 1)]
    response = getattr(error, "response", None)
    if response is None or not hasattr(response, "headers"):
        return fallback_delay

    retry_after = response.headers.get("retry-after") or response.headers.get("Retry-After")
    if not retry_after:
        return fallback_delay

    try:
        parsed_delay = float(retry_after)
        # Cap delay between 0.1s and 60.0s to prevent unbounded stalls or negative delays
        return min(max(parsed_delay, 0.1), 60.0)
    except (ValueError, TypeError):
        return fallback_delay


def _is_tpd_limit(error: Exception) -> bool:
    """Detect if RateLimitError was caused by daily token exhaustion (TPD)."""
    msg = str(error).lower()
    return "tokens per day" in msg or "tpd" in msg


def _is_http_413_error(error: Exception) -> bool:
    """Detect if API error was caused by payload exceeding TPM limit (HTTP 413)."""
    status_code = getattr(error, "status_code", None)
    if status_code == 413:
        return True
    msg = str(error)
    return "413" in msg or "Request too large" in msg


class APIKeyRotator:
    """Manages round-robin rotation and cooldown tracking across multiple API keys."""

    def __init__(self, keys: list[str]) -> None:
        """Initialize rotator with ordered unique API keys and empty cooldowns."""
        self.keys = keys
        self.cooldown_until: list[float] = [0.0] * len(keys)
        self.next_index: int = 0

    def acquire_healthy_key(self, max_wait_seconds: float = 90.0) -> tuple[int, str, float]:
        """Return (key_index, key, wait_seconds) for the next healthy key.

        If a healthy key is immediately available, wait_seconds is 0.0.
        If all keys are in cooldown, returns the earliest available key with wait_seconds,
        or raises GenerationError if wait exceeds max_wait_seconds.
        """
        if not self.keys:
            raise GenerationError(
                "API key cannot be empty when executing requests against an LLM provider."
            )

        now = time.monotonic()
        total_keys = len(self.keys)

        # 1. Round-robin scan for first key whose cooldown has elapsed
        for offset in range(total_keys):
            idx = (self.next_index + offset) % total_keys
            if now >= self.cooldown_until[idx]:
                self.next_index = (idx + 1) % total_keys
                return idx, self.keys[idx], 0.0

        # 2. All keys are currently in cooldown; find earliest available key
        min_cooldown = min(self.cooldown_until)
        wait_seconds = max(min_cooldown - now, 0.1)

        if wait_seconds > max_wait_seconds:
            raise GenerationError(
                "All configured API keys are currently rate-limited or daily-quota exhausted."
            )

        earliest_idx = self.cooldown_until.index(min_cooldown)
        self.next_index = (earliest_idx + 1) % total_keys
        return earliest_idx, self.keys[earliest_idx], wait_seconds

    def mark_rate_limited(
        self,
        key_index: int,
        retry_after_seconds: float | None = None,
        is_daily_limit: bool = False,
    ) -> None:
        """Place key in cooldown for retry_after (TPM) or 3600s (TPD exhaustion)."""
        now = time.monotonic()
        if is_daily_limit:
            # Why 3600s: Groq TPD exhausts for hours; sidelining prevents useless 429 loops
            cooldown_duration = 3600.0
            logger.warning(
                "API key at index %d exhausted tokens-per-day (TPD) quota. Sidelining for 1 hour.",
                key_index,
            )
        else:
            cooldown_duration = retry_after_seconds if retry_after_seconds is not None else 20.0
            logger.warning(
                "API key at index %d hit rate limit. Cooling down for %.1fs.",
                key_index,
                cooldown_duration,
            )

        self.cooldown_until[key_index] = now + cooldown_duration

    def mark_invalid(self, key_index: int) -> None:
        """Permanently sideline key that failed authentication (HTTP 401)."""
        now = time.monotonic()
        # Why 86400s: An invalid API key cannot recover automatically; sideline for 24h
        self.cooldown_until[key_index] = now + 86400.0
        logger.warning(
            "API key at index %d is invalid or unauthorized (HTTP 401). Sidelining key.",
            key_index,
        )


class OpenAICompatibleLLMClient:
    """Provider-agnostic LLM client wrapping OpenAI-compatible endpoints with key rotation."""

    def __init__(
        self,
        model: str,
        api_key: str = "",
        base_url: str | None = None,
        timeout_seconds: float = 60.0,
        client: AsyncOpenAI | None = None,
        api_keys: list[str] | None = None,
        max_retries: int = 4,
    ) -> None:
        """Configure client parameters and API key rotation pool."""
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self._injected_client = client

        # Resolve keys: prefer explicit api_keys list, else fallback to api_key
        resolved_keys: list[str] = []
        if api_keys:
            resolved_keys = [k.strip() for k in api_keys if k and k.strip()]
        elif api_key and api_key.strip():
            resolved_keys = [api_key.strip()]

        # Allow injected test client without requiring explicit key string
        if self._injected_client is not None and not resolved_keys:
            resolved_keys = ["injected_client_dummy_key"]

        self.rotator = APIKeyRotator(resolved_keys)
        self._client_cache: dict[int, AsyncOpenAI] = {}

    @property
    def client(self) -> AsyncOpenAI:
        """Return AsyncOpenAI instance for backward compatibility with single-client callers."""
        if self._injected_client is not None:
            return self._injected_client
        if not self.rotator.keys:
            raise GenerationError(
                "API key cannot be empty when executing requests against an LLM provider."
            )
        return self._get_client_for_key(0, self.rotator.keys[0])

    def _get_client_for_key(self, key_index: int, key: str) -> AsyncOpenAI:
        """Lazily initialize or retrieve cached AsyncOpenAI client for specified key."""
        if self._injected_client is not None:
            return self._injected_client
        if key_index not in self._client_cache:
            self._client_cache[key_index] = AsyncOpenAI(
                api_key=key,
                base_url=self.base_url,
                timeout=self.timeout_seconds,
            )
        return self._client_cache[key_index]

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        response_format: dict[str, str] | None = None,
    ) -> tuple[str, int, int]:
        """Execute text completion returning response text and prompt/completion token counts."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        request_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if response_format is not None:
            request_kwargs["response_format"] = response_format

        max_attempts = max(len(self.rotator.keys) * 2, self.max_retries + 1)
        for attempt in range(max_attempts):
            key_index, key, wait_seconds = self.rotator.acquire_healthy_key()
            if wait_seconds > 0.0:
                await asyncio.sleep(wait_seconds)

            client = self._get_client_for_key(key_index, key)
            try:
                response = await client.chat.completions.create(**request_kwargs)
                content = response.choices[0].message.content or ""
                prompt_tokens = 0
                completion_tokens = 0
                if response.usage is not None:
                    prompt_tokens = response.usage.prompt_tokens or 0
                    completion_tokens = response.usage.completion_tokens or 0
                return content, prompt_tokens, completion_tokens
            except AuthenticationError as error:
                self.rotator.mark_invalid(key_index)
                if attempt == max_attempts - 1:
                    raise GenerationError(
                        f"LLM completion for model '{self.model}' failed: "
                        f"All configured API keys failed authentication: {error}"
                    ) from error
            except RateLimitError as error:
                is_daily = _is_tpd_limit(error)
                retry_delay = _extract_retry_delay(error, attempt)
                self.rotator.mark_rate_limited(key_index, retry_delay, is_daily_limit=is_daily)
                if attempt == max_attempts - 1:
                    raise GenerationError(
                        f"LLM completion for model '{self.model}' exceeded maximum 429 rate "
                        f"limit retries ({self.max_retries}): {error}"
                    ) from error
            except (APIConnectionError, APITimeoutError) as error:
                logger.warning(
                    "Network connection error calling LLM model '%s': %s. Retrying in 2.0s...",
                    self.model,
                    error,
                )
                if attempt == max_attempts - 1:
                    raise GenerationError(
                        f"LLM completion for model '{self.model}' failed after network "
                        f"retries: {error}"
                    ) from error
                await asyncio.sleep(2.0)
            except Exception as error:
                if _is_http_413_error(error):
                    raise GenerationError(
                        "Request exceeded model TPM limit; reduce MAX_CONTEXT_TOKENS"
                    ) from error
                raise GenerationError(
                    f"LLM completion for model '{self.model}' failed: {error}"
                ) from error

        raise GenerationError(
            f"LLM completion for model '{self.model}' failed after {max_attempts} retries"
        )

    async def stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
    ) -> AsyncIterator[str]:
        """Stream response tokens sequentially as asynchronous text deltas."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        request_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }

        max_attempts = max(len(self.rotator.keys) * 2, self.max_retries + 1)
        stream_response = None

        for attempt in range(max_attempts):
            key_index, key, wait_seconds = self.rotator.acquire_healthy_key()
            if wait_seconds > 0.0:
                await asyncio.sleep(wait_seconds)

            client = self._get_client_for_key(key_index, key)
            try:
                stream_response = await client.chat.completions.create(**request_kwargs)
                break
            except AuthenticationError as error:
                self.rotator.mark_invalid(key_index)
                if attempt == max_attempts - 1:
                    raise GenerationError(
                        f"LLM streaming request for model '{self.model}' failed: "
                        f"All configured API keys failed authentication: {error}"
                    ) from error
            except RateLimitError as error:
                is_daily = _is_tpd_limit(error)
                retry_delay = _extract_retry_delay(error, attempt)
                self.rotator.mark_rate_limited(key_index, retry_delay, is_daily_limit=is_daily)
                if attempt == max_attempts - 1:
                    raise GenerationError(
                        f"LLM streaming request for model '{self.model}' exceeded maximum 429 "
                        f"rate limit retries ({self.max_retries}): {error}"
                    ) from error
            except (APIConnectionError, APITimeoutError) as error:
                logger.warning(
                    "Network connection error calling LLM streaming '%s': %s. Retrying in 2.0s...",
                    self.model,
                    error,
                )
                if attempt == max_attempts - 1:
                    raise GenerationError(
                        f"LLM streaming request for model '{self.model}' failed after network "
                        f"retries: {error}"
                    ) from error
                await asyncio.sleep(2.0)
            except Exception as error:
                if _is_http_413_error(error):
                    raise GenerationError(
                        "Request exceeded model TPM limit; reduce MAX_CONTEXT_TOKENS"
                    ) from error
                raise GenerationError(
                    f"LLM streaming request for model '{self.model}' failed: {error}"
                ) from error

        if stream_response is None:
            raise GenerationError(
                f"LLM streaming request for model '{self.model}' failed "
                f"after {max_attempts} retries"
            )

        try:
            async for chunk in stream_response:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta and delta.content:
                    yield delta.content
        except Exception as error:
            raise GenerationError(
                f"Error encountered during LLM token streaming: {error}"
            ) from error
