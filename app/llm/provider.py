"""Vendor-independent language-model provider contracts."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


class LLMProviderError(RuntimeError):
    """A safe, vendor-independent provider failure."""


class ProviderNotConfigured(LLMProviderError):
    """No explicitly configured provider is available."""


class ProviderTimeout(LLMProviderError):
    """The provider did not respond within the configured timeout."""


class ProviderRateLimited(LLMProviderError):
    """The provider rejected the request due to rate limiting."""


class ProviderUnavailable(LLMProviderError):
    """The provider failed or returned an unusable response."""


@dataclass(frozen=True, slots=True)
class ProviderCompletion:
    content: str
    provider: str
    model: str


@runtime_checkable
class LLMProvider(Protocol):
    """Asynchronous interface used by the retrieval-augmented answer service."""

    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> ProviderCompletion: ...


def provider_response_schema() -> Mapping[str, object]:
    """Strict structured output schema shared with the OpenAI transport."""
    return {
        "type": "object",
        "properties": {
            "claims": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "sources": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["text", "sources"],
                    "additionalProperties": False,
                },
            },
            "insufficient_evidence": {"type": "boolean"},
        },
        "required": ["claims", "insufficient_evidence"],
        "additionalProperties": False,
    }
