"""The bundled collector and the pods' OTLP environment (O4; pure).

plans/telemetry-standards.md §3, "Bundled-mode topology" and "Least privilege". In `bundled` mode the engine
installs one collector per product, a **factory-owned release** of the chart in
`cluster/charts/telemetry-collector` (never the pack's chart, never edited by an agent), with values the
engine writes here. It receives OTLP from the product's pods only, scrapes the product's Service at the
pack's own metrics path, **overwrites** the factory and product ids on everything it receives (an app can't
send as another product, §3a), and exports over TLS with credentials read from a Secret by reference.

`chart_problems` is the chart check: it fails on any departure from the least-privilege profile in what the
chart renders, so a values change can never relax it silently.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

from agent_factory.models import TelemetrySettings
from agent_factory.telemetry.egress import COLLECTOR_LABELS, Destination, destination

RELEASE_SUFFIX = "-telemetry"
SECRET_NAME = "agent-factory-telemetry-credentials"  # noqa: S105 - a Secret's name, not a value
TOKEN_ENV = "AF_TELEMETRY_TOKEN"  # noqa: S105 - the Secret's key, read into the collector's environment
OTLP_GRPC, OTLP_HTTP = 4317, 4318


def release_name(product_release: str) -> str:
    """The collector's Helm release, beside the product's (63 characters at most)."""
    return f"{product_release}{RELEASE_SUFFIX}"[:53]


def service_host(product_release: str, ns: str) -> str:
    return f"{release_name(product_release)}.{ns}.svc.cluster.local"


def config(
    t: TelemetrySettings,
    *,
    factory_id: str,
    product_id: str,
    scrape_target: str,
    metrics_path: str,
) -> dict[str, Any]:
    """The collector's configuration (pure). Credentials appear only as `${env:…}`."""
    resource = {
        "attributes": [
            {"key": "agent_factory.factory.id", "value": factory_id, "action": "upsert"},
            {"key": "agent_factory.product.id", "value": product_id, "action": "upsert"},
        ]
    }
    exporters: dict[str, Any]
    if t.endpoint:
        dest = destination(t.endpoint, t.protocol)
        if not isinstance(dest, Destination):
            raise ValueError(dest)
        headers = {t.credentials_header: f"${{env:{TOKEN_ENV}}}"} if t.credentials_ref else {}
        name = "otlp" if t.protocol == "grpc" else "otlphttp"
        exporter: dict[str, Any] = {"endpoint": t.endpoint, "tls": {"insecure": False}}
        if headers:
            exporter["headers"] = headers
        exporter["sending_queue"] = {"enabled": True, "queue_size": 1000}
        exporter["retry_on_failure"] = {"enabled": True, "max_elapsed_time": "300s"}
        exporters = {name: exporter}
    else:
        name = "debug"
        exporters = {"debug": {"verbosity": "basic"}}
    processors = {
        "memory_limiter": {"check_interval": "1s", "limit_percentage": 80, "spike_limit_percentage": 20},
        "resource": resource,
        "batch": {"send_batch_size": 512, "timeout": "5s"},
    }
    chain = ["memory_limiter", "resource", "batch"]
    return {
        "receivers": {
            "otlp": {
                "protocols": {
                    "grpc": {"endpoint": f"${{env:MY_POD_IP}}:{OTLP_GRPC}"},
                    "http": {"endpoint": f"${{env:MY_POD_IP}}:{OTLP_HTTP}"},
                }
            },
            "prometheus": {
                "config": {
                    "scrape_configs": [
                        {
                            "job_name": "product",
                            "scrape_interval": "30s",
                            "metrics_path": metrics_path,
                            "static_configs": [{"targets": [scrape_target]}],
                        }
                    ]
                }
            },
        },
        "processors": processors,
        "exporters": exporters,
        "extensions": {},
        "service": {
            "telemetry": {"logs": {"level": "warn"}},
            "pipelines": {
                "logs": {"receivers": ["otlp"], "processors": chain, "exporters": [name]},
                "traces": {"receivers": ["otlp"], "processors": chain, "exporters": [name]},
                "metrics": {"receivers": ["otlp", "prometheus"], "processors": chain, "exporters": [name]},
            },
        },
    }


def values(
    t: TelemetrySettings,
    *,
    image: str,
    factory_id: str,
    product_id: str,
    product_release: str,
    product_port: int,
    metrics_path: str,
    ns: str,
) -> dict[str, Any]:
    """The chart's values (pure): image by digest, the config, the Secret by name only."""
    repo, _, digest = image.partition("@")
    cfg = config(
        t,
        factory_id=factory_id,
        product_id=product_id,
        scrape_target=f"{product_release}.{ns}.svc.cluster.local:{product_port}",
        metrics_path=metrics_path,
    )
    return {
        "image": {"reference": f"{repo}@{digest}"},
        "config": yaml.safe_dump(cfg, sort_keys=False),
        "credentialsSecret": SECRET_NAME if (t.endpoint and t.credentials_ref) else "",
        "credentialsKey": TOKEN_ENV,
        "factoryId": factory_id,
        "productId": product_id,
        "selector": dict(COLLECTOR_LABELS),
    }


