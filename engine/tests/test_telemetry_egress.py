"""Telemetry O4 (plans/telemetry-standards.md §3): engine-owned egress per adapter, readback by owner,
the live enforcement check, the bundled collector's profile, and the pods' OTLP environment."""

from __future__ import annotations

import copy

import pytest
import yaml

from agent_factory.models import TelemetryEgress, TelemetrySettings
from agent_factory.providers.app_network import widening
from agent_factory.telemetry import collector, egress

FID, OTHER_FID, PID, NS, REL = "f" * 32, "e" * 32, "prod-1", "app-kudos", "kudos"
ALL_APIS = {m.api for m in egress.MECHANISMS.values() if m.api}
BACKEND = "https://otlp-gateway.example.net"


def settings(mech: str | None, **kw) -> TelemetrySettings:
    egress_kw = {k: kw.pop(k) for k in list(kw) if k in TelemetryEgress.model_fields}
    return TelemetrySettings(
        mode=kw.pop("mode", "bundled"),
        endpoint=kw.pop("endpoint", BACKEND),
        egress=TelemetryEgress(enforcement=mech, **egress_kw),
        **kw,
    )


ADAPTER_SETTINGS = {
    "fqdn-cilium": {},
    "fqdn-gke": {},
    "fqdn-openshift": {},
    "fqdn-calico": {},
    "fqdn-antrea": {},
    "mesh-istio": {},
    "egress-proxy": {"proxy": "http://proxy.corp.internal:3128", "proxy_cidrs": ["10.20.0.0/24"]},
    "cidr": {"cidrs": ["203.0.113.0/24"]},
    "external": {"firewall": "AWS Network Firewall fw-1"},
    "unenforced": {"acknowledge_unenforced": True},
}


# ---------------------------------------------------------------------------------------------------- plan


def test_off_and_the_debug_exporter_need_no_mechanism():
    assert egress.plan(None, set()).ok and egress.plan(TelemetrySettings(), set()).mode == "off"
    debug = egress.plan(TelemetrySettings(mode="bundled"), set())
    assert debug.ok and debug.mechanism is None and debug.tier == "enforced"


def test_no_mechanism_refuses_and_lists_what_this_cluster_supports():
    p = egress.plan(settings(None), {"cilium.io/v2"})
    assert not p.ok and "fqdn-cilium" in p.refusal and "egress-proxy" in p.refusal and "fqdn-gke" not in p.refusal


def test_a_plugin_mechanism_whose_api_is_absent_refuses_naming_the_api():
    p = egress.plan(settings("fqdn-gke"), {"cilium.io/v2"})
    assert not p.ok and "networking.gke.io/v1alpha1" in p.refusal


def test_unenforced_needs_saying_out_loud_and_blocks_production():
    assert not egress.plan(settings("unenforced"), set()).ok
    p = egress.plan(settings("unenforced", acknowledge_unenforced=True), set())
    assert p.ok and p.tier == "unenforced" and p.blocks_production


def test_adapters_are_preview_until_proved_live_for_production():
    p = egress.plan(settings("fqdn-cilium"), ALL_APIS)
    assert p.tier == "preview" and p.blocks_production and "preview" in " ".join(p.notes)
    proved = egress.plan(settings("fqdn-cilium"), ALL_APIS, ["fqdn-cilium"])
    assert proved.tier == "enforced" and not proved.blocks_production


@pytest.mark.parametrize(
    "endpoint, why",
    [
        ("http://otlp.example.net", "TLS"),
        ("https://user:pw@otlp.example.net", "credentials"),
        ("https://otlp.example.net/?api_key=abc", "credentials"),
        ("ftp://otlp.example.net", "https"),
    ],
)
def test_endpoints_must_use_tls_and_never_carry_credentials(endpoint, why):
    p = egress.plan(settings("cidr", endpoint=endpoint, cidrs=["203.0.113.0/24"]), set())
    assert not p.ok and why in p.refusal


