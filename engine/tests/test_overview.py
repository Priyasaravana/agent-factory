"""What the redesigned UI shows, decided by the engine (ui-redesign.md, slices 1-3): the status phrase, the
health card with the app and telemetry apart, the one primary action, the shell's health dot and the
estimate under Create. Pure functions, then the endpoints over HTTP."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta

import httpx
from conftest import GATEWAY_PROOF

from agent_factory import overview
from agent_factory.app_factory import create_app
from agent_factory.models import (
    AttentionItem,
    AvailabilityView,
    Change,
    ChangeKind,
    ChangeStatus,
    IncidentResponse,
    OperationsView,
    Product,
    ProductTarget,
    Release,
)
from agent_factory.outcomes import Facts

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
# the Simple view's banned words (ui-redesign.md, rule 2), checked on everything this module says
ENGINEERING = re.compile(r"\bADR-?\d+|\blanes?\b|\bLevel \d|\bpillars?\b|\bblueprint|\bhandler|\b[a-z]+_[a-z_]+\b")


def product(**kw) -> Product:
    base = {"id": "p1", "slug": "kudos", "title": "Kudos", "requirements": "Say thanks", "blueprint": "nextjs-web",
            "created_at": NOW - timedelta(days=2)}  # fmt: skip
    return Product.model_validate({**base, **kw})


def change(status: ChangeStatus, kind: ChangeKind = ChangeKind.new, it: int = 1, **kw) -> Change:
    return Change.model_validate(
        {
            "id": f"c{it}",
            "product_id": "p1",
            "iteration": it,
            "status": status,
            "kind": kind,
            "created_at": NOW,
            "updated_at": NOW,
            **kw,
        }  # fmt: skip
    )


def release(it: int = 1) -> Release:
    return Release(change_id=f"c{it}", iteration=it, image="reg/kudos:a", environment="local", at=NOW)


def ops(
    state: str = "ok", last_ok: bool | None = True, incidents: int = 0, live: bool = True, watching: bool = True
) -> OperationsView:
    from agent_factory.models import WorkItem

    items = [
        WorkItem.model_validate(
            {
                "id": f"i{n}",
                "product_id": "p1",
                "fingerprint": f"f{n}",
                "category": "incident",
                "kind": "issue",
                "title": "Incident",
                "created_at": NOW,
                "updated_at": NOW,
            }  # fmt: skip
        )
        for n in range(incidents)
    ]
    return OperationsView(
        product_id="p1",
        live=live,
        availability=AvailabilityView(state=state, last_ok=last_ok, last_at=NOW, watching=watching, samples=12),  # type: ignore[arg-type]
        incidents=items,
    )


def test_every_status_has_plain_words():
    for st in ChangeStatus:
        tone, text = overview.STATUS_WORDS[st]
        assert not ENGINEERING.search(text), text
    p = product(release=release())
    assert (
        overview.status_line(p, change(ChangeStatus.awaiting_feedback), confirmed_live=True).text
        == "Live · ready for your feedback"
    )
    assert overview.status_line(p, change(ChangeStatus.awaiting_feedback)).text == "Ready for your feedback"
    assert overview.status_line(product(), change(ChangeStatus.awaiting_feedback)).text == "Ready for your feedback"
    assert overview.status_line(p, change(ChangeStatus.running, ChangeKind.feature, 2)).text == "Changing"
    assert overview.status_line(p, None).text == "Not started"
    assert overview.status_line(product(archived_at=NOW), None).text == "Archived"
    repo = product(target=ProductTarget.repo, blueprint="existing-repo")
    assert overview.status_line(repo, change(ChangeStatus.awaiting_feedback, ChangeKind.assess)).text == "Report ready"


def test_app_health_reads_the_watch():
    live = product(release=release())
    assert overview.app_health(product(), None).state == "not_live"
    assert overview.app_health(live, ops()).state == "healthy"
    assert overview.app_health(live, ops()).verified_at == NOW
    down = overview.app_health(live, ops("breached", last_ok=False, incidents=1))
    assert (down.state, down.tone, down.text) == ("down", "bad", "Not answering")
    assert overview.app_health(live, ops("breached", last_ok=True, incidents=1)).state == "recovering"
    assert overview.app_health(live, ops("breached", last_ok=True)).state == "degraded"
    assert overview.app_health(live, ops("unknown", last_ok=None)).state == "unknown"
    for unavailable in (None, ops(live=False), ops(watching=False), ops(last_ok=False, watching=False)):
        health = overview.health(live, unavailable, [], {})
        assert health.app.state == "unknown" and health.app.text == "Health unverified"
        assert not health.confirmed_live and health.version_text == "Last recorded version 1"
    healthy = overview.health(live, ops(), [], {})
    assert healthy.confirmed_live and healthy.version_text == "Users reach version 1"
    restored = IncidentResponse(incident="i0", state="restored", restored_at=NOW)
    assert overview.app_health(live, ops("breached", True, 1), [restored]).state == "recovering"


def test_telemetry_is_its_own_line():
    """A collector outage never reads as an app outage: the telemetry line stands apart, and says when it's off."""
    live = product(release=release(2))
    h = overview.health(live, ops(), [IncidentResponse(incident="i0", caused_by="c2")], {"c2": 2})
    assert h.app.state == "healthy" and h.telemetry.state == "off"
    assert h.version == 2 and h.affected_version == 2
    for line in (h.app, h.telemetry):
        assert not ENGINEERING.search(line.text + " " + line.detail)


