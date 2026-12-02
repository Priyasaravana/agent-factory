# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""The compliance report pack (phase D, licence feature `compliance`).

It turns one change's **sealed evidence** into a report a reviewer or auditor can read: which controls of
ISO/IEC 27001:2022 Annex A and of the AICPA SOC 2 Trust Services Criteria the change's evidence supports, with the
evidence file behind every statement. Three files: `compliance-report.html` (printable), `compliance-report.json`
(machine-readable) and `control-map.csv`.

What it says, and what it never says:
- **"aligned with", never "compliant" or "certified".** Certification is an auditor's judgement about an
  organisation's whole management system; a factory's evidence for one change supports some controls, partly.
- **Only what the bundle proves.** Every fact is read from a file in the sealed folder (the manifest, the signed
  manifest's signature, the station outputs). A fact with no file is "not in the evidence", never assumed.
- **Control titles are short descriptions in our own words**, with the control's identifier; the standards' text is
  not reproduced (buy ISO/IEC 27001 from ISO; the TSC are published by the AICPA).

It never imports the core: the core verifies the seal (hashes and signature) before calling `render`, and the pack
reads only the folder it is given. Each render asks the live licence first (`GatedPack`).
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FEATURE = "compliance"
PACK_ID = "compliance"
TITLE = "Compliance report (aligned with ISO/IEC 27001:2022 Annex A and SOC 2)"
DISCLAIMER = (
    "This report shows how one change's sealed evidence supports selected controls. It is aligned with, not a "
    "statement of compliance with, ISO/IEC 27001:2022 or the SOC 2 Trust Services Criteria: certification and "
    "attestation are an accredited auditor's judgement about the whole organisation."
)
DELIVERED = {"awaiting_feedback"}


# ------------------------------------------------------------------------------------------------- facts


@dataclass
class Fact:
    key: str
    ok: bool | None  # True: shown by the evidence; False: the evidence shows the opposite; None: not in it
    detail: str
    source: str  # the evidence file it was read from


def _json(folder: Path, name: str) -> Any:
    try:
        return json.loads((folder / name).read_text())
    except (OSError, ValueError):
        return None


def facts(folder: Path) -> dict[str, Fact]:
    """Everything the report states, read from the sealed folder only (pure but for reading files)."""
    out: dict[str, Fact] = {}

    def put(key: str, ok: bool | None, detail: str, source: str) -> None:
        out[key] = Fact(key, ok, detail, source)

    m = _json(folder, "manifest.json") or {}
    run = m.get("run") or {}
    sig = (folder / "manifest.json.sig").is_file()
    put("sealed", bool(m.get("files")), f"{len(m.get('files') or [])} files hashed in the manifest", "manifest.json")
    put(
        "signed",
        sig,
        "the manifest is signed (SSHSIG)" if sig else "no signature beside the manifest",
        "manifest.json.sig",
    )
    put(
        "requested_by",
        bool(run.get("requested_by")) if run else None,
        f"requested by {run.get('requested_by')}" if run.get("requested_by") else "no requester recorded",
        "manifest.json",
    )
    approved = run.get("spec_approved_by")
    put(
        "spec_approved",
        bool(approved) if run else None,
        f"spec approved by {approved}" if approved else "the spec was not approved by a person (autonomous lane)",
        "manifest.json",
    )
    status = str(run.get("status") or "")
    put(
        "delivered",
        (status in DELIVERED) if status else None,
        f"change status: {status or 'unknown'}",
        "manifest.json",
    )
    wf = m.get("workflow") or {}
    put(
        "workflow_versioned",
        bool(wf.get("id") and wf.get("version")) if wf else None,
        f"workflow {wf.get('id')} version {wf.get('version')}" if wf else "no workflow recorded",
        "manifest.json",
    )
    commit = (m.get("source") or {}).get("commit")
    put(
        "source_commit",
        bool(commit) if m else None,
        f"commit {str(commit)[:12]}" if commit else "no commit",
        "manifest.json",
    )
    pack = m.get("pack") or {}
    put(
        "pack_recorded",
        bool(pack.get("sha256")) if pack else None,
        f"stack pack {pack.get('id')}@{pack.get('version')}" if pack else "no stack pack recorded",
        "manifest.json",
    )
    put("events", (folder / "events.jsonl").is_file(), "the change's full event log", "events.jsonl")
    review = _json(folder, "review.json")
    j = (review or {}).get("judgement") or {}
    put(
        "code_review",
        bool(j.get("passed")) if review else None,
        (
            f"code review judged by the engine: {j.get('implemented')}/{j.get('total')} requirements implemented, "
            f"{len(j.get('blocking') or [])} blocking"
        )
        if review
        else "no code review in the evidence",
        "review.json",
    )
    trace = _json(folder, "traceability.json")
    if isinstance(trace, list) and trace:
        verified = sum(1 for r in trace if r.get("holdout") and all(h.get("passed") for h in r["holdout"]))
        put(
            "tests_traced",
            verified == len(trace),
            f"{verified}/{len(trace)} requirements verified live",
            "traceability.json",
        )
    else:
        put("tests_traced", None, "no traceability matrix in the evidence", "traceability.json")
    ready = _json(folder, "readiness.json")
    if isinstance(ready, dict):
        level = ready.get("level")
        put("readiness", isinstance(level, int) and level >= 3, f"agent-readiness Level {level}", "readiness.json")
        sigs = {s.get("id"): s.get("ok") for s in ready.get("signals") or [] if isinstance(s, dict)}
        for sid, key in (
            ("secret_scan", "secret_scan"),
            ("ci", "ci"),
            ("codeowners", "codeowners"),
            ("dependency_updates", "dependency_updates"),
            ("lockfile", "lockfile"),
            ("container_nonroot", "container_nonroot"),
            ("structured_logs", "structured_logs"),
            ("metrics", "metrics"),
            ("tracing", "tracing"),
            ("health_endpoints", "health_endpoints"),
            ("e2e_tests", "e2e_tests"),
            ("design_docs", "design_docs"),
        ):
            if sid in sigs:
                put(
                    key,
                    bool(sigs[sid]),
                    f"readiness signal {sid}: {'passed' if sigs[sid] else 'failed'}",
                    "readiness.json",
                )
    risk = _json(folder, "change-risk.json")
    if isinstance(risk, dict):
        holds, by = int(risk.get("holds") or 0), risk.get("approved_by")
        ok = holds == 0 or bool(by)
        put(
            "change_risk",
            ok,
            f"change-risk check: {len(risk.get('findings') or [])} findings, {holds} held"
            + (f", approved by {by}" if by else ""),
            "change-risk.json",
        )
    scan = _json(folder, "image-scan.json")
    if isinstance(scan, dict):
        counts = scan.get("counts") or {}
        action = str(scan.get("action") or "")
        has_verdict = bool(action) and isinstance(scan.get("counts"), dict)
        put(
            "image_scan",
            (action == "pass" and not counts.get("CRITICAL")) if has_verdict else None,
            f"image scan: {action or 'recorded'}; "
            + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "no findings"),
            "image-scan.json",
        )
    put("sbom", (folder / "sbom.spdx.json").is_file() or None, "an SPDX SBOM of the image", "sbom.spdx.json")
    put(
        "provenance",
        (folder / "provenance.json").is_file() or None,
        "build provenance (image, commit, workflow)",
        "provenance.json",
    )
    egress = _json(folder, "telemetry-egress.json")
    if isinstance(egress, dict) and "enforcement" in egress:
        put(
            "egress_proved",
            bool(egress["enforcement"].get("ok")),
            f"telemetry egress proved live ({egress.get('mechanism')})",
            "telemetry-egress.json",
        )
    trace_id = (m.get("telemetry") or {}).get("trace_id")
    put("trace", bool(trace_id) or None, f"trace {trace_id}" if trace_id else "no trace recorded", "manifest.json")
    return out


