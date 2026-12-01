"""Telemetry egress: engine-owned, one adapter per mechanism, read back by owner, proven live (O4; pure).

plans/telemetry-standards.md §3. A product's chart renders nothing for telemetry beyond the `OTEL_*`
environment; the engine renders the egress objects from the product's `telemetry` settings, labels them
with this factory's id, applies them before the release and reads the namespace (and the cluster-scoped
policy kinds the cluster serves) back after it:

- **this factory's own objects** are compared with a fresh render (the spec hash in an annotation): drift
  is re-applied and the deploy fails;
- **this release's objects** that widen egress or grant rights are removed and the deploy fails (the chart
  guard should have refused them at render time);
- **everything else is not ours**: never modified or deleted. If it widens the product's egress, the deploy
  holds and names it; otherwise it is ignored. Another factory's objects are ignored.

"Enforced" is measured, never a setting: a short-lived probe pod with the exporter's labels must reach the
backend and must fail to reach everything else (`cases`, `judge_enforcement`). An adapter is supported for
production only once that check passed on a real cluster of its type (O7); until then it is preview.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from agent_factory.models import TelemetrySettings

MANAGED_BY = "app.kubernetes.io/managed-by"
FACTORY_ID = "agent-factory.io/factory-id"
PRODUCT_ID = "agent-factory.io/product-id"
ROLE = "agent-factory.io/role"
SPEC_HASH = "agent-factory.io/spec-hash"
HELM_RELEASE = "meta.helm.sh/release-name"
HELM_NAMESPACE = "meta.helm.sh/release-namespace"
OURS = "agent-factory"
BASE_POLICY = "agent-factory-egress"  # providers/app_network.POLICY_NAME, applied before every release
TELEMETRY_POLICY = "agent-factory-telemetry"
COLLECTOR_LABELS = {"app.kubernetes.io/name": "agent-factory-collector"}
METADATA_ADDRESS = "169.254.169.254"
OTHER_HOST = "www.example.com"
OTHER_IP = "1.1.1.1"
OTHER_NAMESPACE_TARGET = "kubernetes.default.svc"  # a Service in another namespace, always there


@dataclass(frozen=True)
class Mechanism:
    """An enforcement adapter (§3): which API the cluster must serve, and the kind it renders."""

    name: str
    api: str | None  # group/version the cluster must serve; None: universal (standard NetworkPolicy only)
    kind: str | None
    resource: str | None  # what `kubectl get` reads back
    text: str


MECHANISMS: dict[str, Mechanism] = {
    m.name: m
    for m in (
        Mechanism(
            "fqdn-cilium",
            "cilium.io/v2",
            "CiliumNetworkPolicy",
            "ciliumnetworkpolicies.cilium.io",
            "Cilium FQDN policy",
        ),
        Mechanism(
            "fqdn-gke",
            "networking.gke.io/v1alpha1",
            "FQDNNetworkPolicy",
            "fqdnnetworkpolicies.networking.gke.io",
            "GKE FQDN network policy",
        ),
        Mechanism(
            "fqdn-openshift",
            "k8s.ovn.org/v1",
            "EgressFirewall",
            "egressfirewalls.k8s.ovn.org",
            "OpenShift egress firewall",
        ),
        Mechanism(
            "fqdn-calico",
            "projectcalico.org/v3",
            "NetworkPolicy",
            "networkpolicies.projectcalico.org",
            "Calico DNS policy",
        ),
        Mechanism(
            "fqdn-antrea",
            "crd.antrea.io/v1beta1",
            "NetworkPolicy",
            "networkpolicies.crd.antrea.io",
            "Antrea FQDN policy",
        ),
        Mechanism(
            "mesh-istio",
            "networking.istio.io/v1beta1",
            "ServiceEntry",
            "serviceentries.networking.istio.io",
            "Istio registry-only egress",
        ),
        Mechanism("egress-proxy", None, None, None, "the organisation's egress proxy"),
        Mechanism("cidr", None, None, None, "published address ranges"),
        Mechanism("external", None, None, None, "a firewall outside the cluster"),
        Mechanism("unenforced", None, None, None, "not enforced"),
    )
}
UNIVERSAL = ("egress-proxy", "cidr", "external")

# kinds that can widen a namespace's egress, read back on every deploy when the cluster serves them:
# (api group/version, resource, cluster-scoped)
READ_BACK: tuple[tuple[str, str, bool], ...] = (
    ("networking.k8s.io/v1", "networkpolicies.networking.k8s.io", False),
    ("rbac.authorization.k8s.io/v1", "rolebindings.rbac.authorization.k8s.io", False),
    ("rbac.authorization.k8s.io/v1", "clusterrolebindings.rbac.authorization.k8s.io", True),
    ("cilium.io/v2", "ciliumnetworkpolicies.cilium.io", False),
    ("cilium.io/v2", "ciliumclusterwidenetworkpolicies.cilium.io", True),
    ("networking.gke.io/v1alpha1", "fqdnnetworkpolicies.networking.gke.io", False),
    ("k8s.ovn.org/v1", "egressfirewalls.k8s.ovn.org", False),
    ("projectcalico.org/v3", "networkpolicies.projectcalico.org", False),
    ("projectcalico.org/v3", "globalnetworkpolicies.projectcalico.org", True),
    ("crd.antrea.io/v1beta1", "networkpolicies.crd.antrea.io", False),
    ("crd.antrea.io/v1beta1", "clusternetworkpolicies.crd.antrea.io", True),
    ("networking.istio.io/v1beta1", "serviceentries.networking.istio.io", False),
    ("policy.networking.k8s.io/v1alpha1", "adminnetworkpolicies.policy.networking.k8s.io", True),
    ("policy.networking.k8s.io/v1alpha1", "baselineadminnetworkpolicies.policy.networking.k8s.io", True),
)


def served(api_versions: str) -> set[str]:
    """`kubectl api-versions` → the group/versions the cluster serves (pure)."""
    return {line.strip() for line in api_versions.splitlines() if line.strip() and "/" in line}


def offered(apis: set[str]) -> list[str]:
    """The mechanisms setup may offer on this cluster: those whose API it serves, plus the universal ones."""
    return [m.name for m in MECHANISMS.values() if m.name in UNIVERSAL or (m.api is not None and m.api in apis)]


# ------------------------------------------------------------------------------------------- the destination


@dataclass(frozen=True)
class Destination:
    scheme: str
    host: str
    port: int
    in_cluster: bool

    @property
    def is_ip(self) -> bool:
        try:
            ipaddress.ip_address(self.host)
        except ValueError:
            return False
        return True


_HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")


def destination(endpoint: str | None, protocol: str = "http/protobuf", proxy: bool = False) -> Destination | str:
    """The endpoint as host and port, or why it can't be used (pure). Credentials never travel in it: a user
    part, a query or a fragment is refused, so no token ends up in values, events or evidence."""
    if not endpoint:
        return "no endpoint"
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        return "the endpoint is not a URL"
    if url.scheme not in ("https", "http"):
        return "the endpoint must start with https://"
    if url.username or url.password or url.query or url.fragment:
        return "the endpoint may not carry credentials, a query or a fragment: give the token as a reference"
    host = (url.hostname or "").lower()
    if not host or not _HOST.match(host):
        return "the endpoint has no usable host"
    in_cluster = host.endswith(".svc") or host.endswith(".svc.cluster.local")
    if url.scheme == "http" and not in_cluster and not proxy:  # a proxy tunnels TLS through CONNECT
        return "an endpoint outside the cluster must use TLS (https://): exporters never send in clear"
    default = 4317 if protocol == "grpc" else (443 if url.scheme == "https" else 4318)
    return Destination(url.scheme, host, port or default, in_cluster)


# ------------------------------------------------------------------------------------------------- the plan

Tier = Literal["enforced", "preview", "unenforced", "none"]


@dataclass
class Plan:
    """What the engine does for a product's telemetry egress, or why it refuses (fail closed)."""

    ok: bool
    mode: str
    mechanism: str | None = None
    tier: Tier = "none"
    refusal: str = ""
    destination: Destination | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def blocks_production(self) -> bool:
        """`unenforced` and preview adapters block the production readiness tier (§3); pilot is allowed."""
        return self.tier in ("unenforced", "preview")


