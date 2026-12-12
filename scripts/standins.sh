#!/usr/bin/env bash
# The stand-ins the acceptance tests in licensed/tests/standins run against: real, independent implementations of
# what the licensed features talk to. Each is pinned by version and SHA-256 (the projects' own published sums,
# cross-checked when pinned); a download that doesn't match is refused and removed.
#
#   scripts/standins.sh fetch     download and unpack into .cache/standins (or $AF_STANDINS_DIR)
#   scripts/standins.sh test      fetch, then run them (Keycloak needs Java 21; moto comes from the `standins` extra)
#
# Keycloak 26.8.2: OIDC and SAML identity provider.  Vector 0.62.0: HTTPS NDJSON, Splunk HEC and syslog/TLS
# collector.  moto (pip, `standins` extra, locked): AWS KMS.  Nothing they run leaves 127.0.0.1.
set -euo pipefail
cd "$(dirname "$0")/.."
DIR="${AF_STANDINS_DIR:-$PWD/.cache/standins}"

KEYCLOAK_VERSION=26.8.2
IDP_TARBALL_SHA256=dd124787283918bc597628887168333465ee2a811a389e0003569e52be7e487f
VECTOR_VERSION=0.62.0
COLLECTOR_TARBALL_SHA256=41fd728f007bbac1f5d12e9fcea569879d1fb8819f3b55f62c54173b3bc0a6f9

fetch_one() {  # name url sha256 marker
  local name=$1 url=$2 sum=$3 marker=$4
  if [ -e "$DIR/$marker" ]; then echo "  $name: present"; return; fi
  local tmp="$DIR/$name.download"
  curl -fsSL --retry 3 -o "$tmp" "$url"
  if ! echo "$sum  $tmp" | sha256sum -c --quiet -; then
    rm -f "$tmp"
    echo "  $name: checksum mismatch, refused" >&2
    exit 1
  fi
  tar -xzf "$tmp" -C "$DIR"
  rm -f "$tmp"
  echo "  $name: fetched and checked"
}

fetch() {
  mkdir -p "$DIR"
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64) ;;
    *) echo "stand-ins are pinned for Linux x86_64 (CI); on other machines run them in CI" >&2; exit 2 ;;
  esac
  fetch_one keycloak \
    "https://github.com/keycloak/keycloak/releases/download/$KEYCLOAK_VERSION/keycloak-$KEYCLOAK_VERSION.tar.gz" \
    "$IDP_TARBALL_SHA256" "keycloak-$KEYCLOAK_VERSION/bin/kc.sh"
  fetch_one vector \
    "https://github.com/vectordotdev/vector/releases/download/v$VECTOR_VERSION/vector-$VECTOR_VERSION-x86_64-unknown-linux-musl.tar.gz" \
    "$COLLECTOR_TARBALL_SHA256" "vector-x86_64-unknown-linux-musl/bin/vector"
}

case "${1:-}" in
  fetch) fetch ;;
  test)
    fetch
    cd licensed
    AF_STANDINS=1 AF_STANDINS_DIR="$DIR" uv run --python 3.12 --extra dev --extra standins \
      pytest tests/standins -q -p no:cacheprovider "${@:2}"
    ;;
  *) sed -n '2,10p' "$0"; exit 2 ;;
esac