# ---------------------------------------------------------------------------------------------- controls


@dataclass(frozen=True)
class Control:
    framework: str  # "ISO/IEC 27001:2022" | "SOC 2"
    id: str
    title: str  # our own short description, never the standard's text
    facts: tuple[str, ...]


ISO = "ISO/IEC 27001:2022 Annex A"
SOC2 = "SOC 2 (TSC 2017, rev. 2022)"
CONTROLS: tuple[Control, ...] = (
    Control(
        ISO,
        "A.5.8",
        "Security built into how work is planned and run",
        ("workflow_versioned", "change_risk", "code_review"),
    ),
    Control(ISO, "A.5.15", "Who may do what is controlled", ("requested_by", "spec_approved")),
    Control(ISO, "A.5.28", "Evidence is collected and kept intact", ("sealed", "signed", "events")),
    Control(ISO, "A.5.33", "Records are protected from change", ("sealed", "signed")),
    Control(ISO, "A.8.4", "Source code access is controlled", ("source_commit", "codeowners")),
    Control(
        ISO, "A.8.8", "Technical vulnerabilities are managed", ("image_scan", "dependency_updates", "lockfile", "sbom")
    ),
    Control(ISO, "A.8.9", "Configuration is managed", ("pack_recorded", "workflow_versioned", "source_commit")),
    Control(ISO, "A.8.15", "Activity is logged", ("events", "structured_logs")),
    Control(ISO, "A.8.16", "Systems are monitored", ("metrics", "tracing", "health_endpoints")),
    Control(ISO, "A.8.20", "Networks are secured", ("egress_proved",)),
    Control(ISO, "A.8.24", "Cryptography is used appropriately", ("signed",)),
    Control(
        ISO,
        "A.8.25",
        "A secure development life cycle is followed",
        ("workflow_versioned", "code_review", "tests_traced", "readiness"),
    ),
    Control(ISO, "A.8.26", "Security requirements are stated for applications", ("spec_approved", "tests_traced")),
    Control(ISO, "A.8.27", "Systems are designed securely", ("design_docs", "container_nonroot")),
    Control(ISO, "A.8.28", "Code is written securely", ("code_review", "secret_scan", "change_risk")),
    Control(
        ISO, "A.8.29", "Security is tested in development and acceptance", ("tests_traced", "e2e_tests", "image_scan")
    ),
    Control(
        ISO, "A.8.32", "Changes are managed", ("requested_by", "spec_approved", "code_review", "delivered", "sealed")
    ),
    Control(SOC2, "CC2.1", "Quality information supports internal control", ("sealed", "events", "trace")),
    Control(SOC2, "CC6.1", "Logical access is restricted and authorised", ("requested_by", "spec_approved")),
    Control(SOC2, "CC6.6", "Boundaries limit what systems can reach", ("egress_proved",)),
    Control(
        SOC2,
        "CC6.8",
        "Unauthorised or malicious software is prevented or detected",
        ("image_scan", "secret_scan", "change_risk"),
    ),
    Control(
        SOC2,
        "CC7.1",
        "Vulnerabilities and configuration changes are detected",
        ("image_scan", "dependency_updates", "sbom"),
    ),
    Control(SOC2, "CC7.2", "Systems are monitored for anomalies", ("metrics", "tracing", "health_endpoints")),
    Control(
        SOC2,
        "CC8.1",
        "Changes are authorised, designed, tested, approved and recorded",
        ("requested_by", "spec_approved", "code_review", "tests_traced", "sealed"),
    ),
)


