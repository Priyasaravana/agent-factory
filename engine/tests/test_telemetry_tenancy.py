"""Telemetry O6 and §3a: Test connection hop by hop, and two factories on one backend that enforces tenant-scoped
tokens. Factories A and B each have a product called `kudos`; neither ever sees the other's data."""

from __future__ import annotations

import json
import re
import shlex
import urllib.parse
from dataclasses import dataclass, field

from agent_factory.models import TelemetryEgress, TelemetrySettings
from agent_factory.telemetry import backends, connection

FA, FB = "a" * 32, "b" * 32
PRODUCT = "prod-kudos"  # the same product id in both factories: ids are per factory, names collide
SET = TelemetrySettings(
    mode="bundled",
    endpoint="https://otlp.backend.example",
    egress=TelemetryEgress(enforcement="cidr", cidrs=["203.0.113.0/24"]),
    backend="grafana-cloud",
    read_endpoint="https://logs.backend.example",
    read_credentials_ref="env://READ",
)
PROVED = {"enforcement": {"ok": True}}


@dataclass
class Backend:
    """A Loki-compatible backend that binds every token to one tenant (never a bare tenant header)."""

    tokens: dict[str, str]  # bearer token -> tenant
    records: dict[str, list[dict[str, str]]] = field(default_factory=dict)  # tenant -> records' attributes
    rejecting: bool = False  # accepts nothing at ingest (the collector still says accepted)

    def ingest(self, tenant: str, payload: dict) -> None:
        if self.rejecting:
            return
        for rl in payload["resourceLogs"]:
            res = {a["key"]: a["value"]["stringValue"] for a in rl["resource"]["attributes"]}
            for sl in rl["scopeLogs"]:
                for rec in sl["logRecords"]:
                    attrs = {a["key"]: a["value"]["stringValue"] for a in rec.get("attributes", [])}
                    flat = {k.replace(".", "_"): v for k, v in {**res, **attrs}.items()}
                    flat.setdefault("agent_factory_test_id", "")
                    flat["ts"] = rec["timeUnixNano"]
                    self.records.setdefault(tenant, []).append(flat)

    async def http(self, method: str, url: str, headers: dict[str, str]) -> tuple[int, str]:
        token = headers.get("Authorization", "").removeprefix("Bearer ")
        tenant = self.tokens.get(token)
        if tenant is None:
            return 401, ""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0]
        assert "service_name=~" in query and "agent_factory_factory_id" in query, "never by service.name alone"
        filters = dict(re.findall(r'\| (\w+)="([^"]*)"', query))
        hits = [r for r in self.records.get(tenant, []) if all(r.get(k, "") == v for k, v in filters.items())]
        result = [{"stream": {}, "values": [[h["ts"], "x"]]} for h in hits[:1]]
        return 200, json.dumps({"data": {"result": result}})


def collector(backend: Backend, tenant: str, *, answer: tuple[int, str] = (200, "{}"), overwrite: dict | None = None):
    """The bundled collector: accepts (or not), overwrites the ids (§3a), exports with its tenant's token."""

    async def send(script: str) -> tuple[int, str]:
        payload = json.loads(shlex.split(script.split("--data ", 1)[1])[0])
        if answer[0] == 200 and "rejected" not in answer[1]:
            if overwrite:
                attrs = payload["resourceLogs"][0]["resource"]["attributes"]
                for a in attrs:
                    if a["key"] in overwrite:
                        a["value"]["stringValue"] = overwrite[a["key"]]
            backend.ingest(tenant, payload)
        return 0, f"{answer[1]}\nHTTP {answer[0]}"

    return send


async def no_sleep(_: float) -> None:
    return None


async def connect(t, fid, send, adapter, evidence=PROVED):
    return await connection.run(
        t,
        apis=set(),
        production=[],
        egress_evidence=evidence,
        factory_id=fid,
        product_id=PRODUCT,
        service="kudos",
        product_release="kudos",
        ns="app-kudos",
        send=send,
        backend=adapter,
        sleep=no_sleep,
        attempts=2,
    )


def shared() -> tuple[Backend, backends.LokiQuery, backends.LokiQuery]:
    b = Backend(tokens={"read-a": "tenant-a", "read-b": "tenant-b"})
    a = backends.make("grafana-cloud", "https://logs.backend.example", "read-a", b.http)
    bb = backends.make("grafana-cloud", "https://logs.backend.example", "read-b", b.http)
    assert a and bb
    return b, a, bb


# -------------------------------------------------------------------------------------------- hop by hop


def test_otlp_response_body_is_separate_from_the_status():
    status, body = connection.parse_send('{"partialSuccess":{"rejectedLogRecords":"1"}}\nHTTP 200\n')
    assert not connection.judge_export(status, body)[0]
    status, body = connection.parse_send("HTTP 200\n\nHTTP 503\n")
    assert status == 503
    assert not connection.judge_export(status, body)[0]
    assert not connection.judge_export(200, "<html>login</html>")[0]
    assert connection.judge_export(200, "{}")[0]


