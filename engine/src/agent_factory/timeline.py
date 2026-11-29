"""A product's release and incident timeline (ui-redesign.md, the product page): every version that went
live, every rollback, and every incident milestone, newest first, in plain words with the engineering detail
beside it. Built only from what the factory recorded: the `release` and `rollback` events of its changes and
the product's operation records (alerts and incident response, ADR-0049 §4). Pure: the page never assembles
it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from agent_factory.models import OperationRecord, TimelineEntry, Tone

# what a response step does, in words anyone reads (respond.ACTION_TEXT is the engineering version)
STEP_WORDS = {"reapply": "put the recorded version back", "restart": "restart the app"}
INCIDENT_KINDS = ("alert", "respond", "restored", "resolved", "recovered")


def _version(data: Any) -> int | None:
    if isinstance(data, Mapping):
        it = data.get("iteration")
        return it if isinstance(it, int) else None
    return None


def _release_entry(change_id: str, at: datetime, rel: Mapping[str, Any], seals: Mapping[str, str]) -> TimelineEntry:
    v = _version(rel)
    tech = ", ".join(
        str(x)
        for x in (
            rel.get("image"),
            f"revision {rel['revision']}" if rel.get("revision") is not None else None,
            f"serving as {rel['color']}" if rel.get("color") else None,
            rel.get("environment"),
        )
        if x
    )
    return TimelineEntry(
        at=at,
        kind="released",
        tone="ok",
        title=f"Version {v} went live" if v else "A new version went live",
        detail="Checked after release and recorded as the version to return to if a later one fails.",
        technical=tech,
        change_id=change_id,
        version=v,
        evidence=seals.get(change_id),
    )


def _rollback_entry(
    change_id: str, at: datetime, rb: Mapping[str, Any], version_of: Mapping[str, int]
) -> TimelineEntry | None:
    ok = rb.get("ok")
    to = rb.get("to")
    if rb.get("manual") and ok is True:
        # a person switched users back to the kept colour (blue/green, ADR-0046 slice 4)
        reason = f" ({rb['reason']})" if rb.get("reason") else ""
        return TimelineEntry(
            at=at,
            kind="switched_back",
            tone="warn",
            title=f"Users switched back to the previous version{reason}",
            detail="Production checks passed after the switch.",
            technical=f"{rb.get('from')} → {rb.get('to')}, {rb.get('image') or ''}".strip(", "),
            by=rb.get("by") if isinstance(rb.get("by"), str) else None,
            change_id=change_id,
            version=version_of.get(change_id),
        )
    if not isinstance(to, Mapping):
        return None  # the announcement before a rollback, or one that never ran: its result says it
    v = _version(to)
    if ok is True:
        return TimelineEntry(
            at=at,
            kind="rolled_back",
            tone="warn",
            title=f"Rolled back to version {v}" if v else "Rolled back to the last good version",
            detail=f"Version {version_of[change_id]} didn't pass, so the last good version was put back."
            if change_id in version_of and version_of[change_id] != v
            else "The last good version was put back.",
            technical=", ".join(str(x) for x in (to.get("image"), f"revision {to.get('revision')}") if x),
            change_id=change_id,
            version=v,
        )
    if ok is False:
        return TimelineEntry(
            at=at,
            kind="rollback_failed",
            tone="bad",
            title=f"Putting version {v} back failed" if v else "Putting the last good version back failed",
            detail="Production may not be on a known good version: check it now.",
            technical=str(to.get("image") or ""),
            change_id=change_id,
            version=v,
        )
    return None


def _incident_entry(r: OperationRecord, version_of: Mapping[str, int]) -> TimelineEntry | None:
    d = r.data
    incident = d.get("incident") if isinstance(d.get("incident"), str) else None
    caused = d.get("caused_by")
    affected = version_of.get(caused) if isinstance(caused, str) else None
    base: dict[str, Any] = {"at": r.at, "technical": r.summary, "incident": incident, "version": affected}
    if r.kind == "alert":
        return TimelineEntry(
            **base,
            kind="incident_opened",
            tone="bad",
            title="Incident: users met errors",
            detail=(f"It counts against version {affected}. " if affected else "")
            + "The app stopped meeting its availability target.",
        )
    if r.kind == "respond":
        step = STEP_WORDS.get(str(d.get("step") or ""), str(d.get("step") or "a step"))
        tone: Tone
        if d.get("hold"):
            title, tone, detail = "The factory's response is waiting for the owner", "warn", str(d.get("reason") or "")
        elif d.get("ask"):
            title, tone, detail = f"The factory proposed to {step}", "warn", "It waits for the owner to run it."
        elif r.ok:
            title, tone, detail = f"The factory tried to {step}", "info", ""
        else:
            title, tone, detail = f"The factory tried to {step}; it didn't work", "bad", ""
        return TimelineEntry(**base, kind="incident_step", tone=tone, title=title, detail=detail, by=r.by)
    if r.kind == "restored":
        secs = d.get("time_to_restore_s")
        mins = f" after {float(secs) / 60:.0f} minutes" if isinstance(secs, int | float) else ""
        return TimelineEntry(**base, kind="restored", tone="ok", title=f"Service restored{mins}", detail="")
    if r.kind == "resolved":
        return TimelineEntry(
            **base,
            kind="resolved",
            tone="ok",
            title="Incident resolved",
            detail="No recurrence since service came back.",
        )
    if r.kind == "recovered":
        return TimelineEntry(
            **base,
            kind="recovered",
            tone="ok",
            title="Back within its availability target",
            detail="The incident closed.",
        )
    return None


def of_product(  # noqa: PLR0913 - everything the timeline is built from
    releases: Iterable[tuple[str, datetime, Any]],
    rollbacks: Iterable[tuple[str, datetime, Any]],
    operations: Iterable[OperationRecord],
    version_of: Mapping[str, int],
    seals: Mapping[str, str],
    limit: int = 50,
) -> list[TimelineEntry]:
    """The timeline, newest first. `releases` / `rollbacks`: (change id, time, the event's `release` /
    `rollback` data), as `StateStore.events_with_key` gives them; `operations`: the product's operation
    records; `version_of`: change id -> its iteration; `seals`: change id -> its sealed manifest's sha256."""
    out: list[TimelineEntry] = []
    for cid, at, rel in releases:
        if isinstance(rel, Mapping):
            out.append(_release_entry(cid, at, rel, seals))
    for cid, at, rb in rollbacks:
        if isinstance(rb, Mapping) and (e := _rollback_entry(cid, at, rb, version_of)) is not None:
            out.append(e)
    for r in operations:
        if r.kind in INCIDENT_KINDS and (e := _incident_entry(r, version_of)) is not None:
            out.append(e)
    out.sort(key=lambda e: e.at, reverse=True)
    return out[:limit]