def test_an_in_cluster_collector_is_reached_by_selector_and_needs_its_labels():
    t = TelemetrySettings(
        mode="existing",
        endpoint="http://otel.observability.svc.cluster.local:4318",
        collector_namespace="observability",
    )
    assert not egress.plan(t, set()).ok, "no labels: egress would name the whole namespace"
    t.collector_labels = {"app": "otel-gateway"}
    p = egress.plan(t, set())
    assert p.ok and p.mechanism == "selector" and p.destination and p.destination.port == 4318


@pytest.mark.parametrize("mech", ["cidr", "egress-proxy", "external"])
def test_universal_mechanisms_refuse_without_what_they_rely_on(mech):
    assert not egress.plan(settings(mech), set()).ok
    assert egress.plan(settings(mech, **ADAPTER_SETTINGS[mech]), set()).ok


def test_offered_lists_served_apis_plus_the_universal_ones():
    got = egress.offered(egress.served("v1\ncilium.io/v2\napps/v1\n"))
    assert got == ["fqdn-cilium", "egress-proxy", "cidr", "external"]


# ------------------------------------------------------------------------------------------------- render


@pytest.mark.parametrize("mech", list(ADAPTER_SETTINGS))
def test_every_adapter_renders_labelled_stamped_objects_in_the_products_namespace(mech):
    t = settings(mech, **ADAPTER_SETTINGS[mech])
    p = egress.plan(t, ALL_APIS)
    docs = egress.render(t, p, NS, FID, PID)
    assert docs, mech
    for d in docs:
        meta = d["metadata"]
        assert meta["namespace"] == NS
        assert meta["labels"][egress.FACTORY_ID] == FID and meta["labels"][egress.MANAGED_BY] == "agent-factory"
        assert meta["annotations"][egress.SPEC_HASH] == egress.spec_hash(d)
    text = yaml.safe_dump_all(docs)
    assert "169.254.169.254" not in text or "except" in text, "never opens the metadata address"


def test_fqdn_adapters_allow_only_the_backend_host_and_port():
    t = settings("fqdn-cilium")
    (doc,) = egress.render(t, egress.plan(t, ALL_APIS), NS, FID, PID)
    rule = doc["spec"]["egress"][1]
    assert rule["toFQDNs"] == [{"matchName": "otlp-gateway.example.net"}]
    assert rule["toPorts"][0]["ports"][0]["port"] == "443"
    assert doc["spec"]["endpointSelector"] == {"matchLabels": egress.COLLECTOR_LABELS}, "the collector's pods only"


def test_existing_mode_opens_the_apps_pods_and_bundled_only_the_collector():
    existing = settings("cidr", mode="existing", cidrs=["203.0.113.0/24"])
    (doc,) = egress.render(existing, egress.plan(existing, set()), NS, FID, PID)
    assert doc["spec"]["podSelector"] == {}
    bundled = settings("cidr", cidrs=["203.0.113.0/24"])
    (doc,) = egress.render(bundled, egress.plan(bundled, set()), NS, FID, PID)
    assert doc["spec"]["podSelector"] == {"matchLabels": egress.COLLECTOR_LABELS}


def test_a_product_chart_that_renders_any_telemetry_egress_is_still_refused():
    """The engine renders telemetry egress; the app's chart never may (§3 "Who owns what")."""
    for mech, extra in ADAPTER_SETTINGS.items():
        t = settings(mech, **extra)
        for doc in egress.render(t, egress.plan(t, ALL_APIS), NS, FID, PID):
            assert widening(yaml.safe_dump(doc), namespace=NS), (mech, doc["kind"])


def test_org_scrape_adds_an_ingress_rule_to_the_metrics_port_only():
    t = TelemetrySettings(
        mode="existing",
        endpoint="http://otel.obs.svc.cluster.local:4318",
        collector_namespace="obs",
        collector_labels={"app": "otel"},
        metrics_delivery="org-scrape",
    )
    doc = egress.ingress_for_scrape(t, NS, 80, FID, PID)
    assert doc and doc["spec"]["policyTypes"] == ["Ingress"] and doc["spec"]["ingress"][0]["ports"][0]["port"] == 80
    t.metrics_delivery = "push"
    assert egress.ingress_for_scrape(t, NS, 80, FID, PID) is None


# ------------------------------------------------------------------------------------------------ readback