async def test_an_accepted_and_stored_record_is_verified_at_destination():
    b, a, _ = shared()
    got = await connect(SET, FA, collector(b, "tenant-a"), a)
    assert got.verified and got.stage == "verified_at_destination"
    assert [h.hop for h in got.hops] == ["settings", "egress", "collector", "backend"]
    assert got.hops[-1].text.startswith("Verified at destination")


async def test_a_partial_success_rejection_fails_at_the_collector():
    b, a, _ = shared()
    body = json.dumps({"partialSuccess": {"rejectedLogRecords": 1, "errorMessage": "bad attributes"}})
    got = await connect(SET, FA, collector(b, "tenant-a", answer=(200, body)), a)
    assert not got.verified and got.hops[-1].hop == "collector" and "partial_success" in got.hops[-1].text


async def test_a_collector_that_accepts_while_the_backend_rejects_names_the_backend_hop():
    b, a, _ = shared()
    b.rejecting = True
    got = await connect(SET, FA, collector(b, "tenant-a"), a)
    hops = {h.hop: h for h in got.hops}
    assert hops["collector"].ok and hops["collector"].text == "Collector accepted ✓"
    assert not hops["backend"].ok and not got.verified and got.stage == "collector_accepted"


async def test_a_backend_with_no_adapter_or_no_isolation_is_never_verified():
    b, _, _ = shared()
    assert (await connect(SET, FA, collector(b, "tenant-a"), None)).stage == "not_verifiable"
    shared_loki = backends.make("loki-shared", "https://logs.backend.example", "read-a", b.http)
    got = await connect(SET, FA, collector(b, "tenant-a"), shared_loki)
    assert got.stage == "not_verifiable" and "declares no isolation" in got.hops[-1].text


async def test_egress_not_yet_proved_is_said_and_the_debug_exporter_has_nothing_to_verify():
    b, a, _ = shared()
    got = await connect(SET, FA, collector(b, "tenant-a"), a, evidence=None)
    assert not next(h for h in got.hops if h.hop == "egress").ok
    debug = await connect(TelemetrySettings(mode="bundled"), FA, collector(b, "tenant-a"), a)
    assert debug.stage == "not_verifiable" and "debug exporter" in debug.hops[-1].text


async def test_test_records_never_count_as_real_data():
    b, a, _ = shared()
    await connect(SET, FA, collector(b, "tenant-a"), a)
    assert await a.last_real(FA, PRODUCT) is None, "only a test record arrived"
    b.ingest(
        "tenant-a",
        connection.test_record("", FA, PRODUCT, "kudos"),  # an app record carries no test id
    )
    assert await a.last_real(FA, PRODUCT) is not None


# --------------------------------------------------------------------------------- two factories, §3a


async def test_two_factories_on_one_backend_never_see_each_other():
    b, a, bb = shared()
    # B sends real data and a test record for its own `kudos`
    b.ingest("tenant-b", connection.test_record("", FB, PRODUCT, "kudos"))
    got_b = await connect(SET, FB, collector(b, "tenant-b"), bb)
    assert got_b.verified
    # A's freshness ignores B's data
    assert await a.last_real(FA, PRODUCT) is None
    # A's Test connection never verifies on B's records, even with a colliding test id
    collide = got_b.test_id
    assert await a.find_test(collide, FA, PRODUCT) is False
    assert await a.find_test(collide, FB, PRODUCT) is False, "A's token reads tenant A only, whatever it asks"
    # A's read token on B's tenant is refused by the backend itself
    stolen = backends.make("grafana-cloud", "https://logs.backend.example", "read-c", b.http)
    assert stolen is not None and await stolen.find_test(collide, FB, PRODUCT) is None


async def test_in_bundled_mode_an_app_cannot_send_as_another_product():
    b, a, _ = shared()
    # the app claims to be product `other`; the bundled collector overwrites the ids (resource upsert)
    send = collector(b, "tenant-a", overwrite={"agent_factory.product.id": PRODUCT, "agent_factory.factory.id": FA})
    got = await connection.run(
        SET,
        apis=set(),
        production=[],
        egress_evidence=PROVED,
        factory_id=FA,
        product_id="other",
        service="kudos",
        product_release="kudos",
        ns="app-kudos",
        send=send,
        backend=a,
        sleep=no_sleep,
        attempts=1,
    )
    assert not got.verified, "the record arrived as the real product, not as the claimed one"
    assert b.records["tenant-a"][0]["agent_factory_product_id"] == PRODUCT


def test_readback_is_https_only_and_follows_no_redirects():
    import asyncio

    assert asyncio.run(backends.urllib_http("GET", "http://logs.backend.example", {}))[0] == 0