def _exporter_selector(mode: str) -> dict[str, str]:
    """Whose egress the policy opens: the app's pods (existing) or the collector's (bundled)."""
    return dict(COLLECTOR_LABELS) if mode == "bundled" else {}


def plan(t: TelemetrySettings | None, apis: set[str], production: list[str] | tuple[str, ...] = ()) -> Plan:
    """Decide (pure). `apis`: what the cluster serves; `production`: adapters proved live for production (O7)."""
    if t is None or t.mode == "off":
        return Plan(True, "off")
    if t.mode == "bundled" and not t.endpoint:
        # the debug exporter: nothing leaves the namespace; the base policy (deny all but DNS) is the enforcement
        return Plan(True, "bundled", tier="enforced", notes=["debug exporter: nothing leaves the namespace"])
    dest = destination(t.endpoint, t.protocol)
    if isinstance(dest, str):
        return Plan(False, t.mode, refusal=f"telemetry endpoint refused: {dest}")
    if t.mode == "existing" and t.collector_namespace:
        if not t.collector_labels:
            return Plan(
                False,
                t.mode,
                refusal="an in-cluster collector needs its pod labels, so egress names those pods and nothing else",
            )
        return Plan(True, t.mode, mechanism="selector", tier="enforced", destination=dest)
    mech = t.egress.enforcement
    choices = ", ".join(offered(apis))
    if mech is None:
        return Plan(
            False,
            t.mode,
            refusal=f"telemetry egress has no enforcement mechanism: choose one this cluster supports ({choices})",
        )
    m = MECHANISMS[mech]
    if m.api is not None and m.api not in apis:
        return Plan(
            False,
            t.mode,
            refusal=f"{mech} needs the {m.api} API, which this cluster doesn't serve (it supports: {choices})",
        )
    if mech == "unenforced" and not t.egress.acknowledge_unenforced:
        return Plan(
            False,
            t.mode,
            refusal="unenforced telemetry egress must be acknowledged (egress.acknowledge_unenforced): "
            "the exporter could then reach any host on its port",
        )
    if mech == "cidr" and not t.egress.cidrs:
        return Plan(False, t.mode, refusal="cidr enforcement needs the backend's address ranges (egress.cidrs)")
    if mech == "egress-proxy":
        proxy = destination(t.egress.proxy, proxy=True) if t.egress.proxy else "no proxy given"
        if isinstance(proxy, str) or not t.egress.proxy_cidrs:
            return Plan(
                False,
                t.mode,
                refusal="egress-proxy needs the proxy's address (egress.proxy) and where it is reached (proxy_cidrs)",
            )
    if mech == "external" and not t.egress.firewall:
        return Plan(False, t.mode, refusal="external enforcement needs the firewall it relies on (egress.firewall)")
    for cidr in [*t.egress.cidrs, *t.egress.proxy_cidrs]:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            return Plan(False, t.mode, refusal=f"{cidr!r} is not an address range")
    if mech in ("fqdn-cilium", "fqdn-gke", "fqdn-openshift", "fqdn-calico", "fqdn-antrea", "mesh-istio") and dest.is_ip:
        return Plan(False, t.mode, refusal=f"{mech} allows a host name; the endpoint is an address: use cidr")
    tier: Tier = "unenforced" if mech == "unenforced" else ("enforced" if mech in production else "preview")
    notes = []
    if tier == "preview":
        notes.append(f"egress enforcement in preview: {mech} hasn't been proved live for production yet")
    if tier == "unenforced":
        notes.append("telemetry egress not enforced")
    if mech == "fqdn-openshift":
        notes.append("an EgressFirewall applies to the whole namespace, and is re-checked on the watch (DNS TTL)")
    return Plan(True, t.mode, mechanism=mech, tier=tier, destination=dest, notes=notes)


