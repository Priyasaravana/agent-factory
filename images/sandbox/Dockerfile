# syntax=docker/dockerfile:1
# Node.js for existing repos' own checks (npm test, ADR-0033), taken from the official image.
FROM node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS node

# Agent sandbox image (ADR-0014). Built by the engine INSIDE dind on first start
# (agent_factory.sandbox.SandboxManager), from a context it assembles:
#   Dockerfile (this file), claude (the CLI the engine's Agent SDK bundles),
#   plugin/ (the factory's own skills), egress.py (the allowlist proxy).
# It holds tools only: no credentials, no Docker CLI, no kubectl, no engine.
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

RUN apt-get update && apt-get install -y --no-install-recommends \
      bash git make curl jq ripgrep ca-certificates procps less \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.8@sha256:1d31be550ff927957472b2a491dc3de1ea9b5c2d319a9cea5b6a48021e2990a6 /uv /uvx /usr/local/bin/
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version && npm --version

# CVE-2026-137199: the pinned Node image bundles npm with cross-spawn 7.0.6.
# Keep npm's existing dependency tree and replace the affected package with the verified registry release.
RUN curl -fsSL https://registry.npmjs.org/cross-spawn/-/cross-spawn-7.1.0.tgz -o /tmp/cross-spawn.tgz \
    && echo "fcf1d4215d71fe164ba4937c2a6c95d9a6244fca65978463439f539a1c242fff41e0774eb65050da9a2cea207671f551ce91879371d79516bcb1d558acf8c863  /tmp/cross-spawn.tgz" | sha512sum -c - \
    && tar -xzf /tmp/cross-spawn.tgz -C /usr/local/lib/node_modules/npm/node_modules/cross-spawn --strip-components=1 \
    && rm /tmp/cross-spawn.tgz \
    && node -e "const p='/usr/local/lib/node_modules/npm/node_modules/cross-spawn'; if (require(p + '/package.json').version !== '7.1.0' || typeof require(p) !== 'function') process.exit(1)"

# Interpreters for the generated apps, independent of this image's own Python:
# an app pins its version (.python-version) and uv picks it from here, offline
# (UV_PYTHON_DOWNLOADS=never at run time). Adding a version here is how the
# factory lets apps move to a newer Python; engine/tests/test_python_versions.py
# checks the golden path's pin is on this list.
ARG APP_PYTHONS="3.12 3.13 3.14"
ENV UV_PYTHON_INSTALL_DIR=/opt/python
# The interpreters are downloaded from GitHub releases: retry with backoff so a
# transient network or rate-limit error does not fail the whole image build.
RUN set -e; \
    for attempt in 1 2 3 4; do \
      if UV_HTTP_TIMEOUT=120 uv python install ${APP_PYTHONS}; then break; fi; \
      if [ "$attempt" = 4 ]; then echo "uv python install failed 4 times" >&2; exit 1; fi; \
      echo "uv python install failed (attempt $attempt/4), retrying" >&2; sleep $((attempt * 15)); \
    done; \
    chmod -R a+rX /opt/python && uv python list --only-installed

# Optional layers (ADR-0041 §4): built only when an installed stack pack lists them in its
# `toolchain`; the engine passes them as BROWSERS (agent_factory.sandbox.toolchain). Chromium is
# installed for the Playwright version below, which a web pack's template pins exactly
# (engine/tests/test_nextjs_pack.py checks they match).
ARG BROWSERS=""
ARG PLAYWRIGHT_VERSION="1.64.1"
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
RUN set -e; \
    case ",${BROWSERS}," in \
      *,chromium,*) \
        npx -y "playwright@${PLAYWRIGHT_VERSION}" install --with-deps --only-shell chromium \
        && rm -rf /var/lib/apt/lists/* /root/.npm && chmod -R a+rX /opt/pw-browsers ;; \
    esac

COPY claude /usr/local/bin/claude
COPY plugin /opt/factory/plugin
COPY egress.py /opt/egress.py
RUN chmod 0755 /usr/local/bin/claude && chmod -R a+rX /opt/factory /opt/egress.py \
    && useradd --uid 10001 --home-dir /home/agent --no-create-home agent \
    && git config --system --add safe.directory '*' \
    && git config --system init.defaultBranch main

USER 10001
ENV HOME=/home/agent \
    PATH=/home/agent/.local/bin:$PATH \
    UV_PYTHON_DOWNLOADS=never \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
WORKDIR /home/agent
CMD ["claude", "--version"]
