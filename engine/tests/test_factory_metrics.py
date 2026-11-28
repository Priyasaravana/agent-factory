"""The factory's own metrics (telemetry plan §5, O2): `GET /api/metrics` in Prometheus text format,
checked by `promtool check metrics` when it is installed (CI installs it) and always by a strict
parse; bounded labels; signed-in callers only in gateway mode."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess

import pytest
from conftest import PRODUCT, wait_run
from prometheus_client.parser import text_string_to_metric_families
from test_api import _client

from agent_factory.models import ChangeStatus
from agent_factory.telemetry import METRICS
from agent_factory.telemetry.metrics import FactoryMetrics, label, model_label

MEMBER = {"X-Auth-User": "mia", "X-Auth-Role": "member"}


def _families(text: str) -> dict[str, object]:
    return {f.name: f for f in text_string_to_metric_families(text)}


def _promtool() -> str | None:
    return os.environ.get("PROMTOOL") or shutil.which("promtool")


def test_labels_are_bounded():
    assert label("implement", {"implement"}) == "implement"
    assert model_label("claude-sonnet-4-5") == "sonnet"
    assert label("arbitrary", {"implement"}) == model_label(None) == "other"
    metrics = FactoryMetrics()
    for i in range(1000):
        name = f"unlisted-name-{i}"
        metrics.agent_call({"role": name, "model": name, "usage": {name: {"input": 1}}, "ok": True})
        metrics.denied(name)
    samples = [sample for family in metrics.registry.collect() for sample in family.samples]
    for metric in (
        "agent_factory_agent_calls_total",
        "agent_factory_agent_tokens_total",
        "agent_factory_guardrail_denials_total",
    ):
        series = [sample for sample in samples if sample.name == metric]
        assert len(series) == 1 and series[0].value == 1000
    assert b"unlisted-name" not in metrics.exposition()


def test_the_exposition_has_every_family_from_the_start():
    text = FactoryMetrics().exposition().decode()
    fams = _families(text)
    for name in (
        "agent_factory_changes",
        "agent_factory_changes_waiting",
        "agent_factory_station_duration_seconds",
        "agent_factory_agent_calls",
        "agent_factory_agent_cost_usd",
        "agent_factory_agent_tokens",
        "agent_factory_gateway_spend_usd",
        "agent_factory_guardrail_denials",
        "telemetry_redaction_failures",
    ):
        assert name in fams, name
    # an alert on an increase works from zero: every signal's failure counter exists already
    assert 'telemetry_redaction_failures_total{signal="logs"} 0.0' in text
    assert 'telemetry_redaction_failures_total{signal="traces"} 0.0' in text


def test_counters_follow_agent_calls_stations_and_denials():
    m = FactoryMetrics()
    m.agent_call(
        {
            "role": "developer",
            "model": "sonnet",
            "ok": True,
            "cost_usd": 0.25,
            "usage": {"sonnet": {"input": 100, "output": 20, "cache_read": 0, "cache_write": 0}},
            "gateway": {"spend_usd": 0.3},
        }
    )
    m.agent_call({"role": "a role with spaces", "model": "sonnet", "ok": False, "cost_usd": 0})
    m.station("implement", "passed", 12.5)
    m.denied("developer")
    m.redaction_failed("logs")
    text = m.exposition().decode()
    assert 'agent_factory_agent_calls_total{model="sonnet",outcome="ok",role="developer"} 1.0' in text
    assert 'agent_factory_agent_calls_total{model="sonnet",outcome="failed",role="other"} 1.0' in text
    assert 'agent_factory_agent_tokens_total{model="sonnet",type="input"} 100.0' in text
    assert "agent_factory_gateway_spend_usd_total 0.3" in text
    assert 'agent_factory_station_duration_seconds_count{handler="implement",outcome="passed"} 1.0' in text
    assert 'agent_factory_guardrail_denials_total{role="developer"} 1.0' in text
    assert 'telemetry_redaction_failures_total{signal="logs"} 1.0' in text


async def test_metrics_over_http_pass_promtool(make_factory):
    f = make_factory()
    app, ctx, c = await _client(f)
    async with c:
        product = (await c.post("/api/products", json=PRODUCT.model_dump())).json()["product"]
        assert await wait_run(f, product["latest_change_id"]) == ChangeStatus.awaiting_feedback
        r = await c.get("/api/metrics")
    await ctx.__aexit__(None, None, None)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain; version=0.0.4")
    fams = _families(r.text)
    assert {"agent_factory_changes", "agent_factory_station_duration_seconds"} <= set(fams)
    for fam in fams.values():
        for sample in fam.samples:  # type: ignore[attr-defined]
            assert set(sample.labels) <= {
                "status",
                "reason",
                "handler",
                "outcome",
                "role",
                "model",
                "type",
                "signal",
                "le",
            }
    assert "agent_factory_station_duration_seconds_count" in r.text, "the change's stations were timed"
    tool = _promtool()
    if tool is None:
        pytest.skip("promtool not installed (CI installs it); the strict parse above passed")
    res = await asyncio.to_thread(
        subprocess.run, [tool, "check", "metrics"], input=r.content, capture_output=True, timeout=30
    )
    assert res.returncode == 0, res.stdout.decode() + res.stderr.decode()


async def test_metrics_need_a_signed_in_caller_through_the_gateway(make_factory):
    f = make_factory()
    f.settings.auth_mode = "gateway"
    app, ctx, c = await _client(f)
    async with c:
        assert (await c.get("/api/metrics")).status_code == 401
        assert (await c.get("/api/metrics", headers=MEMBER)).status_code == 200
        c.headers.pop("X-Gateway-Proof")
        assert (await c.get("/api/metrics", headers=MEMBER)).status_code == 401, "never without the proof"
    await ctx.__aexit__(None, None, None)


def test_the_process_registry_is_one_instance():
    from agent_factory.telemetry import metrics

    assert metrics.METRICS is METRICS
