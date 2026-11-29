"""The redaction boundary and the factory's traces (telemetry plan §2, §5, §7; O3).

The serialized OTLP payloads captured at the exporter boundary (a fake OTLP server) and the stdout
lines carry none of the planted values: a resolved secret, a virtual key, a bearer token, prompt
text, tool-result text, an exception whose message holds a secret, baggage holding a secret and an
environment value in a resource attribute. A forced redactor failure drops the record and counts it.
Undeclared attribute keys are absent. A change's spans share the trace id its evidence names."""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import PRODUCT, wait_run
from fake_otlp import FakeOtlp
from opentelemetry import baggage, context
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agent_factory import evidence, telemetry
from agent_factory.agents.runner import AgentResult
from agent_factory.engine import handoff
from agent_factory.models import Change, ChangeStatus, EventKind
from agent_factory.observe import AgentCall
from agent_factory.secret_refs import REDACTOR
from agent_factory.state.sqlite import SqliteStateStore
from agent_factory.telemetry import logs, redact, traces
from agent_factory.telemetry.metrics import METRICS

RESOLVED = "planted-resolved-secret-9f8e7d"
# token-shaped values are built at run time, so the repo's own secret scan never matches them
VIRTUAL_KEY = "sk" + "-litellm-plantedvirtualkey0123"  # never added to the redactor: caught by its pattern
BEARER = "Bear" + "er plantedbearertoken0123456789"
PROMPT = "PLANTED-PROMPT-TEXT-build-me-a-thing"
TOOL_RESULT = "PLANTED-TOOL-RESULT-contents"
EXC_SECRET = "planted-exception-secret-55aa"
BAGGAGE = "planted-baggage-secret-77bb"
ENV_VALUE = "planted-env-resource-value-33cc"
PLANTED = [RESOLVED, VIRTUAL_KEY, "plantedbearertoken0123456789", PROMPT, TOOL_RESULT, EXC_SECRET, BAGGAGE, ENV_VALUE]


def _failures(signal: str) -> float:
    return METRICS.redaction_failures.labels(signal)._value.get()  # type: ignore[attr-defined]


@pytest.fixture
def otlp(monkeypatch):
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", f"leak={ENV_VALUE},service.namespace={ENV_VALUE}")
    monkeypatch.setenv("OTEL_SERVICE_NAME", ENV_VALUE)
    REDACTOR.add(RESOLVED)
    REDACTOR.add(EXC_SECRET)
    with FakeOtlp() as fake:
        resource = {"service.name": "agent-factory", "agent_factory.factory.id": "ab" * 16}
        provider = traces.build_provider(resource, OTLPSpanExporter(endpoint=f"{fake.url}/v1/traces"))
        traces.install(provider)
        bridge = logs.OtlpBridge(OTLPLogExporter(endpoint=f"{fake.url}/v1/logs"), resource=resource)
        stdout = io.StringIO()
        out = logging.StreamHandler(stdout)
        out.setFormatter(logs.ContractFormatter())
        logger = logging.getLogger("agent_factory.test_redaction")
        logger.handlers, logger.propagate, logger.level = [out, bridge], False, logging.INFO

        def flush() -> tuple[bytes, str]:
            provider.force_flush()
            bridge.flush()
            return fake.raw(), stdout.getvalue()

        yield fake, logger, flush
        bridge.close()
        traces.shutdown()


async def _agent_call(tmp_path: Path) -> None:
    async def emit(kind, message, data):  # noqa: ANN001
        pass

    async def inner(kind, data):  # noqa: ANN001
        pass

    call = AgentCall(tmp_path, "build", "developer", "sonnet", emit)
    sink = call.wrap(inner)
    await sink("transcript", {"type": "text", "text": PROMPT})
    await sink("transcript", {"type": "tool_use", "id": "t1", "tool": "Bash", "input": f"echo {PROMPT} {RESOLVED}"})
    await sink("transcript", {"type": "tool_result", "id": "t1", "is_error": False, "content": TOOL_RESULT})
    await call.finish(AgentResult(ok=True, text=TOOL_RESULT, turns=2, cost_usd=0.01))


