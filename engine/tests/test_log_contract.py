"""The log contract (telemetry plan §1, O1/O2): one JSON schema, the factory's lines on it, the packs'
copies identical, trace context on every line written inside a span, and exactly one ingestion path."""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path

import jsonschema
import pytest
from fake_otlp import FakeOtlp
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.sdk.trace import TracerProvider

from agent_factory.telemetry import logs, redact

REPO = Path(__file__).resolve().parents[2]
SCHEMA = json.loads(logs.SCHEMA_PATH.read_text())
FID = "0123456789abcdef0123456789abcdef"


def _validate(line: dict) -> None:
    jsonschema.Draft202012Validator(SCHEMA).validate(line)


@pytest.fixture
def capture():
    """A logger that writes contract lines into a buffer; returns (logger, lines())."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logs.ContractFormatter())
    logger = logging.getLogger("agent_factory.test_contract")
    logger.handlers, logger.propagate, logger.level = [handler], False, logging.DEBUG
    saved = dict(logs.RESOURCE)
    logs.RESOURCE.update({"service.name": "agent-factory", "service.version": "0.1.0", "agent_factory.factory.id": FID})
    yield logger, lambda: [json.loads(x) for x in buf.getvalue().splitlines()]
    logs.RESOURCE.clear()
    logs.RESOURCE.update(saved)


def test_the_schema_is_a_valid_json_schema():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


@pytest.mark.parametrize("pack", ["fastapi-service", "nextjs-web"])
def test_every_pack_ships_the_same_contract(pack):
    copy = REPO / "packs" / pack / "template" / "telemetry" / "log-record.v1.json"
    assert copy.read_bytes() == logs.SCHEMA_PATH.read_bytes(), f"{copy} drifted from the engine's schema"


def test_the_factory_lines_pass_the_schema(capture):
    logger, lines = capture
    logger.debug("debug %s", "x")
    logger.info("a change started", extra={"attributes": {"agent_factory.change.id": "c1"}})
    logger.warning("warned")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logger.exception("failed")
    logger.critical("fatal")
    out = lines()
    for line in out:
        _validate(line)
    assert [x["severity_text"] for x in out] == ["DEBUG", "INFO", "WARN", "ERROR", "FATAL"]
    assert [x["severity_number"] for x in out] == [5, 9, 13, 17, 21]
    assert out[1]["attributes"]["agent_factory.change.id"] == "c1"
    assert (
        out[3]["attributes"]["exception.type"] == "RuntimeError" and "boom" in out[3]["attributes"]["exception.message"]
    )
    assert out[0]["resource"] == {
        "service.name": "agent-factory",
        "service.version": "0.1.0",
        "agent_factory.factory.id": FID,
    }
    assert out[0]["timestamp"].endswith("Z")


def test_a_line_inside_a_span_carries_its_trace(capture):
    logger, lines = capture
    tracer = TracerProvider().get_tracer("t")
    logger.info("outside")
    with tracer.start_as_current_span("request") as span:
        logger.info("inside")
        ctx = span.get_span_context()
    outside, inside = lines()
    assert "trace_id" not in outside
    assert inside["trace_id"] == f"{ctx.trace_id:032x}" and inside["span_id"] == f"{ctx.span_id:016x}"
    assert int(inside["trace_flags"], 16) & 1, "sampled"
    _validate(inside)


def test_undeclared_attributes_are_dropped(capture):
    logger, lines = capture
    logger.info("x", extra={"attributes": {"prompt": "do the thing", "agent_factory.station.id": "build"}})
    (line,) = lines()
    assert line["attributes"].get("agent_factory.station.id") == "build" and "prompt" not in line["attributes"]


def test_the_access_log_keeps_the_path_without_query_or_client(capture):
    logger, lines = capture
    access = logging.getLogger("uvicorn.access")
    access.handlers, access.propagate, level = logger.handlers, False, access.level
    access.setLevel(logging.INFO)
    try:
        access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.9:5555", "GET", "/api/changes?token=abc123secret", "1.1", 200)
    finally:
        access.handlers, access.propagate = [], True
        access.setLevel(level)
    (line,) = lines()
    _validate(line)
    assert line["body"] == "request"
    assert line["attributes"]["url.path"] == "/api/changes" and line["attributes"]["http.response.status_code"] == 200
    assert "10.0.0.9" not in json.dumps(line) and "abc123secret" not in json.dumps(line)


# ------------------------------------------------------------ one ingestion path --
def test_ingest_defaults_to_the_cluster_agent_and_refuses_unknown_modes():
    assert logs.ingest_mode({}) == "cluster-agent"
    assert logs.ingest_mode({"AGENT_FACTORY_LOGS_INGEST": "otlp"}) == "otlp"
    with pytest.raises(ValueError, match="not one of"):
        logs.ingest_mode({"AGENT_FACTORY_LOGS_INGEST": "both"})


@pytest.mark.parametrize(
    ("env", "on"),
    [
        ({}, False),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"}, False),  # cluster-agent: stdout only
        ({"AGENT_FACTORY_LOGS_INGEST": "otlp"}, False),  # nowhere to send
        ({"AGENT_FACTORY_LOGS_INGEST": "otlp", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"}, True),
        ({"AGENT_FACTORY_LOGS_INGEST": "otlp", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://c:4318/v1/logs"}, True),
        (
            {
                "AGENT_FACTORY_LOGS_INGEST": "otlp",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c",
                "OTEL_LOGS_EXPORTER": "none",
            },
            False,
        ),
    ],
)
def test_the_bridge_is_on_only_with_otlp_and_an_endpoint(env, on):
    assert logs.bridge_enabled(env) is on


def _bridged(otlp: FakeOtlp, stdout: io.StringIO) -> tuple[logging.Logger, logs.OtlpBridge]:
    bridge = logs.OtlpBridge(
        OTLPLogExporter(endpoint=f"{otlp.url}/v1/logs"), resource={"service.name": "agent-factory"}
    )
    out = logging.StreamHandler(stdout)
    out.setFormatter(logs.ContractFormatter())
    logger = logging.getLogger("agent_factory.test_bridge")
    logger.handlers, logger.propagate, logger.level = [out, bridge], False, logging.INFO
    return logger, bridge


def test_with_otlp_each_line_reaches_the_receiver_exactly_once():
    stdout = io.StringIO()
    with FakeOtlp() as otlp:
        logger, bridge = _bridged(otlp, stdout)
        tracer = TracerProvider().get_tracer("t")
        with tracer.start_as_current_span("request") as span:
            for i in range(5):
                logger.info("line %d", i)
            trace_id = span.get_span_context().trace_id
        bridge.flush()
        records = otlp.log_records()
        bridge.close()
    bodies = sorted(r.body.string_value for r in records)
    assert bodies == [f"line {i}" for i in range(5)], "each line exactly once"
    assert all(r.trace_id == trace_id.to_bytes(16, "big") for r in records)
    assert len(stdout.getvalue().splitlines()) == 5, "stdout keeps every line too"


def test_with_the_cluster_agent_nothing_is_bridged_and_stdout_keeps_trace_ids(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("AGENT_FACTORY_LOGS_INGEST", "cluster-agent")
    stdout = io.StringIO()
    saved = logging.getLogger().handlers
    try:
        handlers = logs.configure("INFO", stream=stdout)
        assert len(handlers) == 1 and not isinstance(handlers[0], logs.OtlpBridge)
        with TracerProvider().get_tracer("t").start_as_current_span("request"):
            logging.getLogger("agent_factory.x").info("hello")
    finally:
        logging.getLogger().handlers = saved
    line = json.loads(stdout.getvalue().splitlines()[-1])
    assert line["body"] == "hello" and len(line["trace_id"]) == 32
    _validate(line)


def test_the_redaction_boundary_runs_before_both_outputs():
    stdout = io.StringIO()
    from agent_factory.secret_refs import REDACTOR

    REDACTOR.add("planted-resolved-secret-1")
    with FakeOtlp() as otlp:
        logger, bridge = _bridged(otlp, stdout)
        logger.info("token planted-resolved-secret-1 and " + "Bear" + "er abcdefghijklmnopqrstu")
        bridge.flush()
        raw = otlp.raw()
        bridge.close()
    for out in (raw, stdout.getvalue().encode()):
        assert b"planted-resolved-secret-1" not in out and b"abcdefghijklmnopqrstu" not in out
        assert redact.MASK.encode() in out


def test_sdk_emit_failure_never_writes_the_original_record(monkeypatch, capsys):
    with FakeOtlp() as otlp:
        _assert_safe_emit_failure(otlp, monkeypatch, capsys)


def _assert_safe_emit_failure(otlp, monkeypatch, capsys):
    bridge = logs.OtlpBridge(OTLPLogExporter(endpoint=f"{otlp.url}/v1/logs"))
    marker = "synthetic-export-private-marker"
    before = logs.METRICS.log_export_failures._value.get()

    def reject(**kwargs):
        raise RuntimeError(marker)

    try:
        monkeypatch.setattr(bridge._logger, "emit", reject)
        record = logging.LogRecord("app", logging.INFO, __file__, 1, "private %s", (marker,), None)
        bridge.handle(record)
        bridge.flush()
        captured = capsys.readouterr()
        assert marker not in captured.out + captured.err
        assert not otlp.log_records()
        assert logs.METRICS.log_export_failures._value.get() == before + 1
    finally:
        bridge.close()


async def test_lifespan_starts_the_bridge_with_the_persisted_factory_resource(make_factory, monkeypatch):
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

    from agent_factory import telemetry
    from agent_factory.app_factory import create_app

    factory = make_factory()
    fid = telemetry.factory_id(factory.store)
    with FakeOtlp() as receiver:
        monkeypatch.setenv("AGENT_FACTORY_LOGS_INGEST", "otlp")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", receiver.url)
        for _ in range(2):
            app = create_app(factory)
            with monkeypatch.context() as env:
                root = logging.getLogger()
                env.setattr(root, "handlers", list(root.handlers))
                env.setattr(root, "level", logging.INFO)
                async with app.router.lifespan_context(app):
                    logging.getLogger("agent_factory.test_startup").info("factory identity check")
                assert not any(isinstance(h, logs.OtlpBridge) for h in root.handlers)
        payloads = [
            item
            for path, body in receiver.bodies
            if path == "/v1/logs"
            for item in ExportLogsServiceRequest.FromString(body).resource_logs
        ]
        assert len(payloads) >= 2
        for item in payloads:
            attrs = {attr.key: attr.value.string_value for attr in item.resource.attributes}
            assert attrs["agent_factory.factory.id"] == fid
            assert attrs["service.name"] == "agent-factory"
            assert attrs["service.version"]
        assert sum(r.body.string_value == "factory identity check" for r in receiver.log_records()) == 2
