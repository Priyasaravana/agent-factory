"""Logs, metrics and traces on open standards, for the factory itself (plans/telemetry-standards.md).

- `logs`: JSON lines on the log contract (stdout), and the OTLP logs bridge when asked for (O1, O2);
- `metrics`: the factory's Prometheus metrics, `GET /api/metrics` (O2);
- `traces`: change → station → agent call → tool call with `gen_ai.*` conventions (O3);
- `redact`: the boundary every exported value passes (§2).

Export is off by default and on with the standard `OTEL_*` variables. The factory's identity on
every signal is `agent_factory.factory.id`: generated once, at the first start, and kept in the
state store's meta; never chosen by a person, a chart or an app (§3a).
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import Any

from agent_factory.telemetry import logs, traces
from agent_factory.telemetry.metrics import METRICS

FACTORY_ID_META = "factory_id"

__all__ = ["METRICS", "factory_id", "logs", "start", "stop", "traces"]


def factory_id(store: Any) -> str:
    """This factory's telemetry identity (32 hex characters), made once and kept."""
    current = store.get_meta(FACTORY_ID_META)
    if current:
        return str(current)
    new = uuid.uuid4().hex
    store.set_meta(FACTORY_ID_META, new)
    return str(store.get_meta(FACTORY_ID_META) or new)


def resource(fid: str) -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    try:
        ver = version("agent-factory")
    except PackageNotFoundError:
        ver = "unknown"
    out = {"service.name": "agent-factory", "service.version": ver, "agent_factory.factory.id": fid}
    if env := os.environ.get("AGENT_FACTORY_ENVIRONMENT"):
        out["deployment.environment.name"] = env
    return out


def start(store: Any) -> logs.OtlpBridge | None:
    """At engine start: the factory id on every log line, spans made (exported if configured), and the
    changes gauges reading the store. Returns the lifespan-owned log bridge."""
    fid = factory_id(store)
    logs.RESOURCE.clear()
    logs.RESOURCE.update(resource(fid))
    traces.install(traces.build_provider(logs.RESOURCE), persist_roots=traces.export_enabled())
    from agent_factory.models import TERMINAL, ChangeStatus

    live = {s for s in ChangeStatus if s not in TERMINAL}
    METRICS.watch_changes(lambda: (str(c.status) for c in store.changes_with_status(live)))
    if not logs.bridge_enabled():
        return None
    bridge = logs.OtlpBridge(resource=logs.RESOURCE)
    logging.getLogger().addHandler(bridge)
    return bridge


def stop(bridge: logs.OtlpBridge | None) -> None:
    try:
        traces.shutdown()
    finally:
        if bridge is not None:
            logging.getLogger().removeHandler(bridge)
            bridge.close()
