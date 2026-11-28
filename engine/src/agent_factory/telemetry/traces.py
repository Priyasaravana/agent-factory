"""The factory's traces: change → station → agent call → tool call (telemetry plan §5, O3).

- **Semantic conventions.** Agent spans follow OpenTelemetry's `gen_ai.*` conventions
  (`gen_ai.operation.name`, `gen_ai.request.model`, `gen_ai.usage.*_tokens`), still "Development"
  in late 2026, so the version is pinned (`SEMCONV_SCHEMA`) and renames are absorbed in the collector.
  Content capture stays off: no prompt, response or tool input or result is ever an attribute.
- **One trace per change.** A change's trace id is derived from the factory id and the change id
  (`trace_id_for`), so every run of a change (a resume, a restart) lands in the same trace and the
  sealed evidence manifest can name it before anything is exported.
- **The redaction boundary.** `RedactingProcessor` sits in front of the batch processor: a finished
  span is copied with only allowed, vetted attributes, events and resource before it is queued, so a
  batch never holds a raw value; `RedactingSpanExporter` vets again as the last step before the wire.
  A span that can't be vetted is not exported and is counted on `telemetry_redaction_failures_total`.
- **No baggage.** Only W3C trace context is propagated; baggage is never read, copied or exported.
- **Export** is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` (or `..._TRACES_ENDPOINT`) is set, with
  `OTEL_TRACES_EXPORTER` other than `none`. Spans are still made, so log lines carry trace ids.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import random
from collections.abc import Iterator, Mapping, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.id_generator import IdGenerator
from opentelemetry.trace import Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from agent_factory.telemetry import redact
from agent_factory.telemetry.metrics import METRICS

if TYPE_CHECKING:
    from agent_factory.state.base import StateStore

log = logging.getLogger("agent_factory.telemetry")

SEMCONV_SCHEMA = "https://opentelemetry.io/schemas/1.37.0"  # pinned: gen_ai.* is still Development
SCOPE = "agent_factory"
_trace_for: ContextVar[int | None] = ContextVar("agent_factory_trace_id", default=None)


def trace_id_for(factory_id: str, change_id: str) -> int:
    """The trace id of every span of one change (128 bits, never zero; pure)."""
    n = int(hashlib.sha256(f"agent-factory:{factory_id}:{change_id}".encode()).hexdigest()[:32], 16)
    return n or 1


def hex_trace_id(n: int) -> str:
    return f"{n:032x}"


class ChangeIds(IdGenerator):
    """Random ids, except a change's root span, which takes the change's derived trace id."""

    def generate_span_id(self) -> int:
        return random.getrandbits(64) or 1

    def generate_trace_id(self) -> int:
        return _trace_for.get() or random.getrandbits(128) or 1


def _clean_span(span: ReadableSpan) -> ReadableSpan:
    """A copy of a finished span with only vetted content. Raises RedactionError."""
    events = [
        Event(
            redact.text(e.name),
            redact.attributes(e.attributes, redact.EVENT_ATTRIBUTES),
            timestamp=e.timestamp,
        )
        for e in span.events
    ]
    status = span.status
    if status.description:
        status = Status(status.status_code, redact.text(status.description))
    return ReadableSpan(
        name=redact.text(span.name),
        context=span.context,
        parent=span.parent,
        resource=Resource(redact.resource(span.resource.attributes), span.resource.schema_url),
        attributes=redact.attributes(span.attributes, redact.SPAN_ATTRIBUTES),
        events=events,
        links=(),  # links carry other traces' attributes; none are made by the factory
        kind=span.kind,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class RedactingProcessor(SpanProcessor):
    """Vets each finished span before the inner processor (the batch) ever holds it."""

    def __init__(self, inner: SpanProcessor) -> None:
        self.inner = inner

    def on_start(self, span: Span, parent_context: Any = None) -> None:
        self.inner.on_start(span, parent_context=parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        try:
            clean = _clean_span(span)
        except Exception:  # noqa: BLE001 - fail closed: the span is dropped, never sent raw
            METRICS.redaction_failed("traces")
            log.warning("telemetry_redaction_failed", extra={"attributes": {"agent_factory.event": "span dropped"}})
            return
        self.inner.on_end(clean)

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


class RedactingSpanExporter(SpanExporter):
    """The last step before the wire: every span vetted again (defence in depth)."""

    def __init__(self, inner: SpanExporter) -> None:
        self.inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        out = []
        for s in spans:
            try:
                out.append(_clean_span(s))
            except Exception:  # noqa: BLE001 - fail closed
                METRICS.redaction_failed("traces")
        return self.inner.export(out) if out else SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


def export_enabled(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    if (env.get("OTEL_TRACES_EXPORTER") or "otlp").strip().lower() == "none":
        return False
    return bool(env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_ENDPOINT"))


def build_provider(resource: Mapping[str, Any], exporter: SpanExporter | None = None) -> TracerProvider:
    """A tracer provider on the redaction boundary. `exporter` None and export enabled: OTLP over HTTP."""
    provider = TracerProvider(
        resource=Resource(redact.resource(resource), SEMCONV_SCHEMA),  # never OTEL_RESOURCE_ATTRIBUTES
        id_generator=ChangeIds(),
    )
    if exporter is None and export_enabled():
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter()
    if exporter is not None:
        provider.add_span_processor(RedactingProcessor(BatchSpanProcessor(RedactingSpanExporter(exporter))))
    return provider


_provider: TracerProvider | None = None
_persist_roots = True


def install(provider: TracerProvider, *, persist_roots: bool = True) -> None:
    """Make `provider` the factory's tracer provider (spans go nowhere until this runs)."""
    global _provider, _persist_roots
    _provider = provider
    _persist_roots = persist_roots
    propagate.set_global_textmap(TraceContextTextMapPropagator())  # trace context only, never baggage