def pod_env(
    t: TelemetrySettings | None, *, factory_id: str, product_id: str, ns: str, product_release: str, service: str
) -> dict[str, str]:
    """The `OTEL_*` environment the engine gives the product's pods (pure); the only telemetry the app's chart
    carries. Empty for off: the SDKs stay quiet. The ids come from the engine, never the app."""
    if t is None or t.mode == "off":
        return {}
    attrs = f"agent_factory.factory.id={factory_id},agent_factory.product.id={product_id}"
    env = {"OTEL_SERVICE_NAME": service, "OTEL_RESOURCE_ATTRIBUTES": attrs, "TELEMETRY_LOGS_INGEST": "otlp"}
    if t.mode == "bundled":
        env["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://{service_host(product_release, ns)}:{OTLP_HTTP}"
        env["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"
        env["OTEL_METRICS_EXPORTER"] = "none"  # the collector scrapes the pack's metrics path instead
    else:
        assert t.endpoint  # noqa: S101 - the plan refuses existing without one
        env["OTEL_EXPORTER_OTLP_ENDPOINT"] = t.endpoint
        env["OTEL_EXPORTER_OTLP_PROTOCOL"] = t.protocol
        env["OTEL_METRICS_EXPORTER"] = "otlp" if t.metrics_delivery == "push" else "none"
    return env


def scrape_annotations(metrics_path: str, port: int) -> dict[str, str]:
    """`existing` + `org-scrape`: where the organisation's collector reads the product, at the pack's path."""
    return {"prometheus.io/scrape": "true", "prometheus.io/path": metrics_path, "prometheus.io/port": str(port)}


# ------------------------------------------------------------------------------------------- the chart check

_CREDENTIAL = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9._~+/=-]{12,}|basic\s+[A-Za-z0-9+/=]{12,}|glc_[A-Za-z0-9=_-]{10,}|"
    r"(api[_-]?key|token|password|secret)\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{12,})"
)


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def chart_problems(rendered: str) -> list[str]:
    """What departs from the collector's least-privilege profile in a rendered chart (pure); empty when nothing."""
    try:
        docs = [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]
    except yaml.YAMLError:
        return ["the collector chart did not render readable YAML"]
    problems: list[str] = []
    kinds = {d.get("kind") for d in docs}
    if "Deployment" not in kinds:
        problems.append("no collector Deployment")
    if "DaemonSet" in kinds:
        problems.append("a DaemonSet: the collector is one Deployment in the product's namespace, never node-level")
    ingress = [
        d
        for d in docs
        if d.get("kind") == "NetworkPolicy" and "Ingress" in (_dict(d.get("spec")).get("policyTypes") or [])
    ]
    if not ingress:
        problems.append("no ingress NetworkPolicy: OTLP must be allowed only from the product's own pods")
    for d in docs:
        kind, name = d.get("kind"), _dict(d.get("metadata")).get("name")
        if kind in ("Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding"):
            problems.append(f"{kind} {name}: the collector needs no Kubernetes API access")
        if kind == "ConfigMap":
            text = "\n".join(str(v) for v in _dict(d.get("data")).values())
            if re.search(r"insecure:\s*true", text):
                problems.append(f"ConfigMap {name}: an exporter with insecure: true")
            if _CREDENTIAL.search(text):
                problems.append(f"ConfigMap {name}: a literal credential; use the Secret by reference")
        if kind != "Deployment":
            continue
        pod = _dict(_dict(_dict(d.get("spec")).get("template")).get("spec"))
        if pod.get("hostNetwork") or pod.get("hostPID") or pod.get("hostIPC"):
            problems.append(f"Deployment {name}: host namespaces")
        if pod.get("automountServiceAccountToken") is not False:
            problems.append(f"Deployment {name}: the service account token is mounted")
        if any("hostPath" in _dict(v) for v in pod.get("volumes") or []):
            problems.append(f"Deployment {name}: a hostPath volume")
        psc = _dict(pod.get("securityContext"))
        if psc.get("runAsNonRoot") is not True:
            problems.append(f"Deployment {name}: not runAsNonRoot")
        if _dict(psc.get("seccompProfile")).get("type") != "RuntimeDefault":
            problems.append(f"Deployment {name}: seccomp is not RuntimeDefault")
        for c in pod.get("containers") or []:
            cd = _dict(c)
            sc = _dict(cd.get("securityContext"))
            cname = cd.get("name")
            if sc.get("allowPrivilegeEscalation") is not False:
                problems.append(f"container {cname}: allowPrivilegeEscalation is not false")
            if sc.get("readOnlyRootFilesystem") is not True:
                problems.append(f"container {cname}: the root filesystem is writable")
            if "ALL" not in (_dict(sc.get("capabilities")).get("drop") or []):
                problems.append(f"container {cname}: capabilities are not all dropped")
            if sc.get("privileged"):
                problems.append(f"container {cname}: privileged")
            limits = _dict(_dict(cd.get("resources")).get("limits"))
            if not ("memory" in limits and "cpu" in limits):
                problems.append(f"container {cname}: no CPU and memory limits")
            if any(_dict(p).get("hostPort") for p in cd.get("ports") or []):
                problems.append(f"container {cname}: a host port")
            image = str(cd.get("image") or "")
            if "@sha256:" not in image:
                problems.append(f"container {cname}: the image is not pinned by digest")
            for e in cd.get("env") or []:
                ed = _dict(e)
                if "value" in ed and _CREDENTIAL.search(f"{ed.get('name')}={ed.get('value')}"):
                    problems.append(f"container {cname}: a literal credential in env {ed.get('name')}")
    return problems