def item(kind: str, blocking: bool, n: int) -> AttentionItem:
    return AttentionItem.model_validate(
        {
            "kind": kind,
            "title": f"{kind} {n}",
            "owner": "sam",
            "panel": "x",
            "blocking": blocking,
            "since": NOW,
            "product_id": "p1",
            "product_title": "Kudos",
            "change_id": "c1",
            "iteration": 1,
        }  # fmt: skip
    )


def test_one_primary_action():
    first, rest = overview.primary([item("feedback", False, 1), item("align", True, 2), item("incident", True, 3)])
    assert first is not None and first.kind == "incident"  # an outage outranks a review
    assert [a.kind for a in rest] == ["align", "feedback"]  # blocking before optional
    assert overview.primary([]) == (None, [])
    one, others = overview.primary([item("feedback", False, 1)])
    assert one is not None and one.kind == "feedback" and others == []


def test_factory_status_dot():
    assert overview.factory_status("dry-run", False, "ready", "off").text == "Ready"
    s = overview.factory_status("live", False, "degraded", "ready")
    assert (s.state, s.text, len(s.problems)) == ("blocked", "2 things to check", 2)
    assert overview.factory_status("dry-run", True, "failed", "off").state == "blocked"
    assert overview.factory_status("live", True, "ready", "ready").state == "ready"
    for p in s.problems:
        assert not ENGINEERING.search(p)


def test_estimate_uses_completed_first_changes_for_time_and_cost():
    p = product()
    repo = product(id="repo", target=ProductTarget.repo)
    evaluation = product(id="eval", eval_run_id="eval-run")
    start = NOW - timedelta(hours=5)

    def completed(it, kind, minutes, cost, pid="p1"):
        c = change(ChangeStatus.awaiting_feedback, kind, it, cost_usd=cost).model_copy(
            update={"product_id": pid, "created_at": start}
        )
        return c, start + timedelta(minutes=minutes)

    ignored = [
        completed(1, ChangeKind.feature, 1, 90),
        completed(2, ChangeKind.feature, 2, 80),
        completed(3, ChangeKind.feature, 3, 70),
        completed(4, ChangeKind.assess, 1, 60, "repo"),
        completed(5, ChangeKind.new, 1, 50, "eval"),
    ]
    qualifying = [
        completed(6, ChangeKind.new, 12, 1),
        completed(7, ChangeKind.new, 24, 2),
        completed(8, ChangeKind.new, 62, 6),
    ]

    def facts(rows):
        return Facts(
            NOW,
            90,
            {p.id: p, repo.id: repo, evaluation.id: evaluation},
            [c for c, _ in rows],
            {},
            {c.id: at for c, at in rows},
        )

    e = overview.estimate(facts(ignored + qualifying[:2]), "live")
    assert (e.deliveries, e.minutes, e.cost_usd) == (2, None, None)
    e = overview.estimate(facts(ignored + qualifying), "live")
    assert (e.deliveries, e.minutes, e.cost_usd) == (3, 24, 3)
    e = overview.estimate(facts(ignored + qualifying), "dry-run")
    assert e.minutes == 24 and "Nothing is charged" in e.text and e.cost_usd is None


async def _client(f):
    app = create_app(f)
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    c = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t", headers={"X-Gateway-Proof": GATEWAY_PROOF}
    )
    return ctx, c


async def test_overview_estimate_and_health_over_http(make_factory):
    ctx, c = await _client(make_factory())
    async with c:
        h = (await c.get("/api/health")).json()
        assert h["sign_in"] is False and h["summary"]["state"] in ("ready", "check", "blocked")
        assert "practice mode" in (await c.get("/api/estimate")).json()["text"]
        r = await c.post("/api/products", json={"title": "Bookmarks", "requirements": "Save and tag bookmarks."})
        pid, cid = r.json()["product"]["id"], r.json()["changes"][0]["id"]
        for _ in range(300):
            if (await c.get(f"/api/changes/{cid}")).json()["change"]["status"] == "awaiting_feedback":
                break
            await asyncio.sleep(0.05)
        o = (await c.get(f"/api/products/{pid}/overview")).json()
        assert o["product_id"] == pid
        assert o["status"]["text"] in ("Live · ready for your feedback", "Ready for your feedback")
        assert set(o["health"]) >= {"app", "telemetry", "version"}
        assert o["health"]["telemetry"]["state"] == "off"
        # delivered: the one primary action is the engine's (an optional next step), the rest follow it
        assert o["next"] is not None and o["next"]["product_id"] == pid
        if o["health"]["version"]:
            assert any(e["kind"] == "released" for e in o["timeline"])
        assert (await c.get("/api/products/nope/overview")).status_code == 404
    await ctx.__aexit__(None, None, None)