def shutdown() -> None:
    global _provider
    if _provider is not None:
        _provider.shutdown()
        _provider = None


def tracer() -> trace.Tracer:
    if _provider is None:
        return trace.NoOpTracer()
    return _provider.get_tracer(SCOPE, schema_url=SEMCONV_SCHEMA)


def _change_root(
    store: StateStore, factory_id: str, change_id: str, attributes: Mapping[str, Any]
) -> trace.SpanContext:
    trace_id = trace_id_for(factory_id, change_id)
    key = f"telemetry.change-root.{change_id}"
    if saved := store.get_meta(key):
        span_id, flags = saved.split(":")
        return trace.SpanContext(trace_id, int(span_id, 16), False, trace.TraceFlags(int(flags, 16)))

    # End the root immediately so a pause or crash leaves a parent for subsequent attempts.
    # Work duration and outcome are recorded on the child spans.
    token = _trace_for.set(trace_id)
    try:
        span = tracer().start_span(
            "change", context=trace.set_span_in_context(trace.INVALID_SPAN), attributes=attributes
        )
        root = span.get_span_context()
        span.end()
        if root.is_valid and _persist_roots:
            # A stdout-only run must leave the root available to emit if export is enabled later.
            store.set_meta(key, f"{root.span_id:016x}:{int(root.trace_flags):02x}")
        return root
    finally:
        _trace_for.reset(token)


@contextlib.contextmanager
def change_span(store: StateStore, factory_id: str, change: Any, name: str = "change attempt") -> Iterator[trace.Span]:
    """Attach execution attempts and follow-up work to the same persisted root."""
    attributes = {
        "agent_factory.change.id": change.id,
        "agent_factory.change.kind": str(change.kind),
        "agent_factory.change.iteration": int(change.iteration),
        "agent_factory.product.id": change.product_id,
    }
    root = _change_root(store, factory_id, change.id, attributes)
    parent = trace.set_span_in_context(trace.NonRecordingSpan(root))
    with tracer().start_as_current_span(name, context=parent, attributes=attributes) as span:
        if name == "change attempt":
            log.info("change execution started", extra={"attributes": {"agent_factory.change.id": change.id}})
        try:
            yield span
        finally:
            set_outcome(span, str(change.status))


@contextlib.contextmanager
def station_span(station_id: str, handler: str, attempt: int) -> Iterator[trace.Span]:
    with tracer().start_as_current_span(
        f"station {handler}",
        attributes={
            "agent_factory.station.id": station_id,
            "agent_factory.station.handler": handler,
            "agent_factory.station.attempt": attempt,
        },
    ) as span:
        yield span


def set_outcome(span: trace.Span, outcome: str) -> None:
    span.set_attribute("agent_factory.outcome", outcome)
    if outcome == "failed":
        span.set_status(Status(StatusCode.ERROR))


class AgentSpans:
    """The span of one agent call and its tool calls (one per tool use, ended by its result)."""

    def __init__(self, station: str, role: str, model: str) -> None:
        self.span = tracer().start_span(
            f"invoke_agent {role}",
            attributes={
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.provider.name": "anthropic",
                "gen_ai.agent.name": role,
                "gen_ai.request.model": model,
                "agent_factory.agent.role": role,
                "agent_factory.station.id": station,
            },
        )
        self._ctx = trace.set_span_in_context(self.span)
        self.tools: dict[str, trace.Span] = {}

    def tool_use(self, tool: str, call_id: str) -> None:
        span = tracer().start_span(
            f"execute_tool {tool}",
            context=self._ctx,
            attributes={
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": tool,
                "gen_ai.tool.call.id": call_id,
            },
        )
        self.tools[call_id or f"#{len(self.tools)}"] = span

    def tool_result(self, call_id: str, is_error: bool) -> None:
        if (span := self.tools.pop(call_id, None)) is not None:
            if is_error:
                span.set_attribute("error.type", "tool_error")
                span.set_status(Status(StatusCode.ERROR))
            span.end()

    def finish(self, summary: Mapping[str, Any]) -> None:
        for span in self.tools.values():
            span.end()
        self.tools.clear()
        usage = summary.get("usage") or {}
        attrs: dict[str, Any] = {
            "gen_ai.usage.input_tokens": int(sum(float((u or {}).get("input") or 0) for u in usage.values())),
            "gen_ai.usage.output_tokens": int(sum(float((u or {}).get("output") or 0) for u in usage.values())),
            "agent_factory.agent.turns": int(summary.get("turns") or 0),
            "agent_factory.agent.tool_calls": int(summary.get("tool_calls") or 0),
            "agent_factory.agent.denied": int(summary.get("denied") or 0),
            "agent_factory.cost_usd": float(summary.get("cost_usd") or 0.0),
        }
        spend = (summary.get("gateway") or {}).get("spend_usd")
        if isinstance(spend, int | float):
            attrs["agent_factory.gateway.spend_usd"] = float(spend)
        self.span.set_attributes(attrs)
        if not summary.get("ok"):
            self.span.set_attribute("error.type", "agent_call_failed")
            self.span.set_status(Status(StatusCode.ERROR))
        self.span.end()