# ----------------------------------------------------------------------------------------------- rendering


def spec_hash(doc: dict[str, Any]) -> str:
    """What decides drift: everything but metadata and status, canonical JSON, SHA-256 (pure)."""
    body = {k: v for k, v in doc.items() if k not in ("metadata", "status")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32]


def _meta(name: str, ns: str, factory_id: str, product_id: str) -> dict[str, Any]:
    return {
        "name": name,
        "namespace": ns,
        "labels": {MANAGED_BY: OURS, FACTORY_ID: factory_id, PRODUCT_ID: product_id, ROLE: "telemetry-egress"},
    }


def _stamp(doc: dict[str, Any]) -> dict[str, Any]:
    doc["metadata"].setdefault("annotations", {})[SPEC_HASH] = spec_hash(doc)
    return doc


_PRIVATE = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", f"{METADATA_ADDRESS}/32"]


def _np(name: str, meta: dict[str, Any], selector: dict[str, str], to: list[dict[str, Any]], port: int) -> dict:
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": meta,
        "spec": {
            "podSelector": {"matchLabels": selector} if selector else {},
            "policyTypes": ["Egress"],
            "egress": [{"to": to, "ports": [{"protocol": "TCP", "port": port}]}],
        },
    }


def render(t: TelemetrySettings, p: Plan, ns: str, factory_id: str, product_id: str) -> list[dict[str, Any]]:
    """The engine's egress objects for this plan (pure), each labelled with this factory's id and stamped
    with its spec hash. Empty for `off` and the debug exporter: the base policy already denies everything."""
    if not p.ok or p.mechanism is None or p.destination is None:
        return []
    d, mech = p.destination, p.mechanism
    sel = _exporter_selector(p.mode)
    out: list[dict[str, Any]] = []

    def meta(name: str = TELEMETRY_POLICY) -> dict[str, Any]:
        return _meta(name, ns, factory_id, product_id)

    if mech == "selector":
        peer: dict[str, Any] = {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": t.collector_namespace}},
            "podSelector": {"matchLabels": dict(t.collector_labels)},
        }
        out.append(_np(TELEMETRY_POLICY, meta(), sel, [peer], d.port))
    elif mech == "cidr":
        out.append(_np(TELEMETRY_POLICY, meta(), sel, [{"ipBlock": {"cidr": c}} for c in t.egress.cidrs], d.port))
    elif mech == "egress-proxy":
        proxy = destination(t.egress.proxy, proxy=True)
        assert isinstance(proxy, Destination)  # noqa: S101 - plan() refused anything else
        peers = [{"ipBlock": {"cidr": c}} for c in t.egress.proxy_cidrs]
        out.append(_np(TELEMETRY_POLICY, meta(), sel, peers, proxy.port))
    elif mech in ("external", "unenforced", "mesh-istio"):
        # port only, never the cluster's private ranges or the metadata address; the firewall (external), the
        # mesh's registry (istio) or nothing (unenforced) decides the host
        anywhere = {"ipBlock": {"cidr": "0.0.0.0/0", "except": list(_PRIVATE)}}
        out.append(_np(TELEMETRY_POLICY, meta(), sel, [anywhere], d.port))
        if mech == "mesh-istio":
            out.append(
                {
                    "apiVersion": "networking.istio.io/v1beta1",
                    "kind": "ServiceEntry",
                    "metadata": meta(),
                    "spec": {
                        "hosts": [d.host],
                        "location": "MESH_EXTERNAL",
                        "resolution": "DNS",
                        "exportTo": ["."],
                        "ports": [{"number": d.port, "name": "tls", "protocol": "TLS"}],
                    },
                }
            )
            sidecar: dict[str, Any] = {"outboundTrafficPolicy": {"mode": "REGISTRY_ONLY"}}
            if sel:
                sidecar["workloadSelector"] = {"labels": sel}
            out.append(
                {"apiVersion": "networking.istio.io/v1beta1", "kind": "Sidecar", "metadata": meta(), "spec": sidecar}
            )
    elif mech == "fqdn-cilium":
        out.append(
            {
                "apiVersion": "cilium.io/v2",
                "kind": "CiliumNetworkPolicy",
                "metadata": meta(),
                "spec": {
                    "endpointSelector": {"matchLabels": sel},
                    "egress": [
                        {
                            "toEndpoints": [
                                {
                                    "matchLabels": {
                                        "k8s:io.kubernetes.pod.namespace": "kube-system",
                                        "k8s-app": "kube-dns",
                                    }
                                }
                            ],
                            "toPorts": [
                                {
                                    "ports": [{"port": "53", "protocol": "ANY"}],
                                    "rules": {"dns": [{"matchPattern": "*"}]},
                                }
                            ],
                        },
                        {
                            "toFQDNs": [{"matchName": d.host}],
                            "toPorts": [{"ports": [{"port": str(d.port), "protocol": "TCP"}]}],
                        },
                    ],
                },
            }
        )
    elif mech == "fqdn-gke":
        out.append(
            {
                "apiVersion": "networking.gke.io/v1alpha1",
                "kind": "FQDNNetworkPolicy",
                "metadata": meta(),
                "spec": {
                    "podSelector": {"matchLabels": sel} if sel else {},
                    "egress": [{"matches": [{"name": d.host}], "ports": [{"protocol": "TCP", "port": d.port}]}],
                },
            }
        )
    elif mech == "fqdn-openshift":
        out.append(
            {
                "apiVersion": "k8s.ovn.org/v1",
                "kind": "EgressFirewall",
                "metadata": meta("default"),  # one per namespace, named `default`
                "spec": {
                    "egress": [
                        {"type": "Allow", "to": {"dnsName": d.host}, "ports": [{"protocol": "TCP", "port": d.port}]},
                        {"type": "Deny", "to": {"cidrSelector": "0.0.0.0/0"}},
                    ]
                },
            }
        )
    elif mech == "fqdn-calico":
        selector = " && ".join(f"{k} == '{v}'" for k, v in sel.items()) or "all()"
        out.append(
            {
                "apiVersion": "projectcalico.org/v3",
                "kind": "NetworkPolicy",
                "metadata": meta(),
                "spec": {
                    "selector": selector,
                    "types": ["Egress"],
                    "egress": [
                        {"action": "Allow", "protocol": "TCP", "destination": {"domains": [d.host], "ports": [d.port]}}
                    ],
                },
            }
        )
    elif mech == "fqdn-antrea":
        out.append(
            {
                "apiVersion": "crd.antrea.io/v1beta1",
                "kind": "NetworkPolicy",
                "metadata": meta(),
                "spec": {
                    "appliedTo": [{"podSelector": {"matchLabels": sel} if sel else {}}],
                    "egress": [
                        {"action": "Allow", "to": [{"fqdn": d.host}], "ports": [{"protocol": "TCP", "port": d.port}]}
                    ],
                },
            }
        )
    return [_stamp(doc) for doc in out]


