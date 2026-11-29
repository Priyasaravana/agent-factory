"""The product page's release and incident timeline (ui-redesign.md, slice 3): pure, newest first, plain words."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agent_factory.models import OperationRecord
from agent_factory.timeline import of_product

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def rec(kind: str, minutes: int, ok: bool = True, summary: str = "", **data) -> OperationRecord:
    return OperationRecord(
        id=f"{kind}{minutes}", product_id="p", kind=kind, at=at(minutes), ok=ok, summary=summary, data=data
    )  # type: ignore[arg-type]


REL1 = {"change_id": "c1", "iteration": 1, "image": "reg/kudos:aaa", "environment": "local", "revision": 3}
REL2 = {"change_id": "c2", "iteration": 2, "image": "reg/kudos:bbb", "environment": "local", "revision": 4}
VERSIONS = {"c1": 1, "c2": 2, "c3": 3}


def test_releases_rollbacks_and_an_incident_newest_first():
    entries = of_product(
        releases=[("c1", at(0), REL1), ("c2", at(60), REL2)],
        rollbacks=[
            ("c3", at(100), {"to": REL2, "station": "deploy"}),  # the announcement: not an entry
            ("c3", at(101), {"ok": True, "to": REL2}),
        ],
        operations=[
            rec(
                "alert",
                120,
                ok=False,
                summary="outside its availability target: 3 of 10 failed",
                incident="i1",
                caused_by="c2",
            ),  # fmt: skip
            rec("respond", 121, summary="proposed to the owner", incident="i1", ask=True, step="reapply"),
            rec("respond", 125, summary="re-applied", incident="i1", step="reapply", ran=True),
            rec("restored", 130, incident="i1", time_to_restore_s=600.0),
            rec("resolved", 400, incident="i1"),
            rec("backup", 500),  # not a release or incident milestone
        ],
        version_of=VERSIONS,
        seals={"c1": "sha-1"},
    )
    kinds = [e.kind for e in entries]
    assert kinds == [
        "resolved", "restored", "incident_step", "incident_step", "incident_opened", "rolled_back", "released",
        "released",
    ]  # fmt: skip
    assert [e.at for e in entries] == sorted((e.at for e in entries), reverse=True)
    released = [e for e in entries if e.kind == "released"]
    assert released[-1].title == "Version 1 went live" and released[-1].evidence == "sha-1"
    assert released[0].evidence is None  # no seal recorded for c2
    assert "revision 4" in released[0].technical
    rb = next(e for e in entries if e.kind == "rolled_back")
    assert rb.title == "Rolled back to version 2" and rb.version == 2 and "Version 3" in rb.detail
    opened = next(e for e in entries if e.kind == "incident_opened")
    # the affected release is named, and the engineering summary stays in `technical`
    assert opened.version == 2 and "version 2" in opened.detail and opened.tone == "bad"
    assert "availability target: 3 of 10" in opened.technical
    steps = [e.title for e in entries if e.kind == "incident_step"]
    assert steps == [
        "The factory tried to put the recorded version back",
        "The factory proposed to put the recorded version back",
    ]
    assert next(e for e in entries if e.kind == "restored").title == "Service restored after 10 minutes"


def test_failed_rollback_and_switch_back():
    entries = of_product(
        releases=[],
        rollbacks=[
            ("c2", at(5), {"ok": False, "to": REL1}),
            ("c2", at(6), {"ok": False}),  # no target named: the station's own entry already says it
            ("c2", at(7), {"ok": None, "reason": "app removed"}),  # nothing was done
            (
                "c2",
                at(9),
                {
                    "ok": True,
                    "manual": True,
                    "by": "sam",
                    "reason": "slow pages",
                    "from": "green",
                    "to": "blue",
                    "image": "reg/kudos:aaa",
                },
            ),  # fmt: skip
        ],
        operations=[],
        version_of=VERSIONS,
        seals={},
    )
    assert [e.kind for e in entries] == ["switched_back", "rollback_failed"]
    assert entries[0].by == "sam" and "slow pages" in entries[0].title
    assert entries[1].tone == "bad" and entries[1].title == "Putting version 1 back failed"


def test_plain_words_and_limit():
    rels = [(f"c{i}", at(i), {**REL1, "iteration": i}) for i in range(1, 80)]
    entries = of_product(rels, [], [], {}, {}, limit=50)
    assert len(entries) == 50 and entries[0].version == 79
    for e in entries:
        assert "_" not in e.title and "ADR" not in e.title
