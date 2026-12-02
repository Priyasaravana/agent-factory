"""Test connection (O6, plans/telemetry-standards.md §6): hop by hop, never more than it proved.

1. **settings**: the plan is accepted (`egress.plan`);
2. **egress**: the last deploy's live enforcement check (`telemetry-egress.json`), or "not proved yet";
3. **collector**: a test log record (OTLP/JSON, carrying `agent_factory.test_id`) sent from a short-lived pod in
   the product's namespace, the way the app sends; accepted only on 2xx **and** no `partial_success` rejection;
4. **backend**: the adapter's own query finds the record for this factory and product. Only then is the
   result "Verified at destination". A backend with no adapter, or one without declared isolation, stops at
   "Collector accepted" and says why; a collector that accepts while the backend rejects names the backend hop.

The last test is recorded apart from real data, and test records never count as real data (`last_real`).
"""

from __future__ import annotations

import json
import shlex
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from agent_factory.models import TelemetryHop, TelemetrySettings, TelemetryTestResult
from agent_factory.telemetry import collector, egress
from agent_factory.telemetry.backends import LokiQuery

# (script) -> (exit status, output): runs the script in a short-lived pod in the product's namespace
Send = Callable[[str], Awaitable[tuple[int, str]]]
Sleep = Callable[[float], Awaitable[None]]


def test_record(test_id: str, factory_id: str, product_id: str, service: str) -> dict[str, Any]:
    """One OTLP/JSON log record that says it is a test (pure)."""
    now = str(time.time_ns())

    def kv(k: str, v: str) -> dict[str, Any]:
        return {"key": k, "value": {"stringValue": v}}

    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        kv("service.name", service),
                        kv("agent_factory.factory.id", factory_id),
                        kv("agent_factory.product.id", product_id),
                    ]
                },
                "scopeLogs": [
                    {
                        "scope": {"name": "agent-factory.test-connection"},
                        "logRecords": [
                            {
                                "timeUnixNano": now,
                                "severityNumber": 9,
                                "severityText": "INFO",
                                "body": {"stringValue": "agent-factory test connection"},
                                "attributes": [kv("agent_factory.test_id", test_id)],
                            }
                        ],
                    }
                ],
            }
        ]
    }


def judge_export(status: int, body: str) -> tuple[bool, str]:
    """An OTLP/HTTP export's answer (pure): accepted only on 2xx with nothing rejected."""
    if not 200 <= status < 300:
        return False, f"the collector answered HTTP {status}" if status else "the collector could not be reached"
    try:
        doc = json.loads(body) if body.strip() else {}
        if not isinstance(doc, dict):
            raise ValueError("expected an OTLP response object")
        partial = doc.get("partialSuccess") or doc.get("partial_success") or {}
        rejected = int(partial.get("rejectedLogRecords") or partial.get("rejected_log_records") or 0)
    except (ValueError, TypeError, AttributeError):
        return False, "the collector returned an unreadable OTLP response"
    if rejected:
        why = str(partial.get("errorMessage") or partial.get("error_message") or "")[:200]
        return (
            False,
            f"the collector rejected the record (partial_success: {rejected} rejected{': ' + why if why else ''})",
        )
    return True, "the collector accepted the record"


def send_script(url: str, payload: dict[str, Any]) -> str:
    """curl in the probe pod: POST the record, print the body followed by the status."""
    body = shlex.quote(json.dumps(payload))
    return (
        f"status=$(curl -sS -m 10 -o /tmp/answer -w '%{{http_code}}' -H 'Content-Type: application/json' "
        f"--data {body} {shlex.quote(url)}) || exit 1; "
        "cat /tmp/answer; printf '\nHTTP %s\n' \"$status\""
    )


def parse_send(output: str) -> tuple[int, str]:
    """(status, body) from the final status line of the probe output."""
    body, sep, status = output.rstrip("\r\n").rpartition("\nHTTP ")
    return (int(status), body) if sep and len(status) == 3 and status.isascii() and status.isdigit() else (0, "")


