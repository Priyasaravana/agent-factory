# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""The compliance report pack: built only from the sealed folder, "aligned with" never "compliant", every statement
with its evidence file, and rendered only while the licence covers it."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from agent_factory_licensed import compliance


def bundle(tmp_path: Path, **overrides) -> Path:
    folder = tmp_path / "evidence"
    folder.mkdir()
    manifest = {
        "run": {
            "id": "chg-1",
            "iteration": 2,
            "status": "awaiting_feedback",
            "requested_by": "priya",
            "spec_approved_by": "saravana",
        },
        "order": {"title": "Kudos board", "product": "kudos"},
        "workflow": {"id": "new-product", "version": 3},
        "pack": {"id": "fastapi-service", "version": "1.4.0", "sha256": "ab" * 32},
        "source": {"commit": "c0ffee" * 6},
        "telemetry": {"trace_id": "1" * 32},
        "files": [{"path": "events.jsonl", "sha256": "0" * 64, "bytes": 1}],
    }
    manifest.update(overrides.pop("manifest", {}))
    (folder / "manifest.json").write_text(json.dumps(manifest))
    (folder / "manifest.json.sig").write_text("-----BEGIN SSH SIGNATURE-----\n")
    (folder / "events.jsonl").write_text("{}\n")
    files = {
        "review.json": {"judgement": {"passed": True, "implemented": 5, "total": 5, "blocking": []}},
        "traceability.json": [{"id": "R1", "holdout": [{"passed": True}]}, {"id": "R2", "holdout": [{"passed": True}]}],
        "readiness.json": {
            "level": 3,
            "signals": [
                {"id": "secret_scan", "ok": True},
                {"id": "codeowners", "ok": True},
                {"id": "dependency_updates", "ok": True},
                {"id": "lockfile", "ok": True},
                {"id": "structured_logs", "ok": True},
                {"id": "metrics", "ok": True},
                {"id": "tracing", "ok": True},
                {"id": "health_endpoints", "ok": True},
                {"id": "e2e_tests", "ok": True},
                {"id": "design_docs", "ok": True},
                {"id": "container_nonroot", "ok": True},
            ],
        },
        "change-risk.json": {"findings": [], "holds": 0, "approved_by": None},
        "image-scan.json": {"action": "pass", "counts": {"LOW": 2}},
        "sbom.spdx.json": {},
        "provenance.json": {},
        "telemetry-egress.json": {"mechanism": "cidr", "enforcement": {"ok": True}},
    }
    files.update(overrides)
    for name, body in files.items():
        if body is not None:
            (folder / name).write_text(json.dumps(body))
    return folder


def rows(rep) -> dict[str, dict]:
    return {f"{r['framework']}|{r['id']}": r for r in rep.rows}


def test_a_clean_change_supports_every_mapped_control(tmp_path):
    rep = compliance.build(bundle(tmp_path))
    states = {k: r["state"] for k, r in rows(rep).items()}
    assert set(states.values()) == {"evidenced"}, {k: v for k, v in states.items() if v != "evidenced"}
    assert rep.signed and len(rep.manifest_sha256) == 64
    assert {c.framework for c in compliance.CONTROLS} == {compliance.ISO, compliance.SOC2}


def test_every_statement_names_its_evidence_file(tmp_path):
    rep = compliance.build(bundle(tmp_path))
    for r in rep.rows:
        for f in r["facts"]:
            assert f["source"] and f["detail"], r["id"]


def test_a_contradicting_fact_is_a_gap_and_a_missing_one_is_never_assumed(tmp_path):
    rep = compliance.build(bundle(tmp_path, **{"image-scan.json": {"action": "fail", "counts": {"CRITICAL": 1}}}))
    assert rows(rep)[f"{compliance.ISO}|A.8.8"]["state"] == "gap"
    (tmp_path / "b").mkdir()
    rep = compliance.build(bundle(tmp_path / "b", **{"telemetry-egress.json": None}))
    assert rows(rep)[f"{compliance.ISO}|A.8.20"]["state"] == "not covered"
    assert rows(rep)[f"{compliance.SOC2}|CC6.6"]["state"] == "not covered"


def test_an_image_scan_without_a_verdict_is_not_positive_evidence(tmp_path):
    rep = compliance.build(bundle(tmp_path, **{"image-scan.json": {}}))
    assert rows(rep)[f"{compliance.ISO}|A.8.8"]["state"] == "partial"


def test_an_unapproved_spec_is_reported_not_hidden(tmp_path):
    rep = compliance.build(
        bundle(tmp_path, manifest={"run": {"id": "c", "status": "awaiting_feedback", "requested_by": "p"}})
    )
    r = rows(rep)[f"{compliance.SOC2}|CC8.1"]
    assert r["state"] == "gap" and any("not approved by a person" in f["detail"] for f in r["facts"])


def test_it_says_aligned_with_and_never_claims_compliance(tmp_path):
    files = compliance.CompliancePack().render(bundle(tmp_path))
    assert set(files) == {"compliance-report.html", "compliance-report.json", "control-map.csv"}
    text = files["compliance-report.html"].decode()
    assert "aligned with" in text.lower()
    for claim in ("is compliant", "certified", "fully compliant", "complies with"):
        assert claim not in text.lower()
    assert json.loads(files["compliance-report.json"])["disclaimer"] == compliance.DISCLAIMER
    table = list(csv.reader(io.StringIO(files["control-map.csv"].decode())))
    assert table[0] == ["framework", "control", "description", "status", "evidence", "files"]
    assert len(table) == len(compliance.CONTROLS) + 1


def test_html_escapes_what_came_from_the_evidence(tmp_path):
    folder = bundle(tmp_path, manifest={"order": {"title": "<script>alert(1)</script>"}})
    text = compliance.CompliancePack().render(folder)["compliance-report.html"].decode()
    assert "<script>alert" not in text and "&lt;script&gt;" in text


class Live:
    def __init__(self, ok: bool) -> None:
        self.ok = ok

    def grants(self, feature: str) -> bool:
        return self.ok and feature == "compliance"

    def why_not(self, feature: str) -> str:
        return "the licence expired on 2026-12-01"


def test_it_renders_only_while_the_licence_covers_it(tmp_path):
    folder = bundle(tmp_path)
    assert compliance.GatedPack(compliance.CompliancePack(), Live(True)).render(folder)
    with pytest.raises(PermissionError, match="expired"):
        compliance.GatedPack(compliance.CompliancePack(), Live(False)).render(folder)