def _ours(mech: str) -> tuple[list[dict], dict]:
    t = settings(mech, **ADAPTER_SETTINGS[mech])
    docs = egress.render(t, egress.plan(t, ALL_APIS), NS, FID, PID)
    return docs, egress.expected(docs)


def _widening_policy(kind: str, name: str, **meta) -> dict:
    """An object of the adapter's kind that opens everything, with the given metadata."""
    base = {"metadata": {"name": name, **meta}}
    allow_all = {"NetworkPolicy": {"apiVersion": "networking.k8s.io/v1", "spec": {"egress": [{}]}}}
    doc = {"kind": kind, **allow_all.get(kind, {"spec": {"egress": [{"toCIDR": ["0.0.0.0/0"]}]}}), **base}
    if kind == "EgressFirewall":
        doc["spec"] = {"egress": [{"type": "Allow", "to": {"cidrSelector": "0.0.0.0/0"}}]}
    if kind == "ServiceEntry":
        doc["spec"] = {"hosts": ["*.example.org"]}
    return doc


def _classify(objects, want):
    return egress.classify(
        objects, ns=NS, ns_labels={"kubernetes.io/metadata.name": NS}, factory_id=FID, release=REL, want=want
    )


@pytest.mark.parametrize("mech", list(ADAPTER_SETTINGS))
def test_readback_per_adapter(mech):
    docs, want = _ours(mech)
    kind = next(d["kind"] for d in reversed(docs) if d["kind"] != "Sidecar")
    # 1. own policy matching: nothing to do
    rb = _classify(copy.deepcopy(docs), want)
    assert not (rb.drifted or rb.release or rb.foreign or rb.stale), mech
    # 2. own policy drifted (someone edited the spec): re-applied
    edited = copy.deepcopy(docs)
    edited[-1]["spec"]["edited"] = True
    assert [f.name for f in _classify(edited, want).drifted] == [edited[-1]["metadata"]["name"]]
    # and missing
    assert _classify(copy.deepcopy(docs[:-1]), want).drifted
    # 3. a release object that widens: removed
    helm = {"annotations": {egress.HELM_RELEASE: REL, egress.HELM_NAMESPACE: NS}, "namespace": NS}
    rel = _widening_policy(kind, "from-the-chart", **helm)
    assert [f.name for f in _classify([*docs, rel], want).release] == ["from-the-chart"]
    # 4. a foreign namespaced object that widens: held and named, never removed
    foreign = _widening_policy(kind, "platform-allow", namespace=NS, labels={"team": "platform"})
    rb = _classify([*docs, foreign], want)
    assert [f.name for f in rb.foreign] == ["platform-allow"] and not rb.release
    # A widening policy from another factory is foreign even if its Helm labels match this release.
    theirs = _widening_policy(
        kind, "other-factory-policy", **helm, labels={egress.MANAGED_BY: egress.OURS, egress.FACTORY_ID: OTHER_FID}
    )
    rb = _classify([*docs, theirs], want)
    assert [f.name for f in rb.foreign] == ["other-factory-policy"] and not rb.release and not rb.drifted, mech


def test_a_cluster_scoped_policy_that_widens_holds_and_one_that_doesnt_is_ignored():
    docs, want = _ours("fqdn-cilium")
    ccnp = {
        "kind": "CiliumClusterwideNetworkPolicy",
        "metadata": {"name": "allow-world"},
        "spec": {"endpointSelector": {}, "egress": [{"toEntities": ["world"]}]},
    }
    rb = _classify([*docs, ccnp], want)
    assert [f.name for f in rb.foreign] == ["allow-world"]
    dns_only = {
        "kind": "CiliumClusterwideNetworkPolicy",
        "metadata": {"name": "dns"},
        "spec": {"endpointSelector": {}, "egress": [{"toPorts": [{"ports": [{"port": "53", "protocol": "UDP"}]}]}]},
    }
    elsewhere = copy.deepcopy(ccnp)
    elsewhere["metadata"]["name"] = "other-ns"
    elsewhere["spec"]["endpointSelector"] = {"matchLabels": {"k8s:io.kubernetes.pod.namespace": "payments"}}
    rb = _classify([*docs, dns_only, elsewhere], want)
    assert not rb.foreign, "DNS only, or another namespace: not this product's isolation"
    anp = {
        "kind": "AdminNetworkPolicy",
        "metadata": {"name": "pass-all"},
        "spec": {"subject": {"namespaces": {}}, "egress": [{"action": "Pass", "to": [{"networks": ["0.0.0.0/0"]}]}]},
    }
    assert [f.name for f in _classify([*docs, anp], want).foreign] == ["pass-all"]


