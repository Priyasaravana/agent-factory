"""Report packs (ADR-0051 `report_pack`, phase D): listed from the active registry, rendered only from sealed evidence
that verifies, from a copy, never written into the evidence folder; none in core."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from conftest import PRODUCT, wait_run
from test_access import MEMBER
from test_api import _client

from agent_factory import evidence, extensions
from agent_factory.models import ChangeStatus


class FakePack:
    id = "compliance"
    title = "Compliance report (test)"

    def __init__(self) -> None:
        self.seen: list[Path] = []

    def render(self, evidence_folder: Path) -> dict[str, bytes]:
        self.seen.append(evidence_folder)
        assert not (evidence_folder / "unsealed-link.txt").exists()
        (evidence_folder / "scribble.txt").write_text("a pack can't touch the sealed folder")
        return {"report.html": b"<p>aligned with</p>", "../escape.txt": b"no"}


async def test_core_lists_no_report_packs(make_factory):
    f = make_factory()
    extensions.activate(extensions.Registry())
    app, ctx, c = await _client(f)
    async with c:
        assert (await c.get("/api/report-packs", headers=MEMBER)).json() == []


async def test_a_report_renders_from_a_verified_seal_and_leaves_the_evidence_untouched(make_factory):
    f = make_factory()
    pack = FakePack()
    reg = extensions.Registry()
    reg.provide("compliance-pack", "compliance", report_pack=pack)
    extensions.activate(reg)
    try:
        app, ctx, c = await _client(f)
        async with c:
            assert (await c.get("/api/report-packs", headers=MEMBER)).json() == [
                {"id": "compliance", "title": "Compliance report (test)"}
            ]
            product = (await c.post("/api/products", json=PRODUCT.model_dump(), headers=MEMBER)).json()["product"]
            change_id = product["latest_change_id"]
            assert await wait_run(f, change_id) == ChangeStatus.awaiting_feedback
            folder = f.manager.ws.data_dir / "artifacts" / change_id
            (folder / "unsealed-link.txt").symlink_to(folder / "events.jsonl")
            r = await c.get(f"/api/changes/{change_id}/reports/compliance", headers=MEMBER)
            assert r.status_code == 200, r.text
            z = zipfile.ZipFile(io.BytesIO(r.content))
            assert sorted(z.namelist()) == ["evidence-manifest.sha256", "report.html"], "flat names only"
            assert pack.seen and pack.seen[0] != folder, "the pack reads a copy"
            assert not (folder / "scribble.txt").exists()
            seal = evidence.latest_seal(f.store, change_id)
            assert evidence.verify_seal(f.manager.ws.data_dir, change_id, seal).intact
            # tampered evidence: never a report
            (folder / "events.jsonl").write_text("edited\n")
            bad = await c.get(f"/api/changes/{change_id}/reports/compliance", headers=MEMBER)
            assert bad.status_code >= 400 and "doesn't verify" in bad.text
            assert (await c.get(f"/api/changes/{change_id}/reports/nope", headers=MEMBER)).status_code >= 400
    finally:
        extensions.activate(extensions.Registry())
