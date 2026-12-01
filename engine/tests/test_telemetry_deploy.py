"""Telemetry O4 at deploy time: refused before anything is installed, credentials only through the environment,
the engine's objects applied with the release, read back by owner and proved live."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_factory.config import TelemetryConfig
from agent_factory.engine.stations import Stop
from agent_factory.executor import FakeExecutor
from agent_factory.failures import FailureClass
from agent_factory.models import TelemetryEgress, TelemetrySettings
from agent_factory.providers.base import StepResult
from agent_factory.telemetry import deploy, egress

IMAGE = "otel/opentelemetry-collector-contrib:0.120.0@sha256:" + "b" * 64
PROBE = "busybox:1.37.0@sha256:" + "c" * 64
NS = "app-kudos"


class Store:
    def __init__(self) -> None:
        self.meta: dict[str, str] = {}

    def get_meta(self, k):
        return self.meta.get(k)

    def set_meta(self, k, v):
        self.meta[k] = v


def ctx(t: TelemetrySettings | None, tmp_path, *, collector_image=IMAGE, probe_image=PROBE, secret="tok-123"):
    events: list = []

    async def emit(kind, message, data=None):
        events.append((kind, message, data))

    return SimpleNamespace(
        settings=SimpleNamespace(factory_mode="live", factory_home=str(tmp_path)),
        store=Store(),
        product=SimpleNamespace(id="prod-1", slug="kudos", telemetry=t),
        release_name="kudos",
        cfg=SimpleNamespace(telemetry=TelemetryConfig(collector_image=collector_image, probe_image=probe_image)),
        blueprint=SimpleNamespace(operate=None),
        providers=SimpleNamespace(environment="pilot"),
        secret=lambda ref, purpose, cap: secret,
        change=SimpleNamespace(id="chg-1"),
        ws=SimpleNamespace(data_dir=tmp_path),
        emit=emit,
        events=events,
        stop=None,
    )


def runner(ex: FakeExecutor):
    async def run(cmd: str, timeout: float):
        return await ex.run(cmd, timeout=timeout)

    return run


CIDR = TelemetrySettings(
    mode="bundled",
    endpoint="https://otlp.example.net",
    credentials_ref="env://OTLP_TOKEN",
    egress=TelemetryEgress(enforcement="cidr", cidrs=["203.0.113.0/24"]),
)


async def test_no_mechanism_is_refused_before_anything_is_installed(tmp_path):
    t = CIDR.model_copy(update={"egress": TelemetryEgress()})
    got = await deploy.prepare(ctx(t, tmp_path), "kubectl", "helm", NS, runner(FakeExecutor()))
    assert isinstance(got, StepResult) and not got.ok and "enforcement mechanism" in got.detail


async def test_bundled_without_a_pinned_collector_image_is_refused(tmp_path):
    got = await deploy.prepare(ctx(CIDR, tmp_path, collector_image=None), "kubectl", "helm", NS, runner(FakeExecutor()))
    assert isinstance(got, StepResult) and "pinned" in got.summary


async def test_existing_mode_never_puts_a_token_in_the_apps_environment(tmp_path):
    t = CIDR.model_copy(update={"mode": "existing"})
    got = await deploy.prepare(ctx(t, tmp_path), "kubectl", "helm", NS, runner(FakeExecutor()))
    assert isinstance(got, StepResult) and "existing mode" in got.summary


async def test_bundled_applies_egress_the_secret_and_the_collector_and_the_token_stays_in_env(tmp_path):
    c = ctx(CIDR, tmp_path)
    got = await deploy.prepare(c, "kubectl", "helm", NS, runner(FakeExecutor()))
    assert isinstance(got, deploy.Prepared)
    script = "; ".join(got.steps)
    assert "tok-123" not in script, "never on a command line"
    assert got.env == {deploy.TOKEN_ENV: "tok-123"}
    assert "kubectl apply -f -" in got.steps[0] and egress.TELEMETRY_POLICY in got.steps[0]
    assert "create secret generic agent-factory-telemetry-credentials" in script
    assert "helm upgrade --install kudos-telemetry" in script and "cluster/charts/telemetry-collector" in script
    assert any(s.startswith("env.OTEL_EXPORTER_OTLP_ENDPOINT=") for s in got.sets)
    attrs = next(s for s in got.sets if s.startswith("env.OTEL_RESOURCE_ATTRIBUTES="))
    assert "\\," in attrs, "commas escaped for --set-string"


async def test_turning_it_off_removes_only_this_factorys_objects(tmp_path):
    c = ctx(None, tmp_path)
    got = await deploy.prepare(c, "kubectl", "helm", NS, runner(FakeExecutor()))
    assert isinstance(got, deploy.Prepared) and not got.active
    fid = c.store.meta["factory_id"]
    assert f"agent-factory.io/factory-id={fid}" in got.steps[0] and "-l " in got.steps[0]
    assert "helm uninstall kudos-telemetry" in got.steps[1]


def _clean_cluster(ex: FakeExecutor, docs: list[dict]) -> None:
    ex.scan_outputs["get networkpolicies"] = json.dumps({"items": docs})
    ex.scan_outputs["get namespace"] = json.dumps({"metadata": {"labels": {"kubernetes.io/metadata.name": NS}}})


@pytest.fixture
def prepared_cidr(tmp_path):
    async def make():
        c = ctx(CIDR, tmp_path)
        p = await deploy.prepare(c, "kubectl", "helm", NS, runner(FakeExecutor()))
        assert isinstance(p, deploy.Prepared)
        return c, p

    return make


async def test_a_proved_deploy_records_the_enforcement_evidence(prepared_cidr, tmp_path):
    c, p = await prepared_cidr()
    ex = FakeExecutor()
    _clean_cluster(ex, p.docs)
    checks = egress.cases(CIDR, p.plan)
    ex.scan_outputs["logs pod/"] = "\n".join(
        f"CASE {i} {'connected' if k.must == 'connect' else 'refused'}" for i, k in enumerate(checks)
    )
    assert await deploy.check(c, "kubectl", NS, runner(ex), p) is None
    evidence = json.loads((tmp_path / "artifacts" / "chg-1" / "telemetry-egress.json").read_text())
    assert evidence["enforcement"]["ok"] and evidence["tier"] == "preview"
    assert any("delete pod af-egress-probe-" in x for x in ex.calls), "the probe is always removed"


async def test_a_leaking_cluster_fails_the_deploy(prepared_cidr):
    c, p = await prepared_cidr()
    ex = FakeExecutor()
    _clean_cluster(ex, p.docs)
    ex.scan_outputs["logs pod/"] = "\n".join(f"CASE {i} connected" for i in range(8))
    got = await deploy.check(c, "kubectl", NS, runner(ex), p)
    assert got is not None and "not enforced" in got.summary and "metadata" in got.detail


async def test_a_foreign_policy_holds_as_a_decision_and_is_never_touched(prepared_cidr):
    c, p = await prepared_cidr()
    ex = FakeExecutor()
    foreign = {
        "kind": "NetworkPolicy",
        "metadata": {"name": "platform-open", "namespace": NS},
        "spec": {"egress": [{}]},
    }
    _clean_cluster(ex, [*p.docs, foreign])
    got = await deploy.check(c, "kubectl", NS, runner(ex), p)
    assert got is not None and "held" in got.summary and "platform-open" in got.detail
    assert isinstance(c.stop, Stop) and c.stop.cls == FailureClass.decision and c.stop.rule == "foreign_egress"
    assert not any("delete" in x and "platform-open" in x for x in ex.calls)


async def test_drift_is_reapplied_and_fails_the_deploy(prepared_cidr):
    c, p = await prepared_cidr()
    ex = FakeExecutor()
    drifted = json.loads(json.dumps(p.docs))
    drifted[0]["spec"]["egress"][0]["to"] = [{"ipBlock": {"cidr": "0.0.0.0/0"}}]
    _clean_cluster(ex, drifted)
    got = await deploy.check(c, "kubectl", NS, runner(ex), p)
    assert got is not None and "re-applied" in got.detail
    assert sum("kubectl apply -f -" in x for x in ex.calls) == 1


async def test_an_unreadable_answer_never_counts_as_nothing(prepared_cidr):
    c, p = await prepared_cidr()
    ex = FakeExecutor()
    ex.scan_outputs["get networkpolicies"] = "error: forbidden"
    got = await deploy.check(c, "kubectl", NS, runner(ex), p)
    assert got is not None and "can't be proved" in got.summary
