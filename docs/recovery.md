# Recovery: when the factory's host is lost

Issue #236, [ADR-0057](adr/0057-factory-continuity.md). Read this before you depend on the factory.

## What a single instance means
A standalone install is **one instance**: one host runs the factory, its database, its evidence and its keys.
`make up` says so every time. If that host is lost:

- **Products on their own clusters keep running**, and their monitoring (when it is external, as recommended) keeps
  alerting. The factory is the control plane, not the data path.
- **Changes and incident response stop** until the factory is back.
- **Products on the local kind cluster stop with it**: they live inside the factory's own Docker. That is why they
  are capped at the pilot tier.

## What keeps the loss small
| | How | Target |
|---|---|---|
| Encrypted backups, **off this host** | `make backup` (age-encrypted, S-17) on a schedule, then copy `backups/` elsewhere (object storage, another machine) | RPO ≤ 1 hour |
| The healthy-release mirror | `continuity.mirror` in `config.local.yaml`: a Git repository you control, pushed after every release and rollback | Roll back without the factory |
| A standby machine with a checkout | Docker, this repository, the backup key, the evidence key fingerprint | RTO ≤ 1 hour |
| A drill | `scripts/site-loss-drill.sh` on the standby, recorded with `agent-factory factory-drill` | Proven, not assumed |

Check where you stand: `docker compose exec -u factory factory agent-factory continuity`.

### The mirror
```yaml
# .agent-factory/config.local.yaml
continuity:
  mirror:
    repo: https://github.com/<your-org>/factory-releases
    branch: main
    token_ref: env://RELEASE_MIRROR_TOKEN   # a token that can push to that repository only
```
Each product gets `releases/<product>.json` (the healthy release and the one before it: namespace, Helm release,
revision, image, digest) and a signature beside it. The repository holds no secrets. Publish the evidence key's
fingerprint (`agent-factory evidence-key show`) where the people who would use the mirror will find it.

## During an outage: roll a product back without the factory
```bash
git clone https://github.com/<your-org>/factory-releases && cd agent-factory
scripts/rollback-from-mirror.py ../factory-releases/releases/<product>.json --fingerprint SHA256:…   # or --previous
```
It checks the signature against the fingerprint you give (never one taken from the mirror alone), checks Helm's own
history, shows what it will do and asks. It needs only Python, `ssh-keygen`, `helm` and your kubeconfig.

## Failover: bring the factory up on the standby
1. On the standby: `make site-loss-drill ARGS="BACKUP=<newest backup> FINGERPRINT=SHA256:… MIRROR=<mirror checkout>"`.
   It restores the backup, starts the factory, verifies every sealed evidence bundle against the fingerprint,
   promotes newer release records from the mirror (`agent-factory mirror promote`), and prints the RTO and RPO.
2. Point people (DNS, the bookmark) at the standby. Incident response runs in **ask** mode for every product until a
   reading has matched its recorded release with the live one.
3. Record it: `agent-factory factory-drill passed --by … --note … --rto-minutes … --rpo-minutes …`.

## Failback
1. Take a backup on the standby (`make backup`) once nothing is running.
2. Restore it on the rebuilt primary (`make restore BACKUP=…`), start it, and check `agent-factory continuity`.
3. Stop the standby (`docker compose down`): two factories must never deploy to the same products. The mirror shows
   which factory wrote last (`factory.json`).

## The drill that closes issue #236
Run it once end to end on a second machine: failover, a change delivered on the standby, failback. Record the
measured RTO and RPO here and in the plan.

| Date | Who | Failover RTO | RPO | Failback | Notes |
|---|---|---|---|---|---|
| (not run yet) | | | | | |

## Designed, not built
A warm SaaS standby and recovery to a second cloud are described in ADR-0057 and tracked in the plan's backlog.