async def test_no_planted_value_reaches_the_wire_or_stdout(otlp, tmp_path):
    fake, logger, flush = otlp
    token = context.attach(baggage.set_baggage("user", BAGGAGE))
    try:
        with traces.tracer().start_as_current_span("change") as span:
            span.set_attribute("agent_factory.change.id", "c1")
            span.set_attribute("prompt", PROMPT)  # undeclared: dropped
            span.set_attribute("undeclared.key", "x")
            span.set_attribute("gen_ai.request.model", f"sonnet {VIRTUAL_KEY}")
            span.add_event("note", {"exception.message": BEARER, "undeclared": PROMPT})
            with traces.station_span("build", "build", 1):
                await _agent_call(tmp_path)
            try:
                raise RuntimeError(f"failed with {EXC_SECRET} and {BEARER}")
            except RuntimeError as exc:
                span.record_exception(exc)
                logger.exception("step failed for %s", RESOLVED)
            logger.info("with %s and %s", VIRTUAL_KEY, BEARER, extra={"attributes": {"prompt": PROMPT}})
    finally:
        context.detach(token)
    raw, stdout = flush()
    assert fake.spans(), "spans were exported"
    assert fake.log_records(), "log records were exported"
    for value in PLANTED:
        assert value.encode() not in raw, f"{value} reached the OTLP payload"
        assert value not in stdout, f"{value} reached stdout"
    assert b"undeclared.key" not in raw and b"prompt" not in raw
    for res in fake.resources():
        assert set(res) <= redact.RESOURCE_KEYS and res["service.name"] == "agent-factory"
    by_name = {s.name: s for s in fake.spans()}
    chain = [by_name[n] for n in ("change", "station build", "invoke_agent developer", "execute_tool Bash")]
    assert all(
        child.parent_span_id == parent.span_id and child.trace_id == parent.trace_id
        for parent, child in zip(chain, chain[1:], strict=False)
    )


async def test_a_redactor_failure_drops_the_record_and_counts_it(otlp, monkeypatch):
    fake, logger, flush = otlp
    real = redact.text

    def broken(s: str) -> str:
        if "FORCE-FAIL" in s:
            raise redact.RedactionError("forced")
        return real(s)

    monkeypatch.setattr(redact, "text", broken)
    logs_before, traces_before = _failures("logs"), _failures("traces")
    with traces.tracer().start_as_current_span("FORCE-FAIL span"):
        pass
    with traces.tracer().start_as_current_span("kept span"):
        pass
    logger.info("FORCE-FAIL line %s", RESOLVED)
    raw, stdout = flush()
    names = {s.name for s in fake.spans()}
    assert "kept span" in names and not any("FORCE-FAIL" in n for n in names)
    bodies = [r.body.string_value for r in fake.log_records()]
    assert not any("FORCE-FAIL" in b for b in bodies), "a dropped log line is never sent"
    line = [json.loads(x) for x in stdout.splitlines()][-1]
    assert line["body"] == "telemetry_redaction_failed" and line["attributes"] == {}
    assert RESOLVED not in stdout and b"FORCE-FAIL" not in raw
    assert _failures("logs") == logs_before + 1 and _failures("traces") >= traces_before + 1


@pytest.mark.parametrize("bad", [object(), {"nested": "dict"}, "x" * (redact.MAX_VALUE + 1), [["nested"]]])
def test_values_it_cannot_vet_raise(bad):
    with pytest.raises(redact.RedactionError):
        redact.value(bad, "k")


def test_url_attributes_lose_their_query_string():
    assert redact.value("/items?token=abc#frag", "url.path") == "/items"
    assert redact.text("x?password=hunter2&y=1") == f"x?{redact.MASK}&y=1"


def test_only_trace_context_is_propagated():
    from opentelemetry import propagate

    traces.install(traces.build_provider({"service.name": "agent-factory"}))
    try:
        assert propagate.get_global_textmap().fields == {"traceparent", "tracestate"}
    finally:
        traces.shutdown()


# ---------------------------------------------------------------- the change's trace --
def test_a_change_trace_id_is_stable_and_never_zero():
    a = traces.trace_id_for("f" * 32, "c1")
    assert a == traces.trace_id_for("f" * 32, "c1") != traces.trace_id_for("e" * 32, "c1")
    assert 0 < a < 2**128 and len(traces.hex_trace_id(a)) == 32


