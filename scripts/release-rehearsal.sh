#!/usr/bin/env bash
# The v0.1.0 release rehearsal (phase E): a FRESH install from the public images takes one product through the whole
# journey, then its sealed evidence is verified away from the factory. Runs on Intel/AMD and ARM, and beside a factory
# you already have: it is its own instance (af-rehearsal: own containers, data and ports). Needs Docker, cosign and uv.
# Remove it afterwards: docker compose -p af-rehearsal down -v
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
for tool in cosign uv; do command -v "$tool" >/dev/null || { echo "$tool is required (make doctor says how)" >&2; exit 1; }; done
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
python3 scripts/instance.py af-rehearsal
mkdir -p .factory-data .secrets/auth
ui=http://localhost:$(sed -n 's/^FACTORY_UI_PORT=//p' .env)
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
python3 scripts/doctor.py
docker compose up -d --no-build --wait --wait-timeout 1800
step "4. one product, from the home page's API, through the journey (practice mode)"
uv run -q --python 3.12 --with playwright python -m playwright install chromium
BASE_URL=$ui uv run -q --python 3.12 --with playwright python web/e2e/smoke.py 2>&1 | tail -5
step "5. the delivered change's evidence, verified away from the factory"
fp=$(docker compose exec -T -u factory factory agent-factory evidence-key show | sed -n 's/^fingerprint: //p')
change=$(docker compose exec -T -u factory factory sh -c 'ls -t /data/artifacts | head -1')
docker compose cp "factory:/data/artifacts/$change" "$WORK/evidence-$change"
python3 scripts/verify-evidence.py "$WORK/evidence-$change" --fingerprint "$fp"
step "done: record the time, the bundle ($WORK/evidence-$change) and anything that needed a person in the plan"
