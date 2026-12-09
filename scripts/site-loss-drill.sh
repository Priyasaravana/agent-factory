#!/usr/bin/env bash
# Site-loss drill (issue #236, docs/recovery.md): run on the STANDBY machine, never on the one you are protecting.
# It restores the newest off-host backup into this checkout, starts the factory, verifies every sealed evidence
# bundle against the old factory's published key, promotes the release records from the mirror, and prints the
# recovery time (RTO) and the data lost (RPO) for `agent-factory factory-drill passed --rto-minutes … --rpo-minutes …`.
#
#   scripts/site-loss-drill.sh BACKUP=<path to agent-factory-<timestamp>.tar.age> FINGERPRINT=SHA256:… \
#                              [MIRROR=<checkout of the mirror repository>] [LOST_AT=<ISO time the site was lost>]
#
# LOST_AT defaults to now: the RPO is then the backup's age. Nothing here touches the products' clusters.
set -euo pipefail
cd "$(dirname "$0")/.."
for a in "$@"; do export "${a?}"; done
: "${BACKUP:?BACKUP=<backup file or folder> is required}"
: "${FINGERPRINT:?FINGERPRINT=<the evidence key fingerprint of the lost factory> is required}"
start=$(date -u +%s)
lost=$start
if [ -n "${LOST_AT:-}" ]; then
  lost=$(python3 -c 'import sys, datetime; print(int(datetime.datetime.fromisoformat(sys.argv[1]).timestamp()))' "$LOST_AT")
fi
stamp=$(basename "$BACKUP" | sed -n 's/^agent-factory-\([0-9]\{8\}-[0-9]\{6\}\).*/\1/p')
[ -n "$stamp" ] || { echo "refused: can't read the backup's time from its name ($BACKUP)" >&2; exit 2; }
taken=$(python3 -c "import sys,datetime;print(int(datetime.datetime.strptime(sys.argv[1],'%Y%m%d-%H%M%S').replace(tzinfo=datetime.timezone.utc).timestamp()))" "$stamp")

echo "== 1. restore $BACKUP"
./scripts/restore.sh "$BACKUP"
echo "== 2. start the factory and wait for health"
docker compose up -d
for _ in $(seq 1 90); do
  docker compose exec -T -u factory factory curl -fsS http://localhost:8000/api/health >/dev/null 2>&1 && break
  sleep 2
done
docker compose exec -T -u factory factory curl -fsS http://localhost:8000/api/health >/dev/null
echo "== 3. verify every sealed evidence bundle against $FINGERPRINT"
fails=0
for m in .factory-data/artifacts/*/manifest.json; do
  [ -f "$m" ] || continue
  python3 scripts/verify-evidence.py "$(dirname "$m")" --fingerprint "$FINGERPRINT" >/dev/null || { echo "  does not verify: $(dirname "$m")"; fails=$((fails+1)); }
done
[ "$fails" -eq 0 ] || { echo "refused: $fails evidence bundle(s) don't verify" >&2; exit 1; }
if [ -n "${MIRROR:-}" ]; then
  echo "== 4. promote the healthy-release records from the mirror"
  docker compose cp "$MIRROR" factory:/tmp/mirror
  docker compose exec -T -u factory factory agent-factory mirror promote /tmp/mirror --fingerprint "$FINGERPRINT" --confirm
fi
end=$(date -u +%s)
rto=$(( (end - start + 59) / 60 ))
rpo=$(( (lost - taken + 59) / 60 ))
echo "== result: RTO ${rto} min (restore to a verified, running factory), RPO ${rpo} min (backup age at the loss)"
echo "record it:  docker compose exec -T -u factory factory agent-factory factory-drill passed --by \"<you>\" \\"
echo "              --note \"site-loss drill on <host>: backup ${stamp} restored, evidence verified\" \\"
echo "              --rto-minutes ${rto} --rpo-minutes ${rpo}"