async def test_a_change_is_one_trace_and_its_evidence_names_it(make_factory):
    mem = InMemorySpanExporter()
    provider = traces.build_provider({"service.name": "agent-factory"})
    provider.add_span_processor(traces.RedactingProcessor(SimpleSpanProcessor(mem)))
    traces.install(provider)
    try:
        f = make_factory()
        change = f.manager.start_change(f.manager.create_product(PRODUCT))
        assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback
        spans = mem.get_finished_spans()
    finally:
        traces.shutdown()
    fid = telemetry.factory_id(f.store)
    expected = traces.trace_id_for(fid, change.id)
    stray = [(s.name, s.parent) for s in spans if s.context.trace_id != expected]
    assert spans and not stray, stray
    by_id = {s.context.span_id: s for s in spans}
    root = [s for s in spans if s.name == "change"]
    assert len(root) == 1 and root[0].parent is None
    stations = [s for s in spans if s.name.startswith("station ")]
    assert stations and all(by_id[s.parent.span_id].name == "change attempt" for s in stations)
    assert [s for s in spans if s.parent is None] == root
    assert all(
        s.parent.span_id == root[0].context.span_id for s in spans if s.name in {"change attempt", "retro", "suggest"}
    )
    agents = [s for s in spans if s.name.startswith("invoke_agent ")]
    # station agents under their station; the engine's own (retro, next features) under their own root
    assert agents and all(by_id[a.parent.span_id].name.startswith(("station ", "retro", "suggest")) for a in agents)
    assert all(a.attributes["gen_ai.operation.name"] == "invoke_agent" for a in agents)
    for s in spans:
        assert set(s.attributes) <= redact.SPAN_ATTRIBUTES
    seal = evidence.latest_seal(f.store, change.id)
    folder = f.manager.ws.data_dir / "artifacts" / change.id
    manifest = json.loads((folder / "manifest.json").read_text())
    assert seal and manifest["telemetry"] == {"trace_id": traces.hex_trace_id(expected)}
    verification = evidence.verify_seal(f.manager.ws.data_dir, change.id, seal)
    assert verification.intact and verification.signed, "the trace id is covered by the signed seal"


def test_the_factory_id_is_made_once(make_factory):
    f = make_factory()
    a = telemetry.factory_id(f.store)
    assert len(a) == 32 and int(a, 16) >= 0 and telemetry.factory_id(f.store) == a


def test_resumed_trace_keeps_parent_after_provider_restart(tmp_path):
    path = tmp_path / "trace-state.db"
    now = datetime.now(UTC)
    change = Change(
        id="c1",
        product_id="p1",
        iteration=1,
        status=ChangeStatus.awaiting_approval,
        created_at=now,
        updated_at=now,
    )
    # A stopped attempt releases its tracer provider. The next one reads the root from state.
    spans = []
    store = SqliteStateStore(path)
    expected = telemetry.factory_id(store)
    traces.install(traces.build_provider({"service.name": "agent-factory"}), persist_roots=False)
    try:
        with traces.change_span(store, expected, change) as span:
            assert span.get_span_context().trace_id == traces.trace_id_for(expected, change.id)
    finally:
        traces.shutdown()

    for role in ("change attempt", "change attempt", "retro"):
        store = SqliteStateStore(path)
        assert telemetry.factory_id(store) == expected
        mem = InMemorySpanExporter()
        provider = traces.build_provider({"service.name": "agent-factory"})
        provider.add_span_processor(traces.RedactingProcessor(SimpleSpanProcessor(mem)))
        traces.install(provider)
        try:
            with traces.change_span(store, expected, change, role) as span:
                assert span.get_span_context().trace_id == traces.trace_id_for(expected, change.id)
        finally:
            spans.extend(mem.get_finished_spans())
            traces.shutdown()
    roots = [s for s in spans if s.parent is None]
    assert len(roots) == 1
    assert [s.name for s in spans if s.parent] == ["change attempt", "change attempt", "retro"]
    assert all(s.parent.span_id == roots[0].context.span_id for s in spans if s.parent)


async def test_invalid_station_artifact_counts_as_failure(make_factory, monkeypatch):
    f = make_factory()
    mem = InMemorySpanExporter()
    provider = traces.build_provider({"service.name": "agent-factory"})
    provider.add_span_processor(traces.RedactingProcessor(SimpleSpanProcessor(mem)))
    traces.install(provider)
    real = handoff.record_gives

    async def reject_requirements(ctx, summary):
        if ctx.station_id == "requirements":
            return ["invalid test artifact"]
        return await real(ctx, summary)

    monkeypatch.setattr(handoff, "record_gives", reject_requirements)
    failed = METRICS.station_seconds.labels("requirements", "failed")
    before = next(s.value for s in failed.collect()[0].samples if s.name.endswith("_count"))
    try:
        change = f.manager.start_change(f.manager.create_product(PRODUCT))
        await wait_run(f, change.id)
        spans = mem.get_finished_spans()
    finally:
        traces.shutdown()
    assert any(
        e.kind == EventKind.station_finished and e.station == "requirements" and e.data["outcome"] == "failed"
        for e in f.store.list_events(change.id)
    )
    assert any(s.name == "station requirements" and s.attributes["agent_factory.outcome"] == "failed" for s in spans)
    assert next(s.value for s in failed.collect()[0].samples if s.name.endswith("_count")) == before + 1