def test_a_cluster_role_binding_the_factory_didnt_make_is_held_not_deleted():
    crb = {
        "kind": "ClusterRoleBinding",
        "metadata": {"name": "platform-reader"},
        "subjects": [{"kind": "ServiceAccount", "name": "default", "namespace": NS}],
    }
    rb = _classify([crb], {})
    assert [f.name for f in rb.foreign] == ["platform-reader"] and not rb.release
    elsewhere = {**crb, "subjects": [{"kind": "ServiceAccount", "namespace": "kube-system"}]}
    assert not _classify([elsewhere], {}).foreign


def test_a_stale_object_of_ours_is_removed():
    docs, _ = _ours("cidr")
    assert [f.name for f in _classify(docs, {}).stale] == [egress.TELEMETRY_POLICY]


def test_label_selectors_fail_closed_on_forms_they_cannot_read():
    labels = {"team": "a", "env": "prod"}
    assert egress.matches({}, labels) and egress.matches(None, labels)
    assert egress.matches({"matchLabels": {"team": "a"}}, labels)
    assert not egress.matches({"matchLabels": {"team": "b"}}, labels)
    assert not egress.matches({"matchExpressions": [{"key": "env", "operator": "In", "values": ["dev"]}]}, labels)
    assert egress.matches({"matchExpressions": [{"key": "env", "operator": "Weird"}]}, labels)


# ---------------------------------------------------------------------------------------- enforcement check


def test_the_probe_must_reach_the_backend_and_nothing_else():
    t = settings("cidr", cidrs=["203.0.113.0/24"])
    checks = egress.cases(t, egress.plan(t, set()))
    names = [c.name for c in checks]
    assert names[0] == "backend" and checks[0].must == "connect"
    for want in (
        "another public host",
        "a public IP literal",
        "the backend on another port",
        "the cloud metadata address",
        "a pod in another namespace",
    ):
        assert want in names
    assert all(c.must == "refuse" for c in checks[1:])
    good = "\n".join(f"CASE {i} {'connected' if c.must == 'connect' else 'refused'}" for i, c in enumerate(checks))
    assert egress.judge_enforcement(good, checks).ok
    leaked = good.replace("CASE 2 refused", "CASE 2 connected")
    bad = egress.judge_enforcement(leaked, checks)
    assert not bad.ok and "connected" in bad.problems[0]
    missing = "\n".join(good.splitlines()[:-1])
    assert not egress.judge_enforcement(missing, checks).ok, "a case with no line fails closed"


def test_egress_proxy_must_refuse_a_direct_connection():
    t = settings("egress-proxy", **ADAPTER_SETTINGS["egress-proxy"])
    checks = egress.cases(t, egress.plan(t, set()))
    assert checks[0].name == "proxy" and checks[0].port == 3128
    assert any(c.name.startswith("direct") and c.must == "refuse" for c in checks)


def test_the_probe_pod_meets_pod_security_restricted():
    from agent_factory.providers.pod_security import assess

    pod = egress.probe_pod(NS, "p", egress.COLLECTOR_LABELS, "busybox@sha256:" + "a" * 64, "true")
    assert assess(yaml.safe_dump(pod)) == ([], [])


# ------------------------------------------------------------------------------------------------ collector