def logs_url(t: TelemetrySettings, product_release: str, ns: str) -> str | None:
    """Where the app's logs go over OTLP/HTTP: the bundled collector, or the organisation's endpoint."""
    if t.mode == "bundled":
        return f"http://{collector.service_host(product_release, ns)}:{collector.OTLP_HTTP}/v1/logs"
    if t.mode == "existing" and t.endpoint and t.protocol == "http/protobuf":
        return t.endpoint.rstrip("/") + "/v1/logs"
    return None


async def run(
    t: TelemetrySettings | None,
    *,
    apis: set[str],
    production: list[str],
    egress_evidence: dict[str, Any] | None,
    factory_id: str,
    product_id: str,
    service: str,
    product_release: str,
    ns: str,
    send: Send,
    backend: LokiQuery | None,
    sleep: Sleep,
    attempts: int = 6,
) -> TelemetryTestResult:
    test_id = uuid.uuid4().hex
    hops: list[TelemetryHop] = []
    now = datetime.now(UTC)

    def done(stage: str, verified: bool = False) -> TelemetryTestResult:
        return TelemetryTestResult(verified=verified, stage=stage, hops=hops, test_id=test_id, at=now)  # type: ignore[arg-type]

    if t is None or t.mode == "off":
        hops.append(TelemetryHop(hop="settings", ok=False, text="telemetry is off for this product"))
        return done("not_set_up")
    p = egress.plan(t, apis or {m.api for m in egress.MECHANISMS.values() if m.api}, production)
    if not p.ok:
        hops.append(TelemetryHop(hop="settings", ok=False, text=p.refusal))
        return done("refused")
    hops.append(
        TelemetryHop(hop="settings", ok=True, text=f"{t.mode} mode, {p.mechanism or 'debug exporter'} ({p.tier})")
    )
    enforcement = (egress_evidence or {}).get("enforcement") or {}
    if enforcement.get("ok"):
        hops.append(TelemetryHop(hop="egress", ok=True, text="egress proved live at the last deploy"))
    else:
        hops.append(
            TelemetryHop(hop="egress", ok=False, text="egress not proved yet: it is proved live at the next deploy")
        )
    url = logs_url(t, product_release, ns)
    if url is None:
        hops.append(TelemetryHop(hop="collector", ok=False, text="gRPC endpoints are tested at deploy only"))
        return done("refused")
    code, output = await send(send_script(url, test_record(test_id, factory_id, product_id, service)))
    status, body = parse_send(output) if code == 0 else (0, "")
    ok, why = judge_export(status, body)
    hops.append(TelemetryHop(hop="collector", ok=ok, text="Collector accepted ✓" if ok else why))
    if not ok:
        return done("refused")
    if t.mode == "bundled" and not t.endpoint:
        hops.append(TelemetryHop(hop="backend", ok=False, text="debug exporter: nothing leaves, nothing to verify"))
        return done("not_verifiable")
    if backend is None:
        hops.append(
            TelemetryHop(hop="backend", ok=False, text="no query adapter for this backend: not verifiable from here")
        )
        return done("not_verifiable")
    if backend.isolation is None:
        hops.append(
            TelemetryHop(
                hop="backend",
                ok=False,
                text=f"{backend.name} declares no isolation (tenant-scoped read token or a dedicated destination): "
                "the factory never reads back from it",
            )
        )
        return done("not_verifiable")
    for i in range(attempts):
        found = await backend.find_test(test_id, factory_id, product_id)
        if found is None:
            hops.append(
                TelemetryHop(hop="backend", ok=False, text=f"{backend.name} refused the query or could not be read")
            )
            return done("collector_accepted")
        if found:
            hops.append(TelemetryHop(hop="backend", ok=True, text=f"Verified at destination ({backend.name})"))
            return done("verified_at_destination", verified=True)
        if i < attempts - 1:
            await sleep(5)
    hops.append(TelemetryHop(hop="backend", ok=False, text=f"the record did not arrive at {backend.name}"))
    return done("collector_accepted")
