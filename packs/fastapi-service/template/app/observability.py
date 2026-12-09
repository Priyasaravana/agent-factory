"""Logs, metrics and traces for the golden path (Level 3 observability), on open standards.

- Logs: one JSON object per line on stdout, on the log contract
  (telemetry/log-record.v1.json: the OpenTelemetry log data model), each with the request id and,
  inside a request, its trace_id and span_id. With TELEMETRY_LOGS_INGEST=otlp and an OTLP
  endpoint the same records also go out over OTLP (the logs bridge); with cluster-agent (the
  default) only stdout, so the cluster's log agent never sees a line twice.
- Metrics: Prometheus at /metrics (request count and latency per route).
- Traces: OpenTelemetry; spans are always made (so logs carry trace ids) and exported over OTLP
  when OTEL_EXPORTER_OTLP_ENDPOINT is set.
- Redaction runs before anything is written or sent: Authorization and Cookie headers,
  password-like fields, URL query strings, token patterns and the app's own secret values are
  never in a log line or a span. A record that can't be vetted is dropped and counted on
  telemetry_redaction_failures_total. Never a fallback to the raw value.
"""

import json
import logging
import os
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request, Response
from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

request_id: ContextVar[str] = ContextVar("request_id", default="-")

REQUESTS = Counter("http_requests_total", "HTTP requests", ["method", "route", "status"])
LATENCY = Histogram("http_request_duration_seconds", "HTTP request latency", ["method", "route"])
# The stable OpenTelemetry HTTP server metric (http.server.request.duration, seconds), in
# Prometheus as http_server_request_duration_seconds_{bucket,sum,count}. Its _count is what the
# factory's watch reads from pack 1.4.0 on; the two series above stay for one version while
# products move (telemetry plan §4).
DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10)
DURATION = Histogram(
    "http_server_request_duration_seconds",
    "Duration of HTTP server requests",
    ["http_request_method", "url_scheme", "http_response_status_code", "http_route", "error_type"],
    buckets=DURATION_BUCKETS,
)
KNOWN_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "DELETE", "CONNECT", "OPTIONS", "TRACE", "PATCH"}
)


def method_attribute(method: str) -> str:
    """`http.request.method`: a known method, else `_OTHER` (bounded cardinality)."""
    return method if method in KNOWN_METHODS else "_OTHER"


REDACTION_FAILURES = Counter(
    "telemetry_redaction_failures_total",
    "Telemetry records dropped because redaction failed or met a value it could not vet",
    ["signal"],
)
LOG_EXPORT_FAILURES = Counter(
    "telemetry_log_export_failures_total",
    "Log records rejected by the OTLP logging bridge",
)
for _signal in ("logs", "traces"):
    REDACTION_FAILURES.labels(_signal)

log = logging.getLogger("app.http")

INGEST_MODES = ("cluster-agent", "otlp")
SEVERITY = {
    logging.DEBUG: ("DEBUG", 5),
    logging.INFO: ("INFO", 9),
    logging.WARNING: ("WARN", 13),
    logging.ERROR: ("ERROR", 17),
    logging.CRITICAL: ("FATAL", 21),
}
MAX_VALUE = 8192
MASK = "***"
LOG_ATTRIBUTES = frozenset(
    {
        "logger",
        "request_id",
        "http.request.method",
        "http.route",
        "http.response.status_code",
        "duration_ms",
        "exception.type",
    }
)
SPAN_ATTRIBUTES = frozenset(
    {
        "http.method",
        "http.request.method",
        "http.route",
        "http.scheme",
        "url.scheme",
        "http.status_code",
        "http.response.status_code",
        "asgi.event.type",
        "error.type",
    }
)
EVENT_ATTRIBUTES = frozenset({"exception.type", "exception.escaped"})
TOKEN_PATTERNS = (
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)=[^\s&\"']+"),
)
SECRET_ENV = re.compile(r"(?i)(password|secret|token|key)")
# the only resource attributes: from the environment the factory sets, never
# OTEL_RESOURCE_ATTRIBUTES
RESOURCE_ENV = {
    "service.name": "OTEL_SERVICE_NAME",
    "service.version": "SERVICE_VERSION",
    "deployment.environment.name": "DEPLOYMENT_ENVIRONMENT",
    "agent_factory.factory.id": "AGENT_FACTORY_FACTORY_ID",
    "agent_factory.product.id": "AGENT_FACTORY_PRODUCT_ID",
}


class RedactionError(ValueError):
    """A value that can't be vetted: its record is dropped."""


def _secret_values(env: Mapping[str, str]) -> list[str]:
    """The app's own secret values: env vars named like one, and the database URL's password."""
    out = {v for k, v in env.items() if SECRET_ENV.search(k) and len(v) >= 6}
    if m := re.match(r"^[a-z+]+://[^:/@]+:([^@]+)@", env.get("DATABASE_URL", "")):
        out.add(m.group(1))
    return sorted(out, key=len, reverse=True)