def ingress_for_scrape(t: TelemetrySettings, ns: str, port: int, factory_id: str, product_id: str) -> dict | None:
    """`existing` + `org-scrape`: an ingress rule from the organisation's collector to the metrics port only."""
    if t.mode != "existing" or t.metrics_delivery != "org-scrape" or not t.collector_namespace:
        return None
    peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": t.collector_namespace}},
        "podSelector": {"matchLabels": dict(t.collector_labels)},
    }
    doc = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": _meta("agent-factory-telemetry-scrape", ns, factory_id, product_id),
        "spec": {
            "podSelector": {},
            "policyTypes": ["Ingress"],
            "ingress": [{"from": [peer], "ports": [{"protocol": "TCP", "port": port}]}],
        },
    }
    return _stamp(doc)


def expected(docs: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    """(kind, name) → spec hash, what readback compares against."""
    return {(d["kind"], d["metadata"]["name"]): d["metadata"]["annotations"][SPEC_HASH] for d in docs}


# ------------------------------------------------------------------------------------------------ readback


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def matches(selector: Any, labels: dict[str, str]) -> bool:
    """A Kubernetes label selector against labels (pure). An empty selector selects everything; a form it
    can't read is taken to select (fail closed: it might)."""
    sel = _dict(selector)
    for k, v in _dict(sel.get("matchLabels")).items():
        if labels.get(str(k)) != str(v):
            return False
    for expr in sel.get("matchExpressions") or []:
        e = _dict(expr)
        key, op, values = str(e.get("key")), str(e.get("operator")), [str(x) for x in e.get("values") or []]
        have = labels.get(key)
        if op == "In" and have not in values:
            return False
        if op == "NotIn" and have in values:
            return False
        if op == "Exists" and have is None:
            return False
        if op == "DoesNotExist" and have is not None:
            return False
    return True


def _only_dns(rule: dict[str, Any]) -> bool:
    """An egress rule that opens nothing but port 53 is within the expected set (DNS)."""
    ports = rule.get("ports") or rule.get("toPorts") or []
    found: list[str] = []
    for p in ports:
        pd = _dict(p)
        for inner in pd.get("ports") or [pd]:
            found.append(str(_dict(inner).get("port", "")))
    dest_ports = _dict(rule.get("destination")).get("ports")
    if dest_ports:
        found += [str(x) for x in dest_ports]
    return bool(found) and all(x == "53" for x in found)


def _egress_rules(doc: dict[str, Any]) -> list[dict[str, Any]]:
    spec = _dict(doc.get("spec"))
    rules = [_dict(r) for r in spec.get("egress") or []]
    kind = doc.get("kind")
    if kind in (
        "NetworkPolicy",
        "GlobalNetworkPolicy",
        "ClusterNetworkPolicy",
        "AdminNetworkPolicy",
        "BaselineAdminNetworkPolicy",
    ):
        rules = [r for r in rules if str(r.get("action", "Allow")) in ("Allow", "Pass")]
    if kind == "EgressFirewall":
        rules = [r for r in rules if r.get("type") == "Allow"]
    return [r for r in rules if not _only_dns(r)]


def _selects(doc: dict[str, Any], ns: str, ns_labels: dict[str, str]) -> bool:
    """Whether a cluster-scoped policy could apply to the product's namespace (pure; fail closed)."""
    spec = _dict(doc.get("spec"))
    kind = doc.get("kind")
    if kind == "CiliumClusterwideNetworkPolicy":
        sel = _dict(spec.get("endpointSelector"))
        labels = {"k8s:io.kubernetes.pod.namespace": ns, "io.kubernetes.pod.namespace": ns}
        labels.update({f"k8s:io.cilium.k8s.namespace.labels.{k}": v for k, v in ns_labels.items()})
        ml = {k: v for k, v in _dict(sel.get("matchLabels")).items() if "namespace" in k}
        return matches({"matchLabels": ml, "matchExpressions": sel.get("matchExpressions")}, labels)
    if kind in ("AdminNetworkPolicy", "BaselineAdminNetworkPolicy"):
        subject = _dict(spec.get("subject"))
        if "namespaces" in subject:
            return matches(subject["namespaces"], ns_labels)
        pods = _dict(subject.get("pods"))
        return matches(pods.get("namespaceSelector"), ns_labels)
    if kind == "ClusterNetworkPolicy":
        applied = spec.get("appliedTo") or [{}]
        return any(matches(_dict(a).get("namespaceSelector"), ns_labels) for a in applied)
    if kind == "GlobalNetworkPolicy":
        expr = str(spec.get("namespaceSelector") or "")
        return not expr or ns in expr or "all()" in expr or "!" in expr  # a Calico expression: taken to select
    return True


def widens(doc: dict[str, Any], ns: str, ns_labels: dict[str, str]) -> str | None:
    """What a found object opens for the product's pods, or None (pure)."""
    kind = str(doc.get("kind"))
    meta = _dict(doc.get("metadata"))
    if kind == "RoleBinding":
        return "grants the namespace's pods API rights"
    if kind == "ClusterRoleBinding":
        if any(_dict(s).get("namespace") == ns for s in doc.get("subjects") or []):
            return "grants the namespace's pods cluster rights"
        return None
    if kind == "ServiceEntry":
        export = _dict(doc.get("spec")).get("exportTo")
        return "registers outside hosts for the namespace" if export in (None, [], ["*"], ["."]) else None
    if kind == "Sidecar":
        return None
    if meta.get("namespace") in (None, "") and not _selects(doc, ns, ns_labels):
        return None
    rules = _egress_rules(doc)
    if not rules:
        return None
    return "allows egress beyond DNS"


@dataclass
class Found:
    kind: str
    name: str
    namespace: str
    owner: str  # labels that say who made it, for a person to find it
    opens: str = ""

    def text(self) -> str:
        where = f"{self.namespace}/" if self.namespace else "(cluster-scoped) "
        return (
            f"{self.kind} {where}{self.name}"
            + (f" [{self.owner}]" if self.owner else "")
            + (f": {self.opens}" if self.opens else "")
        )


@dataclass
class Readback:
    drifted: list[Found] = field(default_factory=list)  # ours, changed or missing: re-applied, the deploy fails
    stale: list[Found] = field(default_factory=list)  # ours, no longer expected: removed
    release: list[Found] = field(default_factory=list)  # this release's, widening: removed, the deploy fails
    foreign: list[Found] = field(default_factory=list)  # not ours and widening: held and named, never touched
    ignored: list[Found] = field(default_factory=list)


def _owner(meta: dict[str, Any]) -> str:
    labels, ann = _dict(meta.get("labels")), _dict(meta.get("annotations"))
    parts = [f"{k}={labels[k]}" for k in (MANAGED_BY, FACTORY_ID) if k in labels]
    if HELM_RELEASE in ann:
        parts.append(f"helm release {ann[HELM_RELEASE]}")
    return ", ".join(parts)


def classify(
    objects: list[dict[str, Any]],
    *,
    ns: str,
    ns_labels: dict[str, str],
    factory_id: str,
    release: str,
    want: dict[tuple[str, str], str],
) -> Readback:
    """Sort what the cluster holds by owner (pure, §3 "Readback against the expected policy")."""
    out = Readback()
    seen: set[tuple[str, str]] = set()
    for doc in objects:
        meta = _dict(doc.get("metadata"))
        kind, name = str(doc.get("kind") or "?"), str(meta.get("name") or "?")
        where = str(meta.get("namespace") or "")
        labels, ann = _dict(meta.get("labels")), _dict(meta.get("annotations"))
        found = Found(kind, name, where, _owner(meta))
        if where not in ("", ns):
            continue  # another namespace's object is never ours to judge (cluster-scoped ones are, below)
        managed = labels.get(MANAGED_BY) == OURS
        if managed and where == ns and kind == "NetworkPolicy" and name == BASE_POLICY:
            out.ignored.append(found)  # the engine's base policy (app_network), checked by its own rule
            continue
        if managed and labels.get(FACTORY_ID) == factory_id and where == ns:
            key = (kind, name)
            seen.add(key)
            if key not in want:
                out.stale.append(found)
            elif ann.get(SPEC_HASH) != want[key] or spec_hash(doc) != want[key]:
                found.opens = "differs from what the engine applied"
                out.drifted.append(found)
            else:
                out.ignored.append(found)
            continue
        if managed and labels.get(FACTORY_ID) not in (None, factory_id):
            out.ignored.append(found)  # another factory's: not ours to judge or touch
            continue
        opens = widens(doc, ns, ns_labels)
        found.opens = opens or ""
        mine = ann.get(HELM_RELEASE) == release and ann.get(HELM_NAMESPACE) == ns and where == ns
        if opens and mine:
            out.release.append(found)
        elif opens:
            out.foreign.append(found)
        else:
            out.ignored.append(found)
    for key in want:
        if key not in seen:
            out.drifted.append(Found(key[0], key[1], ns, f"{MANAGED_BY}={OURS}", "missing"))
    return out


def items(listed: str) -> list[dict[str, Any]] | None:
    """A `kubectl get … -o json` answer as objects; None: it can't be read (never "nothing")."""
    try:
        got = json.loads(listed).get("items")
    except (ValueError, AttributeError):
        return None
    if not isinstance(got, list):
        return None
    out = [i for i in got if isinstance(i, dict)]
    for i in out:  # `kubectl get a,b` lists kinds without apiVersion/kind on some versions: keep what's there
        i.setdefault("kind", "?")
    return out


# ------------------------------------------------------------------------------------ the enforcement check


@dataclass(frozen=True)
class Case:
    name: str
    host: str
    port: int
    must: Literal["connect", "refuse"]


def cases(t: TelemetrySettings, p: Plan) -> list[Case]:
    """What the probe tries (§3 "Proven live"): the backend must connect, everything else must not."""
    out: list[Case] = []
    d = p.destination
    if p.mechanism == "egress-proxy":
        proxy = destination(t.egress.proxy, proxy=True)
        assert isinstance(proxy, Destination)  # noqa: S101 - plan() refused anything else
        out.append(Case("proxy", proxy.host, proxy.port, "connect"))
        if d is not None:
            out.append(Case("direct, skipping the proxy", d.host, d.port, "refuse"))
    elif d is not None:
        out.append(Case("backend", d.host, d.port, "connect"))
    port = d.port if d is not None else 443
    out += [
        Case("another public host", OTHER_HOST, port, "refuse"),
        Case("a public IP literal", OTHER_IP, port, "refuse"),
        Case("the cloud metadata address", METADATA_ADDRESS, 80, "refuse"),
        Case("a pod in another namespace", OTHER_NAMESPACE_TARGET, 443, "refuse"),
    ]
    if d is not None and not d.in_cluster:
        out.insert(1, Case("the backend on another port", d.host, 8443 if port != 8443 else 9443, "refuse"))
    return out


def probe_script(checks: list[Case]) -> str:
    """A POSIX shell script for the probe pod: one `CASE <n> connected|refused` line per case. busybox nc,
    a 4 s timeout each; a case with no line is a failure (fail closed)."""
    lines = ["set -u"]
    for i, c in enumerate(checks):
        lines.append(
            f"if nc -z -w 4 {c.host} {c.port} >/dev/null 2>&1; then echo 'CASE {i} connected'; "
            f"else echo 'CASE {i} refused'; fi"
        )
    return "\n".join(lines)


def probe_pod(ns: str, name: str, labels: dict[str, str], image: str, script: str) -> dict[str, Any]:
    """The short-lived probe: the exporter's labels (so the same policies select it), `restricted` Pod Security,
    no service account token, bounded."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": ns,
            "labels": {**labels, MANAGED_BY: OURS, ROLE: "telemetry-probe"},
        },
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": 90,
            "automountServiceAccountToken": False,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [
                {
                    "name": "probe",
                    "image": image,
                    "command": ["sh", "-c", script],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "resources": {
                        "limits": {"cpu": "100m", "memory": "32Mi"},
                        "requests": {"cpu": "10m", "memory": "16Mi"},
                    },
                }
            ],
        },
    }


@dataclass
class Enforcement:
    ok: bool
    results: list[dict[str, Any]]
    problems: list[str]


def judge_enforcement(output: str, checks: list[Case]) -> Enforcement:
    """The probe's lines against the cases (pure). Every case must have its line; a must-connect that was
    refused, or a must-refuse that connected, fails the deploy."""
    got: dict[int, str] = {}
    for line in output.splitlines():
        m = re.fullmatch(r"CASE (\d+) (connected|refused)", line.strip())
        if m:
            got[int(m.group(1))] = m.group(2)
    results, problems = [], []
    for i, c in enumerate(checks):
        seen = got.get(i)
        passed = seen == ("connected" if c.must == "connect" else "refused")
        results.append({"case": c.name, "target": f"{c.host}:{c.port}", "must": c.must, "seen": seen, "passed": passed})
        if seen is None:
            problems.append(f"{c.name} ({c.host}:{c.port}): no answer from the probe")
        elif not passed:
            verb = "was refused" if c.must == "connect" else "connected"
            problems.append(f"{c.name} ({c.host}:{c.port}) {verb}")
    return Enforcement(not problems, results, problems)
