# ADR-0056: The compliance report pack

**Status:** proposed · 2026-12-01 (phase D, licence feature `compliance`). Numbered after the telemetry ADR (phase C,
on its own branch).

## Context
Phase D's last paid feature turns a change's sealed evidence into something an auditor or a customer's security
team reads: which controls of the frameworks they work to does this change's evidence support? Two frameworks come
up first in UK and EU scale-ups and regulated buyers: ISO/IEC 27001:2022 (Annex A) and the AICPA SOC 2 Trust
Services Criteria. ADR-0051 left the `report_pack` extension point for this.

Three constraints shape it. A factory can't make an organisation compliant or certified; that is an accredited
auditor's judgement about the whole management system. The standards' text is copyrighted. And a report is only as
good as the evidence it reads: it must never state what the bundle doesn't prove.

## Decision
1. **A licensed report pack** (`licensed/…/compliance`, feature `compliance`) registered at `report_pack`. Each render
   asks the live licence first (`GatedPack`); a lapsed licence refuses with the reason.
2. **Built only from the sealed folder.** The core verifies the seal (hashes and signature, `evidence.verify_seal`)
   before it hands the pack anything, refuses a bundle that doesn't verify, and gives the pack a copy, so nothing the
   pack does can touch the sealed evidence. Reports are never written into `artifacts/<change>/`: the API streams a
   zip (`GET /api/changes/{id}/reports/{pack}`) with the manifest's SHA-256 beside the report files.
3. **Facts, then controls.** The pack reads facts from named files (the manifest, its signature, review, traceability,
   readiness, change risk, image scan, SBOM, provenance, telemetry egress), each one shown, contradicted or "not in the
   evidence". A control maps to facts: **evidenced** (all shown), **partial** (some shown, the rest absent), **gap** (one
   contradicted) or **not covered**. Absent is never assumed to pass.
4. **Words.** "Aligned with", never "compliant" or "certified", with a disclaimer on every report. Control identifiers
   are the standards'; descriptions are our own short summaries, never the standards' text.
5. **Three files:** a printable, self-contained HTML report (everything escaped), a JSON report for tools, and a CSV
   control map.

## Consequences
- An auditor gets evidence references per control, checkable against the signed bundle with the standalone verifier.
- Coverage is honest and narrow: one change's evidence; organisational controls (HR, physical security, supplier
  management) are not mapped and stay out.
- More frameworks (NIST SSDF, the EU CRA's essential requirements) are a catalogue addition in the same pack.

## Best practices
Mapped to [practices.md](../practices.md) and the [threat model](../security/threat-model.md).

| Practice | How this decision meets it |
|---|---|
| Compliance & evidence | Every statement names its evidence file; a report is built only from a verified seal. |
| §7 Security: integrity | The pack reads a copy; the sealed folder is never written after the seal. |
| §7 Security: fail closed | A bundle that doesn't verify, or a lapsed licence, gets no report. |
| §6 Enterprise governance | "Aligned with" wording and a disclaimer: the factory never claims certification. |
