import io
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jsonschema
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

from app import observability
from app.main import app
from app.observability import JsonFormatter, OtlpLogBridge, instrument, request_id, setup_tracing

SCHEMA = json.loads((Path(__file__).parents[1] / "telemetry" / "log-record.v1.json").read_text())
# token-shaped values are built at run time, so a secret scan of this repo never matches them
BEARER = "Bear" + "er plantedbearer0123456789"
# not named like a credential: CodeQL reads such names as real secrets (this one is planted)
PLANTED_SIGN_IN = "planted-" + "password-value"
QUERY = "planted-query-secret"
ENV_VALUE = "planted-env-resource-value"
EXC_SECRET = "sk" + "-plantedexceptionkey0123"


class FakeOtlp:
    """An OTLP/HTTP receiver that keeps every request body as it arrived."""

    def __init__(self) -> None:
        self.bodies: list[tuple[str, bytes]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("content-length") or 0)
                owner.bodies.append((self.path, self.rfile.read(n)))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def raw(self) -> bytes:
        return b"".join(b for _, b in self.bodies)

    def log_bodies(self) -> list[str]:
        out = []
        for path, body in self.bodies:
            if path.endswith("/v1/logs"):
                for rl in ExportLogsServiceRequest.FromString(body).resource_logs:
                    for sl in rl.scope_logs:
                        out.extend(r.body.string_value for r in sl.log_records)
        return out


@pytest.fixture
def otlp():
    fake = FakeOtlp()
    yield fake
    fake.close()


def _lines(buf: io.StringIO) -> list[dict]:
    return [json.loads(x) for x in buf.getvalue().splitlines()]


def _app(handlers: list[logging.Handler], exporter=None) -> FastAPI:
    a = FastAPI()
    logging.getLogger("app.http").handlers = handlers
    logging.getLogger("app.http").propagate = False

    @a.get("/items/{item_id}")
    def item(item_id: int) -> dict[str, int]:
        # a fixed field: the line is about trace context, and a path value in a log is log injection
        logging.getLogger("app.http").info("item read", extra={"fields": {"handler": "item"}})
        return {"id": item_id}

    @a.get("/boom")
    def boom() -> None:
        raise RuntimeError(f"failed with {EXC_SECRET}")

    instrument(a, "test-app", exporter)
    return a


def _stdout() -> tuple[io.StringIO, logging.Handler]:
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter())
    return buf, h


def test_metrics_count_requests_per_route() -> None:
    with TestClient(app) as client:
        client.get("/healthz")
        body = client.get("/metrics").text
    assert 'http_requests_total{method="GET",route="/healthz",status="200"}' in body
    assert 'telemetry_redaction_failures_total{signal="logs"}' in body
    assert (
        'http_server_request_duration_seconds_count{error_type="",http_request_method="GET",'
        'http_response_status_code="200",http_route="/healthz",url_scheme="http"}'
    ) in body


def test_request_duration_keeps_cardinality_bounded() -> None:
    """1,000 raw paths and an unknown method add no series beyond the route templates."""
    count = "http_server_request_duration_seconds_count{"
    with TestClient(app) as client:
        before = client.get("/metrics").text.count(count)
        for i in range(1000):
            client.get(f"/items/{i}")
        client.request("FOO", "/healthz")
        body = client.get("/metrics").text
    series = [
        line
        for line in body.splitlines()
        if line.startswith("http_server_request_duration_seconds_count{")
    ]
    assert len(series) <= before + 3, series
    assert not any("/items/1" in line for line in series), "never the raw path"
    assert any('http_request_method="_OTHER"' in line for line in series)
    for line in series:
        labels = {
            pair.split("=")[0] for pair in line[line.index("{") + 1 : line.index("}")].split(",")
        }
        assert labels == {
            "error_type",
            "http_request_method",
            "http_response_status_code",
            "http_route",
            "url_scheme",
        }


def test_request_id_is_echoed_or_generated() -> None:
    with TestClient(app) as client:
        assert (
            client.get("/healthz", headers={"x-request-id": "abc"}).headers["x-request-id"] == "abc"
        )
        assert len(client.get("/healthz").headers["x-request-id"]) == 32


def test_log_lines_pass_the_log_contract() -> None:
    token = request_id.set("rid-1")
    try:
        record = logging.LogRecord("app", logging.INFO, __file__, 1, "hello %s", ("x",), None)
        record.fields = {"http.route": "/items"}
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id.reset(token)
    jsonschema.validate(line, SCHEMA)
    assert line["body"] == "hello x" and line["severity_text"] == "INFO"
    assert line["attributes"]["request_id"] == "rid-1"
    assert line["attributes"]["http.route"] == "/items"


def test_a_line_written_inside_a_request_span_carries_its_trace_id() -> None:
    buf, h = _stdout()
    with TestClient(_app([h])) as client:
        client.get("/items/7", headers={"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"})
    lines = _lines(buf)
    for line in lines:
        jsonschema.validate(line, SCHEMA)
    read = next(x for x in lines if x["body"] == "item read")
    assert read["trace_id"] == "a" * 32 and len(read["span_id"]) == 16
    request = next(x for x in lines if x["body"] == "request")
    assert request["attributes"]["http.route"] == "/items/{item_id}"


