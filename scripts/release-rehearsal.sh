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
OWNER=${OWNER:-Priyasaravana}
REGISTRY_OWNER=$(printf '%s' "$OWNER" | tr '[:upper:]' '[:lower:]')
WORK=${WORK:-/tmp/af-rehearsal}
mkdir -p "$WORK"
WORK=$(cd "$WORK" && pwd)
command -v cosign >/dev/null || { echo "cosign is required" >&2; exit 1; }
start=$(date -u +%s)
step() { printf '\n== %s (%ss)\n' "$1" "$(( $(date -u +%s) - start ))"; }

step "1. fresh checkout of $TAG"
[ ! -e "$WORK/src" ] || { echo "choose a fresh WORK directory: $WORK/src already exists" >&2; exit 1; }
git clone --quiet --depth 1 --branch "$TAG" "https://github.com/$OWNER/agent-factory" "$WORK/src"
cd "$WORK/src"
step "2. the published images verify (cosign) and are the editions they say"
verified_image() {
  local image="ghcr.io/$REGISTRY_OWNER/$1:$TAG" digest
  docker pull --quiet "$image" >/dev/null
  digest=$(docker image inspect --format '{{index .RepoDigests 0}}' "$image")
  cosign verify "$digest" --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-identity "https://github.com/$OWNER/agent-factory/.github/workflows/release.yml@refs/tags/$TAG" >/dev/null
  printf '%s\n' "$digest"
}
factory_image=$(verified_image agent-factory)
auth_image=$(verified_image agent-factory-auth)
web_image=$(verified_image agent-factory-web)
docker run --rm --entrypoint agent-factory "$factory_image" edition --require core
step "3. practice mode up"
cp .env.example .env
mkdir -p .factory-data .secrets/auth
cat > "$WORK/compose.release.yaml" <<EOF
services:
  factory-init:
    image: $factory_image
  factory:
    image: $factory_image
  auth:
    image: $auth_image
  web:
    image: $web_image
EOF
export COMPOSE_FILE="docker-compose.yml:$WORK/compose.release.yaml"
export FACTORY_ADMIN_PASSWORD
FACTORY_ADMIN_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
docker compose up -d --no-build --wait
step "4. one product, from the home page's API, through the journey (practice mode)"
python3 web/e2e/smoke.py 2>&1 | tail -5
step "5. the delivered change's evidence, verified away from the factory"
fp=$(docker compose exec -T -u factory factory agent-factory evidence-key show | sed -n 's/^fingerprint: //p')
change=$(docker compose exec -T -u factory factory sh -c 'ls -t /data/artifacts | head -1')
docker compose cp "factory:/data/artifacts/$change" "$WORK/evidence-$change"
python3 scripts/verify-evidence.py "$WORK/evidence-$change" --fingerprint "$fp"
step "done: record the time, the bundle ($WORK/evidence-$change) and anything that needed a person in the plan"
