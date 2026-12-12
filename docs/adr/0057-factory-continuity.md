# ADR-0057: Factory continuity: single instance said out loud, a release mirror, a measured drill

**Status:** proposed · 2026-12-01 (issue #236; phase A). Numbered after the telemetry and compliance ADRs on their
own branches; it may need a bump.

## Context
The vision promises a factory that is not a single point of failure for the products it runs, and the enterprise
integration plan found that this is not yet true: today the factory is the only deployer, the only holder of the
"last healthy release" record, the only monitor and the only place its backups are kept. The stations-and-teams
plan set the invariant (products keep running and stay monitored while the control plane is down) and the targets
(RPO ≤ 1 hour, RTO ≤ 1 hour), and slice 0 made `operate.respond: auto` wait for a recorded restore drill. Issue #236
asks to ship the single-instance warning and recovery guidance now, track a SaaS standby, a promotable read-only Git
mirror and two-cloud recovery, and close only when a site-loss drill shows failover and failback with measured RTO
and RPO. Saravana asked on 2026-12-01 for the mirror to be built now, not only designed.

## Decision
1. **Say it.** `make up` and `agent-factory continuity` state that the install is a single instance and what a host
   loss stops; [docs/recovery.md](../recovery.md) is the runbook (backups off the host, the mirror, failover,
   failback, the drill).
2. **The healthy-release mirror.** After every recorded release and every incident rollback, the engine pushes one
   record per product to a Git repository the customer names (`continuity.mirror`): the healthy release and the one
   before it (namespace, Helm release, revision, image, digest), never a secret. Each record is signed with the
   evidence key over a domain prefix (`agent-factory/healthy-release/v1\n` + the bytes), so a record's signature can
   never stand for a manifest's. Pushes are fast-forward only, never forced; a failure is recorded and never in a
   change's way.
3. **Use it without the factory.** `scripts/rollback-from-mirror.py` (standard library, `ssh-keygen`, `helm`) checks
   the signature against a fingerprint given out of band, then Helm's own history, then asks before rolling back.
4. **Promote from it.** `agent-factory mirror promote` gives a restored or new factory the mirror's newer records,
   after the same signature check, and puts those products under the post-restore reconciliation (incident response
   asks until a reading matches the live release).
5. **Measure it.** `scripts/site-loss-drill.sh` restores the newest off-host backup on a standby, verifies every
   evidence bundle against the fingerprint, promotes from the mirror and prints RTO and RPO; `factory-drill` records
   them. Issue #236 stays open until a failover and failback drill is recorded in docs/recovery.md.
6. **Designed, not built:** a warm SaaS standby (a second factory reading the mirror and the backup stream, promoted
   by a person, never two writers) and two-cloud recovery (backups and the mirror replicated to a second provider;
   products' own clusters stay the customer's). Both are backlog entries in the plan.

## Consequences
- A host loss stops changes, not service; rolling back no longer waits for the factory.
- The customer owns one more repository, holding identities and digests only.
- Two factories must never act on the same products; failback stops the standby, and the mirror's `factory.json`
  shows which one wrote last.

## Best practices
Mapped to [practices.md](../practices.md) and the [threat model](../security/threat-model.md).

| Practice | How this decision meets it |
|---|---|
| §5 Reliability | RPO and RTO targets set and measured by a drill, not assumed; a rollback path that doesn't need the factory. |
| §7 Security: integrity | Mirror records signed with domain separation; checked against a fingerprint given out of band. |
| §7 Security: secrets | The mirror holds identities and digests only; its token is a reference, through the environment. |
| §6 Enterprise governance | The customer keeps the record of what is healthy where, in a repository they control. |
