"""The factory's logs on the log contract (telemetry plan §1, O1/O2).

Every line is one JSON object on the OpenTelemetry log data model, version 1 of
`schemas/telemetry/log-record.v1.json`: `timestamp`, `severity_text`, `severity_number`, `body`,
the current span's `trace_id` / `span_id` / `trace_flags`, `resource` and `attributes`.

Two outputs, one ingestion path (`AGENT_FACTORY_LOGS_INGEST`):
- stdout, always, so `docker compose logs` works;
- OTLP through the logs bridge only with `otlp` and an endpoint. With `cluster-agent` (the default)
  the bridge is off, so a node log agent collecting stdout never sees a record twice.

Both outputs take the same record, built once and redacted once (`redact`): a record whose
redaction fails becomes a minimal `telemetry_redaction_failed` line with no payload, is never sent
to OTLP, and is counted on `telemetry_redaction_failures_total`.

Extra attributes come only through `extra={"attributes": {...}}` with keys in `LOG_ATTRIBUTES`.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import traceback
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry import trace

from agent_factory.telemetry import redact
from agent_factory.telemetry.metrics import METRICS

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas" / "telemetry" / "log-record.v1.json"
INGEST_MODES = ("cluster-agent", "otlp")
SEVERITY = {  # logging level → OpenTelemetry severity (text, number)
    logging.DEBUG: ("DEBUG", 5),
    logging.INFO: ("INFO", 9),
    logging.WARNING: ("WARN", 13),
    logging.ERROR: ("ERROR", 17),
    logging.CRITICAL: ("FATAL", 21),
}
STACK_CHARS = 4000  # the tail of a stack trace that is kept (and vetted)

# what every record says about where it came from: set once at start (and the factory id when known)
RESOURCE: MutableMapping[str, str] = {"service.name": "agent-factory"}


def severity(levelno: int) -> tuple[str, int]:
    if levelno in SEVERITY:
        return SEVERITY[levelno]
    best = max((lv for lv in SEVERITY if lv <= levelno), default=logging.DEBUG)
    return SEVERITY[best]


def timestamp(created: float) -> str:
    return datetime.fromtimestamp(created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _access_attributes(record: logging.LogRecord) -> dict[str, Any]:
    """uvicorn's access log: method, path without the query string, status (never the client address)."""
    args = record.args if isinstance(record.args, tuple) else ()
    if len(args) >= 5:
        _, method, path, _, status = args[:5]
        try:
            code = int(str(status))
        except ValueError:
            return {"http.request.method": str(method), "url.path": str(path)}
        return {"http.request.method": str(method), "url.path": str(path), "http.response.status_code": code}
    return {}


def build(record: logging.LogRecord, resource: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The contract record for one logging record, redacted. Raises RedactionError."""
    text, number = severity(record.levelno)
    if record.name == "uvicorn.access":
        body, attrs = "request", _access_attributes(record)
    else:
        body = record.getMessage()
        attrs = dict(getattr(record, "attributes", None) or {})
    attrs.update({"logger": record.name, "code.function.name": record.funcName, "code.line.number": record.lineno})
    if record.exc_info and record.exc_info[1] is not None:
        exc = record.exc_info[1]
        attrs["exception.type"] = type(exc).__name__
        attrs["exception.message"] = str(exc)[:2000]
        attrs["exception.stacktrace"] = "".join(traceback.format_exception(*record.exc_info))[-STACK_CHARS:]
    out: dict[str, Any] = {
        "timestamp": timestamp(record.created),
        "severity_text": text,
        "severity_number": number,
        "body": redact.text(body),
    }
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        out["trace_id"] = f"{ctx.trace_id:032x}"
        out["span_id"] = f"{ctx.span_id:016x}"
        out["trace_flags"] = f"{int(ctx.trace_flags):02x}"
    out["resource"] = redact.resource(RESOURCE if resource is None else resource)
    out["attributes"] = redact.attributes(attrs, redact.LOG_ATTRIBUTES)
    return out


def failed_line(record: logging.LogRecord) -> dict[str, Any]:
    """What is written instead of a record that couldn't be vetted: no payload at all."""
    text, number = severity(record.levelno)
    return {
        "timestamp": timestamp(record.created),
        "severity_text": text,
        "severity_number": number,
        "body": "telemetry_redaction_failed",
        "resource": {"service.name": str(RESOURCE.get("service.name", "agent-factory"))[:200]},
        "attributes": {},
    }


def contract_record(record: logging.LogRecord) -> dict[str, Any] | None:
    """The record both outputs use (built once per logging record), or None when it was dropped."""
    cached: dict[str, Any] | None | int = getattr(record, "_contract", 0)
    if not isinstance(cached, int):
        return cached
    try:
        out: dict[str, Any] | None = build(record)
    except Exception:  # noqa: BLE001 - fail closed: never the raw value
        METRICS.redaction_failed("logs")
        out = None
    record._contract = out  # type: ignore[attr-defined]
    return out


class ContractFormatter(logging.Formatter):
    """One contract line per record on stdout."""

    def format(self, record: logging.LogRecord) -> str:
        out = contract_record(record)
        return json.dumps(out if out is not None else failed_line(record), separators=(",", ":"), default=str)


class OtlpBridge(logging.Handler):
    """The OpenTelemetry logs bridge: the same contract record, emitted through an OTLP log exporter."""

    def __init__(self, exporter: Any = None, resource: Mapping[str, Any] | None = None) -> None:
        super().__init__()
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import Resource

        from agent_factory.telemetry.traces import SEMCONV_SCHEMA

        if exporter is None:
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

            exporter = OTLPLogExporter()
        self.provider = LoggerProvider(
            resource=Resource(redact.resource(RESOURCE if resource is None else resource), SEMCONV_SCHEMA)
        )
        self.provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        self._logger = self.provider.get_logger("agent_factory", schema_url=SEMCONV_SCHEMA)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("opentelemetry"):
            return  # the exporter's own complaints never loop back into it
        out = contract_record(record)
        if out is None:
            return  # dropped: counted already, never sent
        from opentelemetry._logs import SeverityNumber
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

        ctx = None
        if "trace_id" in out:
            sc = SpanContext(
                int(out["trace_id"], 16), int(out["span_id"], 16), False, TraceFlags(int(out["trace_flags"], 16))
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
        except Exception:  # noqa: BLE001 - a broken exporter never breaks logging
            self.handleError(record)

    def flush(self) -> None:
        self.provider.force_flush()

    def close(self) -> None:
        self.provider.shutdown()
        super().close()


def ingest_mode(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    mode = (env.get("AGENT_FACTORY_LOGS_INGEST") or "cluster-agent").strip()
    if mode not in INGEST_MODES:
        raise ValueError(f"AGENT_FACTORY_LOGS_INGEST={mode} is not one of {', '.join(INGEST_MODES)}")
    return mode


def bridge_enabled(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    if ingest_mode(env) != "otlp" or (env.get("OTEL_LOGS_EXPORTER") or "otlp").strip().lower() == "none":
        return False
    return bool(env.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_ENDPOINT"))


def configure(level: str = "INFO", stream: Any = None, bridge: logging.Handler | None = None) -> list[logging.Handler]:
    """Route every logger in the process (uvicorn's included) to the contract outputs."""
    out = logging.StreamHandler(stream or sys.stdout)
    out.setFormatter(ContractFormatter())
    handlers: list[logging.Handler] = [out]
    if bridge is None and bridge_enabled():
        bridge = OtlpBridge()
    if bridge is not None:
        handlers.append(bridge)
    root = logging.getLogger()
    root.handlers = handlers
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    return handlers
