#!/usr/bin/env bash
# The release's image names, as NAME=value lines for $GITHUB_ENV (.github/workflows/release.yml).
#   scripts/release-names.sh -arm64     one machine's build: ghcr.io/<owner>/agent-factory:<tag>-arm64
#   scripts/release-names.sh ""         the joined image:    ghcr.io/<owner>/agent-factory:<tag>
# <tag> is the pushed v* tag, else dev-<commit> (a run started by hand).
set -euo pipefail
suffix=${1-}
base="ghcr.io/$(printf '%s' "$GITHUB_REPOSITORY_OWNER" | tr '[:upper:]' '[:lower:]')/agent-factory"
case "$GITHUB_REF" in
  refs/tags/v*) tag=$GITHUB_REF_NAME ;;
  *) tag="dev-$(printf '%s' "$GITHUB_SHA" | cut -c1-12)" ;;
esac
tag=$tag$suffix
echo "CORE=$base:$tag"
echo "ENTERPRISE=$base-enterprise:$tag"
echo "AUTH_CORE=$base-auth:$tag"
echo "AUTH_ENTERPRISE=$base-auth-enterprise:$tag"
echo "WEB=$base-web:$tag"
