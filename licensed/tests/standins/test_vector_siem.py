# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""SIEM delivery (ADR-0053) to Vector: HTTPS NDJSON, Splunk HEC and syslog over TLS, each a real collector that
parses what the factory sends on its own terms. Every line must arrive byte for byte, in order, with the chain
intact, so `agent-factory-siem verify` holds over what the collector kept."""

from __future__ import annotations

import time

import pytest

from agent_factory_licensed import siem
from agent_factory_licensed.siem import delivery


def _record(folder, n: int) -> list[str]:
    sink = siem.AuditFile(folder)
    for i in range(n):
        sink.emit({"kind": "change.status", "change_id": f"c{i}", "to_status": "running", "note": f"é ü {i}"})
    return [ln for f in sorted(folder.glob("audit-*.jsonl")) for ln in f.read_text().splitlines() if ln.strip()]


def _received(path, want: int, seconds: float = 15) -> list[str]:
    deadline = time.monotonic() + seconds
    lines: list[str] = []
    while time.monotonic() < deadline:
        lines = path.read_text().splitlines() if path.exists() else []
        if len(lines) >= want:
            return lines
        time.sleep(0.2)
    return lines


@pytest.mark.parametrize(
    "dest, env",
    [
        (
            "ndjson",
            lambda v, ca: {
                "AGENT_FACTORY_SIEM_HTTP_URL": f"https://localhost:{v['ports']['ndjson']}/",
                "AGENT_FACTORY_SIEM_HTTP_FORMAT": "ndjson",
                "AGENT_FACTORY_SIEM_HTTP_CA_FILE": ca,
            },
        ),
        (
            "hec",
            lambda v, ca: {
                "AGENT_FACTORY_SIEM_HTTP_URL": f"https://localhost:{v['ports']['hec']}/services/collector/event",
                "AGENT_FACTORY_SIEM_HTTP_FORMAT": "splunk-hec",
                "AGENT_FACTORY_SIEM_HTTP_TOKEN": v["token"],
                "AGENT_FACTORY_SIEM_HTTP_CA_FILE": ca,
            },
        ),
        (
            "syslog",
            lambda v, ca: {
                "AGENT_FACTORY_SIEM_SYSLOG": f"localhost:{v['ports']['syslog']}",
                "AGENT_FACTORY_SIEM_SYSLOG_CA_FILE": ca,
            },
        ),
    ],
)
def test_every_line_arrives_byte_for_byte_in_order(vector, tls, tmp_path, dest, env):
    folder = tmp_path / "audit"
    record = _record(folder, 25)
    (transport,) = delivery.transports_from_env(env(vector, str(tls["ca"])))
    fwd = delivery.Forwarder(folder, transport, grants=lambda: True)
    assert fwd.deliver_once() == 25, fwd.load()
    got = _received(vector["out"][dest], 25)
    # RFC 5424 marks a UTF-8 MSG with a BOM; a syslog collector keeps it in the message, the verifier drops it
    stored = [ln.removeprefix("\ufeff") for ln in got] if dest == "syslog" else got
    assert stored == record, f"{dest}: {len(got)} of {len(record)} lines, first difference shown by pytest"
    cur = fwd.load()
    assert cur.seq == 25 and cur.consecutive_failures == 0 and cur.last_error == ""
    # what the collector kept, exactly as stored, passes the export check against the factory's own record
    ok, why = siem.verify_export(got, from_genesis=True, record=folder)
    assert ok, why


def test_hec_with_a_wrong_token_is_refused_and_the_cursor_stays(vector, tls, tmp_path):
    folder = tmp_path / "audit"
    _record(folder, 3)
    transport = delivery.HttpsTransport(
        f"https://localhost:{vector['ports']['hec']}/services/collector/event",
        "splunk-hec",
        "wrong-token",
        str(tls["ca"]),
    )
    fwd = delivery.Forwarder(folder, transport, grants=lambda: True)
    assert fwd.deliver_once() == 0
    cur = fwd.load()
    assert cur.seq == 0 and cur.consecutive_failures == 1 and cur.last_error.startswith("HTTP 4")
    assert "wrong-token" not in cur.last_error


def test_a_collector_whose_certificate_is_not_trusted_gets_nothing(vector, tmp_path, monkeypatch):
    import certifi

    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())  # the public CAs only: the session CA is not among them
    folder = tmp_path / "audit"
    _record(folder, 2)
    transport = delivery.HttpsTransport(f"https://localhost:{vector['ports']['ndjson']}/", "ndjson")  # system CAs
    fwd = delivery.Forwarder(folder, transport, grants=lambda: True)
    assert fwd.deliver_once() == 0 and fwd.load().last_error.startswith("unreachable")