SECRETS: list[str] = _secret_values(os.environ)


def redact_text(s: str) -> str:
    if len(s) > MAX_VALUE:
        raise RedactionError(f"value too long to vet ({len(s)} characters)")
    for v in SECRETS:
        s = s.replace(v, MASK)
    for pat in TOKEN_PATTERNS:
        s = pat.sub(MASK, s)
    return s


def redact_value(v: Any, key: str = "") -> Any:
    if isinstance(v, bool | int | float):
        return v
    if isinstance(v, str):
        return redact_text(v)
    if isinstance(v, list | tuple):
        if len(v) > 64 or any(isinstance(x, list | tuple | dict) for x in v):
            raise RedactionError(f"{key}: not vetted")
        return [redact_value(x, key) for x in v]
    raise RedactionError(f"{key}: a {type(v).__name__} value is not vetted")


def redact_attributes(attrs: Mapping[str, Any] | None, allowed: frozenset[str]) -> dict[str, Any]:
    """Keep declared keys and vet their values before either output."""
    return {
        k: redact_value(v, k) for k, v in (attrs or {}).items() if k in allowed and v is not None
    }


def resource_attributes(env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = os.environ if env is None else env
    out = {key: env[name] for key, name in RESOURCE_ENV.items() if env.get(name)}
    out.setdefault("service.name", "app")
    return {k: redact_text(v)[:200] for k, v in out.items()}


def _timestamp(created: float) -> str:
    return datetime.fromtimestamp(created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _severity(levelno: int) -> tuple[str, int]:
    best = max((lv for lv in SEVERITY if lv <= levelno), default=logging.DEBUG)
    return SEVERITY[best]


def contract_record(record: logging.LogRecord) -> dict[str, Any] | None:
    """The log contract record (built once per logging record), or None when it was dropped."""
    cached = getattr(record, "_contract", 0)
    if cached != 0:
        return cached
    try:
        text, number = _severity(record.levelno)
        attrs: dict[str, Any] = {"logger": record.name, "request_id": request_id.get()}
        attrs.update(getattr(record, "fields", {}) or {})
        if record.exc_info and record.exc_info[1] is not None:
            attrs["exception.type"] = type(record.exc_info[1]).__name__
        out: dict[str, Any] | None = {
            "timestamp": _timestamp(record.created),
            "severity_text": text,
            "severity_number": number,
            "body": redact_text(record.getMessage()),
        }
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            out["trace_id"] = f"{ctx.trace_id:032x}"
            out["span_id"] = f"{ctx.span_id:016x}"
            out["trace_flags"] = f"{int(ctx.trace_flags):02x}"
        out["resource"] = resource_attributes()
        out["attributes"] = redact_attributes(attrs, LOG_ATTRIBUTES)
    except Exception:  # noqa: BLE001 - fail closed: never the raw value
        REDACTION_FAILURES.labels("logs").inc()
        out = None
    record._contract = out  # type: ignore[attr-defined]
    return out


class JsonFormatter(logging.Formatter):
    """One log contract line per record on stdout."""

    def format(self, record: logging.LogRecord) -> str:
        out = contract_record(record)
        if out is None:
            text, number = _severity(record.levelno)
            out = {
                "timestamp": _timestamp(record.created),
                "severity_text": text,
                "severity_number": number,
                "body": "telemetry_redaction_failed",
                "resource": {"service.name": "app"},
                "attributes": {},
            }
        return json.dumps(out, separators=(",", ":"), default=str)


class OtlpLogBridge(logging.Handler):
    """The OpenTelemetry logs bridge: the same contract record, sent with an OTLP log exporter."""

    def __init__(self, exporter: Any = None) -> None:
        super().__init__()
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

        if exporter is None:
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

            exporter = OTLPLogExporter()
        self.provider = LoggerProvider(resource=Resource(resource_attributes()))
        self.provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        self._logger = self.provider.get_logger("app")

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("opentelemetry"):
            return
        out = contract_record(record)
        if out is None:
            return
        from opentelemetry._logs import SeverityNumber
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

        ctx = None
        if "trace_id" in out:
            sc = SpanContext(
                int(out["trace_id"], 16),
                int(out["span_id"], 16),
                False,
                TraceFlags(int(out["trace_flags"], 16)),
            )
            ctx = trace.set_span_in_context(NonRecordingSpan(sc))
        try:
            self._logger.emit(
                timestamp=int(record.created * 1e9),
                context=ctx,
                severity_text=out["severity_text"],
                severity_number=SeverityNumber(out["severity_number"]),
                body=out["body"],
                attributes=out["attributes"],
            )
        except Exception:  # noqa: BLE001
            LOG_EXPORT_FAILURES.inc()

    def flush(self) -> None:
        self.provider.force_flush()

    def close(self) -> None:
        self.provider.shutdown()
        super().close()


def ingest_mode(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    mode = (env.get("TELEMETRY_LOGS_INGEST") or "cluster-agent").strip()
    if mode not in INGEST_MODES:
        raise ValueError(f"TELEMETRY_LOGS_INGEST={mode} is not one of {', '.join(INGEST_MODES)}")
    return mode


def bridge_enabled(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    if ingest_mode(env) != "otlp":
        return False
    endpoint = env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    return bool(endpoint)


def configure_logging(level: str = "INFO", bridge: logging.Handler | None = None) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handlers: list[logging.Handler] = [handler]
    if bridge is None and bridge_enabled():
        bridge = OtlpLogBridge()
    if bridge is not None:
        handlers.append(bridge)
    root = logging.getLogger()
    root.handlers = handlers
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").disabled = True  # replaced by the request log below


def _clean_span(span: ReadableSpan) -> ReadableSpan:
    status = span.status
    if status.description:
        status = Status(status.status_code)
    return ReadableSpan(
        name=redact_text(span.name),
        context=span.context,
        parent=span.parent,
        resource=Resource(resource_attributes(), span.resource.schema_url),
        attributes=redact_attributes(span.attributes, SPAN_ATTRIBUTES),
        events=[
            Event(
                redact_text(e.name),
                redact_attributes(e.attributes, EVENT_ATTRIBUTES),
                timestamp=e.timestamp,
            )
            for e in span.events
        ],
        links=(),
        kind=span.kind,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class RedactingProcessor(SpanProcessor):
    """Vets each finished span before the batch holds it; a span it can't vet is not exported."""

    def __init__(self, inner: SpanProcessor) -> None:
        self.inner = inner

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        self.inner.on_start(span, parent_context=parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        try:
            clean = _clean_span(span)
        except Exception:  # noqa: BLE001 - fail closed
            REDACTION_FAILURES.labels("traces").inc()
            return
        self.inner.on_end(clean)

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


class RedactingSpanExporter(SpanExporter):
    """The last step before the wire: every span vetted again."""

    def __init__(self, inner: SpanExporter) -> None:
        self.inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        out = []
        for s in spans:
            try:
                out.append(_clean_span(s))
            except Exception:  # noqa: BLE001 - fail closed
                REDACTION_FAILURES.labels("traces").inc()
        return self.inner.export(out) if out else SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.inner.shutdown()


def tracing_provider(exporter: SpanExporter | None = None) -> tuple[TracerProvider, bool]:
    """Spans always (so logs carry trace ids); exported when an OTLP endpoint is configured."""
    provider = TracerProvider(resource=Resource(resource_attributes()))
    if exporter is None and os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter()
    if exporter is not None:
        provider.add_span_processor(
            RedactingProcessor(BatchSpanProcessor(RedactingSpanExporter(exporter)))
        )
    return provider, exporter is not None


def setup_tracing(app: FastAPI, service_name: str, exporter: SpanExporter | None = None) -> bool:
    """Instrument the app. True when spans are exported (an OTLP endpoint is configured)."""
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    os.environ.setdefault("OTEL_SERVICE_NAME", service_name)
    provider, exported = tracing_provider(exporter)
    propagate.set_global_textmap(TraceContextTextMapPropagator())  # trace context, never baggage
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)
    app.state.tracer_provider = provider  # flushed on shutdown, and by tests
    return exported


def instrument(app: FastAPI, service_name: str, exporter: SpanExporter | None = None) -> None:
    @app.middleware("http")
    async def observe(request: Request, call_next):  # type: ignore[no-untyped-def]
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex
        token = request_id.set(rid[:64])
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["x-request-id"] = rid[:64]
            return response
        finally:
            route = getattr(request.scope.get("route"), "path", "unmatched")
            elapsed = time.perf_counter() - start
            REQUESTS.labels(request.method, route, str(status)).inc()
            LATENCY.labels(request.method, route).observe(elapsed)
            DURATION.labels(
                method_attribute(request.method),
                request.url.scheme,
                str(status),
                ""
                if route == "unmatched"
                else route,  # the route template only; unset when unmatched
                str(status) if status >= 500 else "",
            ).observe(elapsed)
            fields = {  # the route template, never the raw path, its query string or headers
                "http.request.method": request.method,
                "http.route": route,
                "http.response.status_code": status,
                "duration_ms": round(elapsed * 1000, 1),
            }
            log.info("request", extra={"fields": fields})
            request_id.reset(token)

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    setup_tracing(app, service_name, exporter)
