from __future__ import annotations

from dataclasses import dataclass, field
from typing import AsyncIterator, NamedTuple, Protocol


@dataclass
class ChatRequest:
    messages: list[dict]
    model: str  # resolved from the tier, never taken from the client
    max_tokens: int | None = None
    temperature: float | None = None
    metadata: dict = field(default_factory=dict)  # opaque; only the mock provider reads it


@dataclass
class ChatResult:
    content: str
    model: str
    input_tokens: int  # ALL prompt tokens, including any served from the provider's cache
    output_tokens: int  # includes thinking/reasoning tokens where the provider bills them as output
    finish_reason: str | None = None
    raw_id: str | None = None
    usage_reported: bool = True  # False => token counts (and cost) are unknown, not zero
    cached_input_tokens: int = 0  # subset of input_tokens that were prompt-cache hits
    truncated: bool = False  # output stopped at max_tokens (a defect flag, not a model answer)


class Chunk(NamedTuple):
    """A piece of a streamed answer. Reasoning chunks count for time to first chunk but aren't the answer."""
    text: str
    reasoning: bool = False


class ProviderError(Exception):
    """error_type is low-cardinality on purpose: it becomes the OTel error.type attribute."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False,
                 error_type: str = "provider_error", retry_after_s: float | None = None):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.error_type = error_type
        self.retry_after_s = retry_after_s  # from the provider's Retry-After header, if any
        self.retries = 0  # retries already made when this error was given up on
        self.backup_error: str | None = None  # set when failover was tried and failed too


class Provider(Protocol):
    name: str

    async def chat(self, req: ChatRequest) -> ChatResult: ...

    def stream(self, req: ChatRequest) -> AsyncIterator[Chunk | ChatResult]:
        """Chunks as they arrive, then one ChatResult (full text and usage) last. Raises ProviderError."""
        ...

    async def aclose(self) -> None: ...