def test_ingest_switch_defaults_to_the_cluster_agent() -> None:
    assert observability.ingest_mode({}) == "cluster-agent"
    assert not observability.bridge_enabled({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"})
    assert observability.bridge_enabled(
        {"TELEMETRY_LOGS_INGEST": "otlp", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"}
    )
    with pytest.raises(ValueError, match="not one of"):
        observability.ingest_mode({"TELEMETRY_LOGS_INGEST": "both"})


def test_with_otlp_each_line_reaches_the_receiver_exactly_once(otlp: FakeOtlp) -> None:
    buf, h = _stdout()
    bridge = OtlpLogBridge(OTLPLogExporter(endpoint=f"{otlp.url}/v1/logs"))
    with TestClient(_app([h, bridge])) as client:
        for i in range(3):
            client.get(f"/items/{i}")
    bridge.flush()
    bridge.close()
    bodies = otlp.log_bodies()
    assert sorted(bodies) == sorted(x["body"] for x in _lines(buf)), "each line once, and only once"
    assert bodies.count("item read") == 3 and bodies.count("request") == 3


def test_with_the_cluster_agent_nothing_is_bridged(monkeypatch, otlp: FakeOtlp) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", otlp.url)
    monkeypatch.delenv("TELEMETRY_LOGS_INGEST", raising=False)
    saved = logging.getLogger().handlers
    try:
        observability.configure_logging("INFO")
        handlers = logging.getLogger().handlers
        assert len(handlers) == 1 and not isinstance(handlers[0], OtlpLogBridge)
    finally:
        logging.getLogger().handlers = saved
    assert otlp.log_bodies() == []


def test_nothing_planted_reaches_stdout_or_the_wire(monkeypatch, otlp: FakeOtlp) -> None:
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", f"leak={ENV_VALUE}")
    monkeypatch.setattr(observability, "SECRETS", [PLANTED_SIGN_IN])
    buf, h = _stdout()
    bridge = OtlpLogBridge(OTLPLogExporter(endpoint=f"{otlp.url}/v1/logs"))
    spans = OTLPSpanExporter(endpoint=f"{otlp.url}/v1/traces")
    a = _app([h, bridge], exporter=spans)
    with TestClient(a, raise_server_exceptions=False) as client:
        client.get(
            f"/items/1?token={QUERY}",
            headers={
                "authorization": BEARER,
                "cookie": f"session={QUERY}",
                "baggage": f"user={ENV_VALUE}",
            },
        )
        client.get("/boom")
    logging.getLogger("app.http").info(
        "password is %s",
        PLANTED_SIGN_IN,
        extra={
            "fields": {
                PLANTED_SIGN_IN: "private key",
                "password": PLANTED_SIGN_IN,
                "logger": BEARER,
            }
        },
    )
    bridge.flush()
    bridge.close()
    a.state.tracer_provider.force_flush()
    out = otlp.raw() + buf.getvalue().encode()
    assert any(p.endswith("/v1/traces") for p, _ in otlp.bodies), "spans were exported"
    for planted in (
        BEARER,
        "plantedbearer0123456789",
        PLANTED_SIGN_IN,
        QUERY,
        ENV_VALUE,
        EXC_SECRET,
    ):
        assert planted.encode() not in out, f"{planted} leaked"


def test_a_record_that_cannot_be_vetted_is_dropped_and_counted(monkeypatch) -> None:
    def broken(s: str) -> str:
        raise observability.RedactionError("forced")

    monkeypatch.setattr(observability, "redact_text", broken)
    before = observability.REDACTION_FAILURES.labels("logs")._value.get()
    record = logging.LogRecord("app", logging.INFO, __file__, 1, f"x {PLANTED_SIGN_IN}", (), None)
    line = json.loads(JsonFormatter().format(record))
    assert line["body"] == "telemetry_redaction_failed" and line["attributes"] == {}
    assert PLANTED_SIGN_IN not in json.dumps(line)
    assert observability.REDACTION_FAILURES.labels("logs")._value.get() == before + 1


def test_tracing_exports_only_when_an_endpoint_is_configured(monkeypatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert setup_tracing(FastAPI(), "t") is False
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    assert setup_tracing(FastAPI(), "t") is True


def test_log_bridge_emit_failure_keeps_raw_record_off_stderr(otlp, monkeypatch, capsys):
    bridge = OtlpLogBridge(OTLPLogExporter(endpoint=f"{otlp.url}/v1/logs"))
    marker = "synthetic-private-export-marker"
    before = observability.LOG_EXPORT_FAILURES._value.get()

    def reject(**kwargs):
        raise RuntimeError(marker)

    try:
        monkeypatch.setattr(bridge._logger, "emit", reject)
        bridge.handle(
            logging.LogRecord("app", logging.INFO, __file__, 1, "private %s", (marker,), None)
        )
        bridge.flush()
        captured = capsys.readouterr()
        assert marker not in captured.out + captured.err
        assert not otlp.log_bodies()
        assert observability.LOG_EXPORT_FAILURES._value.get() == before + 1
    finally:
        bridge.close()
