"""The factory's own metrics, in Prometheus text format at `GET /api/metrics` (telemetry plan §5, O2).

One registry per process (never prometheus_client's global one, so tests and imports stay
independent). Every label comes from a fixed or vetted set: station handlers (`HANDLER_INFO`),
change statuses, model families and built-in agent roles. No label carries free text, an id, a
user or a value from a request (§4).

Changes running, queued and waiting are read from the state store at scrape time, so a restart
doesn't reset them; counters (agent calls, cost, denials, gateway spend, redaction failures) count
from the process start, as Prometheus counters do.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
AGENT_ROLES = frozenset(
    {
        "architect",
        "assessor",
        "checker",
        "designer",
        "developer",
        "devops",
        "intake",
        "repo-developer",
        "repo-reviewer",
        "retro",
        "reviewer",
        "suggest",
        "verifier",
    }
)
MODEL_FAMILIES = ("haiku", "sonnet", "opus")
WAITING = {
    "paused_limits": "limits",  # a model usage window or a throttle
    "held": "person",
    "needs_input": "person",
    "awaiting_approval": "person",
    "awaiting_risk_approval": "person",
    "interrupted": "restart",
}
STATION_BUCKETS = (1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200)
SIGNALS = ("logs", "traces", "metrics")


def label(value: Any, allowed: Iterable[str]) -> str:
    """Only labels from a finite set reach the registry."""
    return value if isinstance(value, str) and value in allowed else "other"


def model_label(value: Any) -> str:
    """Map CLI aliases and versioned Claude models to a fixed set of families."""
    if isinstance(value, str):
        for family in MODEL_FAMILIES:
            if value in (family, f"claude-{family}") or value.startswith(f"claude-{family}-"):
                return family
    return "other"


class _Changes(Collector):
    """Changes by status, and those waiting by why, read from the store at scrape time."""

    def __init__(self, source: Callable[[], Iterable[str]] | None = None) -> None:
        self.source = source

    def collect(self) -> Iterable[GaugeMetricFamily]:
        from agent_factory.models import TERMINAL, ChangeStatus

        counts = {s.value: 0 for s in ChangeStatus if s not in TERMINAL}  # now: stopped changes aren't a level
        if self.source is not None:
            for status in self.source():
                if status in counts:
                    counts[status] += 1
        g = GaugeMetricFamily(
            "agent_factory_changes", "Changes not yet stopped, in each status, now", labels=["status"]
        )
        for status, n in counts.items():
            g.add_metric([status], n)
        yield g
        w = GaugeMetricFamily(
            "agent_factory_changes_waiting", "Changes waiting, now, by what they wait for", labels=["reason"]
        )
        for reason in sorted(set(WAITING.values())):
            w.add_metric([reason], sum(n for s, n in counts.items() if WAITING.get(s) == reason))
        yield w


class FactoryMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        r = self.registry
        self.changes = _Changes()
        r.register(self.changes)
        self.station_seconds = Histogram(
            "agent_factory_station_duration_seconds",
            "How long a station ran, by its handler and outcome",
            ["handler", "outcome"],
            buckets=STATION_BUCKETS,
            registry=r,
        )
        self.agent_calls = Counter(
            "agent_factory_agent_calls",
            "Agent calls, by role, model and outcome",
            ["role", "model", "outcome"],
            registry=r,
        )
        self.agent_cost = Counter(
            "agent_factory_agent_cost_usd",
            "Agent spend on the factory's meter (its price book), US dollars",
            ["model"],
            registry=r,
        )
        self.agent_tokens = Counter(
            "agent_factory_agent_tokens", "Agent tokens, by model and type", ["model", "type"], registry=r
        )
        self.gateway_spend = Counter(
            "agent_factory_gateway_spend_usd", "Agent spend on the model gateway's meter, US dollars", registry=r
        )
        self.denials = Counter(
            "agent_factory_guardrail_denials", "Tool uses a guardrail refused, by agent role", ["role"], registry=r
        )
        self.redaction_failures = Counter(
            "telemetry_redaction_failures",
            "Telemetry records dropped because redaction failed or met a value it could not vet",
            ["signal"],
            registry=r,
        )
        self.log_export_failures = Counter(
            "agent_factory_log_export_failures",
            "Factory log records rejected by the OTLP logging bridge",
            registry=r,
        )
        for s in SIGNALS:  # present from the start, so an alert on an increase works from zero
            self.redaction_failures.labels(s)

    def watch_changes(self, source: Callable[[], Iterable[str]]) -> None:
        """Where the changes gauges read statuses from (the state store)."""
        self.changes.source = source

    def station(self, handler: str, outcome: str, seconds: float) -> None:
        from agent_factory.models import StationOutcome
        from agent_factory.workflow import HANDLER_INFO

        self.station_seconds.labels(
            label(handler, HANDLER_INFO), label(outcome, (*StationOutcome, "cancelled"))
        ).observe(max(0.0, seconds))

    def agent_call(self, summary: dict[str, Any]) -> None:
        role, model = label(summary.get("role"), AGENT_ROLES), model_label(summary.get("model"))
        self.agent_calls.labels(role, model, "ok" if summary.get("ok") else "failed").inc()
        self.agent_cost.labels(model).inc(max(0.0, float(summary.get("cost_usd") or 0.0)))
        for m, u in (summary.get("usage") or {}).items():
            for kind in ("input", "output", "cache_read", "cache_write"):
                if (n := float((u or {}).get(kind) or 0.0)) > 0:
                    self.agent_tokens.labels(model_label(m), kind).inc(n)
        spend = (summary.get("gateway") or {}).get("spend_usd")
        if isinstance(spend, int | float) and spend > 0:
            self.gateway_spend.inc(float(spend))

    def denied(self, role: str) -> None:
        self.denials.labels(label(role, AGENT_ROLES)).inc()

    def redaction_failed(self, signal: str) -> None:
        self.redaction_failures.labels(signal if signal in SIGNALS else "other").inc()

    def exposition(self) -> bytes:
        return generate_latest(self.registry)


METRICS = FactoryMetrics()  # process-wide, like REDACTOR
