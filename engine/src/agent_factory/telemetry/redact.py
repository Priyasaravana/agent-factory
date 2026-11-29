"""The redaction boundary for everything the factory exports (plans/telemetry-standards.md §2).

Every log record, span and resource attribute passes through here inside the process, before it
is batched, written or sent. Pure functions over values, plus the process-wide `REDACTOR` of
resolved secrets (`secret_refs.py`):

- **Allow-lists.** Spans and logs keep only declared attribute keys (`SPAN_ATTRIBUTES`,
  `LOG_ATTRIBUTES`); resource attributes only `RESOURCE_KEYS`. Anything else is dropped, so an
  instrumentation library or a careless call can't add a field that carries a prompt or a token.
- **Values.** Every string is masked for the resolved secret values and for token patterns
  (bearer, API keys, the gateway's virtual keys, GitHub tokens, JWTs); URL attributes lose their
  query string.
- **Fail closed.** A value that can't be vetted (an unexpected type, an oversized string) raises
  `RedactionError`: the caller drops the whole record and counts it on
  `telemetry_redaction_failures_total`. Never a fallback to the raw value.

Prompt and tool-result content are never put in telemetry in the first place (GenAI content
capture stays off, transcripts stay in the ledger); the allow-lists make that hold.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from agent_factory.secret_refs import MASK, REDACTOR

MAX_VALUE = 8192  # characters; a longer value is not vetted, so its record is dropped
MAX_ITEMS = 64

# resource attributes the factory sets itself (§1, §3a); never read from OTEL_RESOURCE_ATTRIBUTES
RESOURCE_KEYS = frozenset(
    {
        "service.name",
        "service.version",
        "deployment.environment.name",
        "agent_factory.factory.id",
        "agent_factory.product.id",
    }
)

# the attribute keys the factory's spans may export (change → station → agent call → tool call)
SPAN_ATTRIBUTES = frozenset(
    {
        "agent_factory.change.id",
        "agent_factory.change.kind",
        "agent_factory.change.iteration",
        "agent_factory.product.id",
        "agent_factory.station.id",
        "agent_factory.station.handler",
        "agent_factory.station.attempt",
        "agent_factory.outcome",
        "agent_factory.agent.role",
        "agent_factory.agent.turns",
        "agent_factory.agent.tool_calls",
        "agent_factory.agent.denied",
        "agent_factory.cost_usd",
        "agent_factory.gateway.spend_usd",
        "gen_ai.operation.name",
        "gen_ai.provider.name",
        "gen_ai.agent.name",
        "gen_ai.request.model",
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        "gen_ai.tool.name",
        "gen_ai.tool.call.id",
        "error.type",
    }
)
# span event attributes (an exception recorded on a span): the message and stack are masked like any value
EVENT_ATTRIBUTES = frozenset({"exception.type", "exception.message", "exception.stacktrace", "exception.escaped"})

# the attribute keys the factory's log lines may carry
LOG_ATTRIBUTES = frozenset(
    {
        "logger",
        "code.function.name",
        "code.line.number",
        "exception.type",
        "exception.message",
        "exception.stacktrace",
        "http.request.method",
        "http.response.status_code",
        "url.path",
        "agent_factory.change.id",
        "agent_factory.product.id",
        "agent_factory.station.id",
        "agent_factory.event",
    }
)

URL_KEYS = frozenset({"url.full", "url.path", "http.url", "http.target"})

TOKEN_PATTERNS = (
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),  # Anthropic, OpenAI and LiteLLM (the gateway's virtual keys)
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # a JWT
    re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)=[^\s&\"']+"),
)


class RedactionError(ValueError):
    """A value the boundary can't vet: its record is dropped, never exported raw."""


def text(s: str) -> str:
    """A string with every resolved secret and token pattern masked."""
    if len(s) > MAX_VALUE:
        raise RedactionError(f"value too long to vet ({len(s)} characters)")
    s = REDACTOR.text(s)
    for pat in TOKEN_PATTERNS:
        s = pat.sub(MASK, s)
    return s


def url(s: str) -> str:
    """A URL or path without its query string or fragment, then masked."""
    return text(s.split("?", 1)[0].split("#", 1)[0])


def value(v: Any, key: str = "") -> Any:
    """One attribute value, vetted. Raises RedactionError for anything it can't vet."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int | float):
        return v
    if isinstance(v, str):
        return url(v) if key in URL_KEYS else text(v)
    if isinstance(v, list | tuple):
        if len(v) > MAX_ITEMS:
            raise RedactionError(f"{key}: too many items to vet ({len(v)})")
        out = []
        for item in v:
            if isinstance(item, list | tuple | dict):
                raise RedactionError(f"{key}: nested values are not vetted")
            out.append(value(item, key))
        return out
    raise RedactionError(f"{key}: a {type(v).__name__} value is not vetted")


def attributes(attrs: Mapping[str, Any] | None, allowed: Iterable[str]) -> dict[str, Any]:
    """Only the allowed keys, each value vetted; None values are dropped."""
    keep = allowed if isinstance(allowed, frozenset | set) else frozenset(allowed)
    return {k: value(v, k) for k, v in (attrs or {}).items() if k in keep and v is not None}


def resource(attrs: Mapping[str, Any]) -> dict[str, Any]:
    return attributes(attrs, RESOURCE_KEYS)