def judge(control: Control, found: dict[str, Fact]) -> tuple[str, list[Fact]]:
    """evidenced: every fact shown; partial: some shown, the rest not in the evidence; gap: one contradicted;
    not covered: nothing in the evidence (pure)."""
    have = [found[k] for k in control.facts if k in found]
    if any(f.ok is False for f in have):
        return "gap", have
    shown = [f for f in have if f.ok]
    if shown and len(shown) == len(control.facts):
        return "evidenced", have
    if shown:
        return "partial", have
    return "not covered", have


@dataclass
class Report:
    product: str
    change: str
    iteration: int | None
    status: str
    manifest_sha256: str
    signed: bool
    generated_at: str
    disclaimer: str = DISCLAIMER
    rows: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, dict[str, int]] = field(default_factory=dict)


def build(folder: Path, now: datetime | None = None) -> Report:
    found = facts(folder)
    m = _json(folder, "manifest.json") or {}
    run, order = m.get("run") or {}, m.get("order") or {}
    digest = (
        hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest()
        if (folder / "manifest.json").is_file()
        else ""
    )
    rep = Report(
        product=str(order.get("title") or order.get("product") or ""),
        change=str(run.get("id") or ""),
        iteration=run.get("iteration"),
        status=str(run.get("status") or ""),
        manifest_sha256=digest,
        signed=bool(found.get("signed") and found["signed"].ok),
        generated_at=(now or datetime.now(UTC)).isoformat(),
    )
    for c in CONTROLS:
        state, have = judge(c, found)
        rep.rows.append({**asdict(c), "facts": [asdict(f) for f in have], "state": state})
        rep.summary.setdefault(c.framework, {}).setdefault(state, 0)
        rep.summary[c.framework][state] += 1
    return rep


_STATE_TEXT = {
    "evidenced": "Supported by the evidence",
    "partial": "Partly supported",
    "gap": "Evidence shows a gap",
    "not covered": "Not in this evidence",
}


