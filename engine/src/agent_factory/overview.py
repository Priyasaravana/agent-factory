"""What the redesigned factory UI shows a person, decided here so no page decides it (ui-redesign.md):
the product page's status phrase, its health card (app and telemetry apart), its one primary action; the
shell's health dot; and the estimate under Create. Plain words only: the Simple view never shows a raw
status key, a station handler, a lane, a Level or a pillar. Pure functions of what the engine already has."""

from __future__ import annotations

import math
from collections.abc import Sequence

from agent_factory.models import (
    AttentionItem,
    AvailabilityView,
    Change,
    ChangeKind,
    ChangeStatus,
    EstimateView,
    FactoryStatus,
    HealthLine,
    IncidentResponse,
    OperationsView,
    OutcomesView,
    Product,
    ProductHealth,
    ProductTarget,
    StatusLine,
)

# every change status in plain words (the Simple view's status phrase); a status missing here is a test failure
STATUS_WORDS: dict[str, tuple[str, str]] = {
    ChangeStatus.queued: ("info", "Starting soon"),
    ChangeStatus.running: ("info", "Being built"),
    ChangeStatus.needs_input: ("warn", "Waiting for your answers"),
    ChangeStatus.paused_limits: ("warn", "Paused: usage limit reached"),
    ChangeStatus.held: ("bad", "Stopped: needs a decision"),
    ChangeStatus.interrupted: ("warn", "Paused: the factory restarted"),
    ChangeStatus.awaiting_feedback: ("ok", "Ready for your feedback"),
    ChangeStatus.awaiting_approval: ("warn", "Design ready for your review"),
    ChangeStatus.awaiting_risk_approval: ("warn", "Waiting for an approval"),
    ChangeStatus.cancelled: ("muted", "Cancelled"),
    ChangeStatus.failed: ("bad", "Stopped: something failed"),
}


def status_line(product: Product, latest: Change | None) -> StatusLine:
    """The product's state as one phrase, shown once in its title row (UI-21)."""
    r = product.retirement
    if r is not None and r.done:
        return StatusLine(tone="muted", text="Retired")
    if r is not None:
        return StatusLine(tone="bad", text="Being retired")
    if product.archived_at:
        return StatusLine(tone="muted", text="Archived")
    if latest is None:
        return StatusLine(tone="muted", text="Not started")
    tone, text = STATUS_WORDS.get(str(latest.status), ("muted", "Unknown state"))
    if latest.status == ChangeStatus.running and latest.kind != ChangeKind.new:
        text = "Assessing" if latest.kind == ChangeKind.assess else "Changing"
    if latest.status == ChangeStatus.awaiting_feedback:
        if product.target == ProductTarget.repo:
            text = "Pull request ready" if latest.pr_url else "Report ready"
        elif product.release is not None:
            text = "Live · ready for your feedback"
    return StatusLine(tone=tone, text=text)  # type: ignore[arg-type]


def app_health(product: Product, ops: OperationsView | None, responses: Sequence[IncidentResponse] = ()) -> HealthLine:
    """Is the app healthy, for its users? From the Operate watch (J4): its readings and open incidents."""
    if product.retirement is not None or product.archived_at:
        return HealthLine(state="not_live", tone="muted", text="Not running", detail="It was removed from its cluster.")
    if product.target == ProductTarget.repo:
        return HealthLine(
            state="not_live",
            tone="muted",
            text="Runs elsewhere",
            detail="The factory doesn't run this repository's app.",
        )
    if product.release is None or ops is None or not ops.live:
        return HealthLine(state="not_live", tone="muted", text="Not live yet", detail="Nobody can use it yet.")
    av: AvailabilityView = ops.availability
    verified = av.last_at
    open_resp = [r for r in responses if r.state != "resolved"]
    if av.state == "off" or (not av.watching and av.last_at is None):
        return HealthLine(
            state="unknown", tone="muted", text="Not checked yet", detail="Health checks haven't run yet.",
            verified_at=verified,
        )  # fmt: skip
    if av.last_ok is False:
        return HealthLine(
            state="down",
            tone="bad",
            text="Not answering",
            detail="Users can't reach it right now.",
            verified_at=verified,
        )
    if any(r.state == "restored" for r in open_resp) or (av.state == "breached" and ops.incidents):
        return HealthLine(
            state="recovering", tone="warn", text="Recovering",
            detail="It answers again; the factory is watching for a recurrence.", verified_at=verified,
        )  # fmt: skip
    if av.state == "breached":
        return HealthLine(
            state="degraded", tone="warn", text="Unreliable",
            detail="Some users met errors recently.", verified_at=verified,
        )  # fmt: skip
    if av.state == "unknown":
        return HealthLine(
            state="unknown", tone="muted", text="Checking", detail="Not enough health checks yet to judge.",
            verified_at=verified,
        )  # fmt: skip
    return HealthLine(state="healthy", tone="ok", text="Healthy", detail="Users can reach it.", verified_at=verified)