def test_the_collector_overwrites_ids_and_reads_credentials_only_from_env():
    t = settings("fqdn-cilium", credentials_ref="env://GRAFANA_OTLP_TOKEN")
    cfg = collector.config(
        t, factory_id=FID, product_id=PID, scrape_target="kudos.app-kudos.svc:80", metrics_path="/api/metrics"
    )
    attrs = cfg["processors"]["resource"]["attributes"]
    assert {(a["key"], a["action"]) for a in attrs} == {
        ("agent_factory.factory.id", "upsert"),
        ("agent_factory.product.id", "upsert"),
    }
    exporter = cfg["exporters"]["otlphttp"]
    assert exporter["tls"]["insecure"] is False and exporter["headers"]["Authorization"].startswith("${env:")
    assert cfg["receivers"]["prometheus"]["config"]["scrape_configs"][0]["metrics_path"] == "/api/metrics"
    debug = collector.config(
        TelemetrySettings(mode="bundled"), factory_id=FID, product_id=PID, scrape_target="x:80", metrics_path="/metrics"
    )
    assert list(debug["exporters"]) == ["debug"]


GOOD_CHART = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: c}
spec:
  template:
    spec:
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, seccompProfile: {type: RuntimeDefault}}
      containers:
        - name: collector
          image: otel/col@sha256:%s
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
          resources: {limits: {cpu: 500m, memory: 256Mi}}
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: c-ingress}
spec: {policyTypes: [Ingress]}
---
apiVersion: v1
kind: ConfigMap
metadata: {name: c}
data: {config.yaml: "exporters: {otlphttp: {tls: {insecure: false}}}"}
""" % ("a" * 64)


@pytest.mark.parametrize(
    "change, problem",
    [
        ("readOnlyRootFilesystem: true", "root filesystem"),
        ("automountServiceAccountToken: false", "token"),
        ("runAsNonRoot: true", "runAsNonRoot"),
        ("limits: {cpu: 500m, memory: 256Mi}", "limits"),
        ("insecure: false", "insecure"),
        ("policyTypes: [Ingress]", "ingress NetworkPolicy"),
        ("@sha256:" + "a" * 64, "digest"),
    ],
)
def test_the_chart_check_fails_on_every_departure_from_least_privilege(change, problem):
    assert collector.chart_problems(GOOD_CHART) == []
    relaxed = {
        "readOnlyRootFilesystem: true": "readOnlyRootFilesystem: false",
        "automountServiceAccountToken: false": "automountServiceAccountToken: true",
        "runAsNonRoot: true": "runAsNonRoot: false",
        "limits: {cpu: 500m, memory: 256Mi}": "requests: {cpu: 1m}",
        "insecure: false": "insecure: true",
        "policyTypes: [Ingress]": "policyTypes: [Egress]",
        "@sha256:" + "a" * 64: ":latest",
    }[change]
    got = collector.chart_problems(GOOD_CHART.replace(change, relaxed))
    assert any(problem in p for p in got), got


def test_the_chart_check_finds_host_paths_and_literal_credentials():
    host = GOOD_CHART.replace(
        "automountServiceAccountToken: false",
        "automountServiceAccountToken: false\n      volumes: [{name: x, hostPath: {path: /var/log}}]",
    )
    assert any("hostPath" in p for p in collector.chart_problems(host))
    cred = GOOD_CHART.replace(
        "insecure: false}}", "insecure: false}, headers: {Authorization: Bearer abcdefghijklmnopqrstu}}"
    )
    assert any("literal credential" in p for p in collector.chart_problems(cred))


def test_pods_get_the_otlp_environment_and_the_ids_from_the_engine():
    assert collector.pod_env(None, factory_id=FID, product_id=PID, ns=NS, product_release=REL, service="kudos") == {}
    bundled = collector.pod_env(
        TelemetrySettings(mode="bundled"), factory_id=FID, product_id=PID, ns=NS, product_release=REL, service="kudos"
    )
    assert bundled["OTEL_EXPORTER_OTLP_ENDPOINT"] == f"http://kudos-telemetry.{NS}.svc.cluster.local:4318"
    assert f"agent_factory.factory.id={FID}" in bundled["OTEL_RESOURCE_ATTRIBUTES"]
    assert bundled["OTEL_METRICS_EXPORTER"] == "none", "bundled: the collector scrapes the pack's path"
    existing = TelemetrySettings(mode="existing", endpoint=BACKEND, metrics_delivery="push")
    env = collector.pod_env(existing, factory_id=FID, product_id=PID, ns=NS, product_release=REL, service="kudos")
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == BACKEND and env["OTEL_METRICS_EXPORTER"] == "otlp"
