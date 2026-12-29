# Agent Software Factory

**Teams let agents build and run their software, because they can prove at any moment what was done, why, and that
it worked.** *Own the evidence, not the agent.*

A self-hosted, open-core factory that manages a product's whole life, from the first request to retirement. Agents
specify, design, build, test, deploy, operate, recover and retire; a deterministic engine moves the work between
stations, judges every outcome from evidence (never from the agent's own account), and seals a signed record that
anyone can verify away from the factory.

```
request ─► inception ─► design ─► develop ─► test ─► secure ─► deliver ─► operate ─► recover ─► retire
 (you)       agents and your tools work each station; the engine judges it and seals the evidence
```

## Why it's different
1. **The engine judges, the agents work.** Hidden scenarios the builder never sees, a safety floor nobody can remove,
   diff-based change risk, and readiness tiers computed from evidence.
2. **One sealed record across the whole life**, including operate, recover and retire. Every stopped change is
   sealed and signed (OpenSSH SSHSIG); `scripts/verify-evidence.py` checks a bundle with Python's standard library
   alone.
3. **Integrate, don't rebuild.** Scanners, CI, cloud services and other vendors' agents work as stations; their
   findings are normalised so the engine's policy decides.
4. **Self-hosted, open core (Apache-2.0)**, sandboxed agents, and data boundaries the owning team sets.

It is not a coding agent (it drives them), not an app host (products run on your clusters) and not an
observability tool (it restores service from recorded releases and keeps the record). The full vision, who it's for
and the goals are in [docs/planning/vision.md](docs/planning/vision.md).

## What's inside

- **Hybrid orchestration.** A deterministic pipeline (the *line*) moves work
  between stations. Agents built on the Claude Agent SDK do the judgment work
  *inside* the stations. An LLM never picks the route.
- **Two human touchpoints.** You give requirements (and answer questions only
  when intake has no safe assumption). After deploy, you give feedback.
  Optionally, a third: review the spec before anything is built.
- **Spec-driven.** Requirements become numbered items (R1, R2, …). Each one is
  traced to its scenarios, to its tagged tests and to a live result from a
  hidden scenario. An optional per-workflow gate lets a person approve, edit or
  send back the spec before build. You can also bring your own spec
  ([ADR-0017](docs/adr/0017-spec-driven-development.md)).
- **Evidence over claims.** Checks are deterministic. A **spec review** checks
  every requirement against the change before packaging, and the engine (not the
  reviewer) decides whether it passes
  ([ADR-0020](docs/adr/0020-spec-review-station.md)). Acceptance is done by an
  independent verifier agent. It runs **holdout scenarios** that the builder
  never sees against the live app.
- **Sandboxed agents.** Every agent session, and every run of code the agents
  wrote, gets a throw-away container that can write only its worktree, holds no
  factory secrets, and reaches only an egress allowlist
  ([ADR-0014](docs/adr/0014-agent-sandbox.md)). Check it with `make sandbox-check`.
- **No root in the factory's containers.** The factory, auth and web gateway
  run as non-root users with no Linux capabilities. The single root step is a
  one-shot, offline init container. Privileged dind (needed for the local kind
  cluster) is a documented, accepted risk
  ([ADR-0018](docs/adr/0018-least-privilege-containers.md)). Check it with
  `make privilege-check`.
- **Level 3 by default.** Generated apps start at agent-readiness Level 3:
  - CI, CODEOWNERS and pre-commit;
  - JSON logs, metrics and tracing;
  - a secret scan, SBOM and provenance.

  A Quality gate station holds every change to that bar ([practices](docs/practices.md)).
- **Checked before it starts.** Readiness checks cover the model, sandbox,
  Docker, cluster, free ports and credentials. They refuse a product in seconds,
  before any model usage, if something it needs is broken
  ([ADR-0015](docs/adr/0015-readiness-and-preflight.md)).
- **Every agent call on the record.** Model, turns, time, cost, tools used, a
  redacted transcript, and every action a guardrail refused
  ([ADR-0022](docs/adr/0022-agent-observability.md)).
- **Quality you can see by pillar.** Every readiness signal belongs to one of ten
  quality pillars (Well-Architected + ISO/IEC 25010). Changes, Outcomes and the sealed
  evidence show coverage per pillar, and pillars with no signals say so
  ([ADR-0024](docs/adr/0024-quality-pillars.md)).
- **Deploys to real clusters.** Any OCI registry and Helm to any cluster, with one
  ingress host per app and no app limit; try it locally with `make local-ingress`
  ([ADR-0026](docs/adr/0026-cluster-target.md)).
- **Measured before it ships.** Every new workflow version runs a fixed set of
  products against the active version: pass rate, autonomy, Level 3, cost and fix
  loops. With the `block` gate a version only goes live if nothing regressed
  ([ADR-0025](docs/adr/0025-evaluation-harness.md)).
- **Evidence you can hand over.** Every stopped change is sealed: events, spec,
  review, traceability, SBOM, provenance and transcripts, each with its SHA-256.
  The seal is re-checked on every view, and the whole set downloads as one zip
  ([ADR-0023](docs/adr/0023-evidence-manifest.md)).
- **Gets better with use.** After a change that needed help, the factory suggests
  short lessons for the agent that caused it. An admin accepts them into the
  workflow, versioned like any other change
  ([ADR-0021](docs/adr/0021-learning-from-runs.md)).
- **Outcomes, not activity.** The Outcomes page shows:
  - deliveries, lead time, change failure rate and recovery time;
  - autonomy (deliveries with no unplanned human help) and cost per delivered change;
  - where the time goes, and who the factory is waiting on right now.

  Every number has a written definition ([outcomes](docs/outcomes.md)).
- **API-first.** A Python engine (FastAPI) exposes an OpenAPI contract. The
  TypeScript UI (React + Vite, Tailwind + Radix components, ⌘K command palette,
  dark/light themes) uses types generated from that contract.

## Quick start

```bash
make doctor    # what this machine has and lacks, with the command that fixes each gap (changes nothing)
make start     # checks again, builds, starts, waits until ready, prints the address and the first sign-in
```

Works on Intel/AMD and ARM (Apple Silicon) with Docker. Open the address, create a product and watch the
workflow run. Already have a factory on this machine? Clone into a new folder and run `make instance NAME=af-test`
first: it gets its own data and free ports ([runbook](docs/runbook.md#a-second-factory)).

**Dry-run** simulates the agents and commands. Git is still real. Use it to
try the UI, gates, fix loops and resume without spending any model usage.

### Going live

1. Choose one model auth in `.env`. See [ADR-0005](docs/adr/0005-model-access.md).
   - **Subscription:** run `claude setup-token` on your Mac and paste the
     token into `CLAUDE_CODE_OAUTH_TOKEN`.
   - **API key:** set `ANTHROPIC_API_KEY`.
   - **Through the model gateway** (optional, [ADR-0036](docs/adr/0036-model-gateway.md)):
     agents get a capped virtual key per call instead of the credential. Set
     `COMPOSE_PROFILES=gateway`, `LITELLM_MASTER_KEY` and `MODEL_GATEWAY_DB_PASSWORD` in
     `.env`, and `model_gateway.provider: litellm` in the config.
2. To publish generated apps to GitHub, set `GITHUB_TOKEN`, `GIT_AUTHOR_NAME`
   and `GIT_AUTHOR_EMAIL`.
3. Set `FACTORY_MODE=live`, then `make start`. The first start creates the kind
   cluster inside the dind container, which takes about 2 minutes.
4. Create a product. The delivered app is served on `http://localhost:8081`
   (the second product on `:8082`, and so on, up to 20 apps on `:8100`).
   Archive products you no longer need to free their port.

See [docs/runbook.md](docs/runbook.md) for the first live run and troubleshooting.

### Other ways to install
- **Kubernetes practice-mode preview:** the Helm chart in `deploy/helm/agent-factory`, from the signed release images:
  [docs/install-helm.md](docs/install-helm.md).
- **Recovery:** the factory is a single instance; read [docs/upgrading.md](docs/upgrading.md) (backup, restore and
  rollback) before you rely on it.

## What's where

| Path | What it is |
|---|---|
| `.agent-factory/config.yaml` | Factory settings: models, blueprints, policies, budgets, gates, skill guidance. |
| `workflow-templates/` | **Workflow templates**: `workflow.yaml` (stations, routes), `agents/*.md` (one spec per agent), `docs/*.md` (reference docs). The org's workflows (`standard` by default) are seeded from one and then edited in the UI; see [docs/workflows.md](docs/workflows.md). |
| `engine/` | Python engine and API: state machine, stations, agent runner, guardrail hooks. |
| `web/` | TypeScript UI. `openapi.json` is the contract; `src/api/schema.d.ts` is generated from it. |
| `templates/` | Golden paths. `fastapi-service` is a FastAPI + Postgres app with a Helm chart. |
| `prompts/` | The shared station contract every agent receives. |
| `plugin/` | The factory's own skills. BuilderIO skills are imported on first start (pinned in `default_skills` in the config), and more can be imported in the UI; see [docs/skills.md](docs/skills.md). |
| `cluster/` | kind-in-dind config, bootstrap and container entrypoint. |
| `images/factory/` | Factory runtime image: engine plus docker CLI, kind, kubectl, helm, gh, uv. The vulnerability scanner runs as a container in dind. |
| `docs/` | Architecture, ADRs, scaling path, runbook. |

## Design docs

- [Architecture](docs/architecture.md)
- [ADRs](docs/adr/): the factory model, stack, isolation, reuse of Builder
  practices, model access, holdout verification
- [Scaling path](docs/scaling.md): seams already in the code, and what changes for team use
- [Best practices we measure against](docs/practices.md) and the [threat model](docs/security/threat-model.md)
- [Upgrading, backup and rollback](docs/upgrading.md)

## Development

```bash
make test        # engine tests: full workflow in dry-run, hooks, API (no model usage)
make lint
make openapi     # after changing engine models/actions: regenerate contract + UI types
cd web && npm run dev   # UI dev server on :5173, proxied to the engine on :8000
```

Credits: the Factory conventions and the default skills come from
[BuilderIO/skills](https://github.com/BuilderIO/skills) (MIT); they are imported
at a pinned commit (see `default_skills` in `.agent-factory/config.yaml`), not
copied into this repo. The shared-actions pattern comes from
[BuilderIO/agent-native](https://github.com/BuilderIO/agent-native).

## Contributing and security
Contributions are welcome under the Developer Certificate of Origin: see [CONTRIBUTING.md](CONTRIBUTING.md) and the
[code of conduct](CODE_OF_CONDUCT.md). Report vulnerabilities privately ([SECURITY.md](SECURITY.md)). What we ship
from others, with each licence: [THIRD_PARTY.md](THIRD_PARTY.md).

## Licence
Open core ([ADR-0051](docs/adr/0051-open-core-seam.md)): everything outside `licensed/` is **Apache-2.0**
([LICENSE](LICENSE)). `licensed/` (SSO, SIEM export, customer KMS signing, the compliance pack) is source-available
under the [Agent Software Factory Commercial Licence](licensed/LICENSE): free to read and try, a subscription for
production use. The default image (`core`) never contains it; `FACTORY_EDITION=enterprise` builds the edition that
does, and its features load only with a valid licence key.