def html_report(rep: Report) -> str:
    e = html.escape

    def table(framework: str) -> str:
        rows = []
        for r in rep.rows:
            if r["framework"] != framework:
                continue
            facts_html = (
                "".join(
                    f"<li><span class='f {('ok' if f['ok'] else 'bad' if f['ok'] is False else 'na')}'>"
                    f"{'✓' if f['ok'] else '✗' if f['ok'] is False else '–'}</span> {e(f['detail'])} "
                    f"<code>{e(f['source'])}</code></li>"
                    for f in r["facts"]
                )
                or "<li>nothing in this evidence</li>"
            )
            rows.append(
                f"<tr><th scope='row'>{e(r['id'])}</th><td>{e(r['title'])}</td>"
                f"<td class='s {e(r['state'].replace(' ', '-'))}'>{e(_STATE_TEXT[r['state']])}</td>"
                f"<td><ul>{facts_html}</ul></td></tr>"
            )
        return (
            f"<h2>{e(framework)}</h2><table><thead><tr><th>Control</th><th>What it asks, in short</th>"
            f"<th>Status</th><th>Evidence</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
        )

    summary = "".join(
        f"<li><strong>{e(fw)}</strong>: "
        + ", ".join(f"{n} {e(_STATE_TEXT[s].lower())}" for s, n in sorted(states.items()))
        + "</li>"
        for fw, states in rep.summary.items()
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{e(TITLE)}: {e(rep.product)}</title>
<style>
body{{font:14px/1.5 system-ui,sans-serif;margin:2rem auto;max-width:1100px;padding:0 1rem;color:#1b1f24}}
h1{{font-size:1.4rem}} table{{border-collapse:collapse;width:100%;margin:.5rem 0 2rem}}
th,td{{border:1px solid #d0d7de;padding:.4rem .5rem;vertical-align:top;text-align:left}}
thead th{{background:#f6f8fa}} ul{{margin:0;padding-left:1rem}} code{{font-size:.85em;color:#57606a}}
.s.evidenced{{color:#1a7f37}} .s.partial,.s.not-covered{{color:#9a6700}} .s.gap{{color:#cf222e;font-weight:600}}
.f.ok{{color:#1a7f37}} .f.bad{{color:#cf222e}} .f.na{{color:#57606a}}
.note{{background:#fff8c5;border:1px solid #d4a72c;padding:.6rem .8rem;border-radius:6px}}
@media print{{body{{margin:0}} .note{{break-inside:avoid}} tr{{break-inside:avoid}}}}
</style></head><body>
<h1>{e(TITLE)}</h1>
<p><strong>{e(rep.product)}</strong> · change {e(rep.change)} (iteration {e(str(rep.iteration))})
· status {e(rep.status)}</p>
<p>Evidence manifest SHA-256 <code>{e(rep.manifest_sha256)}</code> ·
{"signed" if rep.signed else "<strong>not signed</strong>"} ·
generated {e(rep.generated_at)} from the sealed bundle, which the factory verified before rendering.</p>
<p class="note">{e(rep.disclaimer)}</p>
<ul>{summary}</ul>
{table(ISO)}
{table(SOC2)}
<p><small>Control identifiers are those of ISO/IEC 27001:2022 Annex A and the AICPA 2017 Trust Services Criteria
(revised points of focus, 2022). Descriptions are our own short summaries, not the standards' text.</small></p>
</body></html>
"""


def csv_report(rep: Report) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["framework", "control", "description", "status", "evidence", "files"])
    for r in rep.rows:
        w.writerow(
            [
                r["framework"],
                r["id"],
                r["title"],
                r["state"],
                "; ".join(f["detail"] for f in r["facts"]),
                " ".join(sorted({f["source"] for f in r["facts"]})),
            ]
        )
    return buf.getvalue()


class CompliancePack:
    """The `report_pack` the core lists and renders (ADR-0051)."""

    id = PACK_ID
    title = TITLE

    def render(self, evidence_folder: Path) -> dict[str, bytes]:
        rep = build(Path(evidence_folder))
        return {
            "compliance-report.html": html_report(rep).encode(),
            "compliance-report.json": (json.dumps(asdict(rep), indent=2) + "\n").encode(),
            "control-map.csv": csv_report(rep).encode(),
        }


class GatedPack:
    """Renders only while the licence covers `compliance`; asked before every render, never only at start."""

    def __init__(self, pack: CompliancePack, live: Any) -> None:
        self.pack, self.live = pack, live
        self.id, self.title = pack.id, pack.title

    def render(self, evidence_folder: Path) -> dict[str, bytes]:
        if not self.live.grants(FEATURE):
            raise PermissionError(self.live.why_not(FEATURE))
        return self.pack.render(evidence_folder)