def telemetry_health() -> HealthLine:
    """The telemetry line, apart from the app's (telemetry-standards.md): until telemetry is set up for this
    factory there is nothing to judge, and that is said, never shown as an app problem."""
    return HealthLine(
        state="off", tone="muted", text="Not set up", detail="Logs, metrics and traces arrive once telemetry is set up."
    )


def health(
    product: Product, ops: OperationsView | None, responses: Sequence[IncidentResponse], version_of: dict[str, int]
) -> ProductHealth:
    affected = next(
        (version_of.get(r.caused_by) for r in responses if r.state != "resolved" and r.caused_by in version_of), None
    )
    rel = product.release
    return ProductHealth(
        app=app_health(product, ops, responses),
        telemetry=telemetry_health(),
        version=rel.iteration if rel else None,
        released_at=rel.at if rel else None,
        affected_version=affected,
    )


def primary(actions: Sequence[AttentionItem]) -> tuple[AttentionItem | None, list[AttentionItem]]:
    """The one primary action and the rest, in order: what blocks before what is optional, and a product's own
    incident before a change's step (an outage outranks a review). Stable otherwise: each list arrives most
    urgent first from `attention`."""
    rank = {"incident": 0, "retire": 0}
    ordered = sorted(enumerate(actions), key=lambda p: (not p[1].blocking, rank.get(p[1].kind, 1), p[0]))
    items = [a for _, a in ordered]
    return (items[0], items[1:]) if items else (None, [])


def factory_status(mode: str, model_auth: bool, preflight: str, sandbox: str) -> FactoryStatus:
    """The shell's one health dot (UI-01), in plain words: ready, or how many things to check."""
    problems: list[str] = []
    if preflight == "failed":
        problems.append("A setup check failed: new products can't start until it is fixed.")
    elif preflight == "degraded":
        problems.append("A setup check needs attention; work can continue.")
    if mode == "live":
        if not model_auth:
            problems.append("The factory can't reach a model yet.")
        if sandbox in ("failed", "off"):
            problems.append("Agents aren't isolated: their safe workspace isn't ready.")
    blocked = preflight == "failed" or (mode == "live" and not model_auth)
    if not problems:
        return FactoryStatus(state="ready", text="Ready")
    n = len(problems)
    return FactoryStatus(
        state="blocked" if blocked else "check", text=f"{n} thing{'s' if n != 1 else ''} to check", problems=problems
    )


MIN_DELIVERIES = 3  # fewer than this and the median says nothing; the line says so instead


def estimate(view: OutcomesView, mode: str) -> EstimateView:
    """What a new product usually takes (UI-14), from the factory's own deliveries in the window; never guessed."""
    n = view.lead_time.n
    if n < MIN_DELIVERIES or view.lead_time.median_s is None:
        text = (
            "In practice mode nothing is built or charged, and a first product takes a few minutes."
            if mode != "live"
            else f"Not enough deliveries yet to estimate how long it takes ({n} of {MIN_DELIVERIES})."
        )
        return EstimateView(mode=mode, deliveries=n, text=text)
    minutes = max(1, math.ceil(view.lead_time.median_s / 60))
    took = f"about {minutes} minute{'s' if minutes != 1 else ''}"
    if mode != "live":
        return EstimateView(
            mode=mode, deliveries=n, minutes=minutes,
            text=f"Usually {took} in practice mode, from the last {n} deliveries. Nothing is charged.",
        )  # fmt: skip
    cost = view.cost_per_delivery_usd
    per = f"; about ${cost:,.2f} each" if cost is not None else ""
    return EstimateView(
        mode=mode, deliveries=n, minutes=minutes, cost_usd=cost,
        text=f"Usually {took}{per}, from the last {n} deliveries ({view.window_days} days).",
    )  # fmt: skip


def scope_ok(product: Product) -> bool:
    """A product the UI may show: evaluation products stay out of the products list and Outcomes (ADR-0025)."""
    return not product.eval_run_id


def newest(changes: Sequence[Change]) -> Change | None:
    return max(changes, key=lambda c: c.iteration) if changes else None
