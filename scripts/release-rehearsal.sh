#!/usr/bin/env bash
# The v0.1.0 release rehearsal (phase E): a FRESH install from the public images takes one product through the whole
# journey, then its sealed evidence is verified away from the factory. Run on a clean machine with Docker.
#
#   scripts/release-rehearsal.sh TAG=v0.1.0-rc1 [OWNER=priyasaravana] [WORK=/tmp/af-rehearsal]
#
# It prints each step and stops at the first failure; the evidence bundle and the timings go in WORK for the plan.
set -euo pipefail
for a in "$@"; do export "${a?}"; done
: "${TAG:?TAG=<the release tag to rehearse> is required}"
OWNER=${OWNER:-priyasaravana}
WORK=${WORK:-/tmp/af-rehearsal}
mkdir -p "$WORK"
start=$(date -u +%s)
step() { printf '\n== %s (%ss)\n' "$1" "$(( $(date -u +%s) - start ))"; }

step "1. fresh checkout of $TAG"
rm -rf "$WORK/src" && git clone --quiet --depth 1 --branch "$TAG" "https://github.com/$OWNER/agent-factory" "$WORK/src"
cd "$WORK/src"
step "2. the published images verify (cosign) and are the editions they say"
for img in agent-factory agent-factory-auth agent-factory-web; do
  docker pull --quiet "ghcr.io/$OWNER/$img:$TAG" >/dev/null
  if command -v cosign >/dev/null; then
    cosign verify "ghcr.io/$OWNER/$img:$TAG" --certificate-oidc-issuer https://token.actions.githubusercontent.com \
      --certificate-identity-regexp "^https://github.com/$OWNER/agent-factory/" >/dev/null
  else
    echo "   (cosign not installed: signatures not checked)"
  fi
done
docker run --rm --entrypoint agent-factory "ghcr.io/$OWNER/agent-factory:$TAG" edition --require core
step "3. practice mode up"
cp .env.example .env
make up
step "4. one product, from the home page's API, through the journey (practice mode)"
python3 web/e2e/smoke.py 2>&1 | tail -5
step "5. the delivered change's evidence, verified away from the factory"
fp=$(docker compose exec -T factory agent-factory evidence-key show | sed -n 's/^fingerprint: //p')
change=$(docker compose exec -T factory sh -c 'ls -t /data/artifacts | head -1')
docker compose cp "factory:/data/artifacts/$change" "$WORK/evidence-$change"
python3 scripts/verify-evidence.py "$WORK/evidence-$change" --fingerprint "$fp"
step "done: record the time, the bundle ($WORK/evidence-$change) and anything that needed a person in the plan"
