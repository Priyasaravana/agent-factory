# Runbook

## A new machine
```bash
git clone https://github.com/Priyasaravana/agent-factory && cd agent-factory
make doctor
```
`make doctor` lists what is installed, what is missing and the command that fixes each gap: Docker and compose, the
chip type (Intel/AMD and ARM both work), CPU, memory and disk, the tools, the ports, which model access is set (never
its value) and whether the download hosts answer. It changes nothing. `ARGS=--offline` skips the network part. On
Windows, run everything inside WSL 2 with Docker Desktop's WSL integration on.

| | Practice mode | Live run |
|---|---|---|
| CPUs and memory for Docker | 2 and 4 GB | 6 and 12 GB |
| Model credential | none | one, in `.env` (below) |

## First run (dry-run)
```bash
make start                   # checks, builds, starts, waits, prints the address and the first sign-in
```
Sign in as `admin`. Either set `FACTORY_ADMIN_PASSWORD` in `.env` before the
first start, or use the one-time password `make up` prints
(`docker compose exec auth cat /data/initial-admin-password`). You'll then be
asked to choose your own. Create a product and watch all 8 stations pass. The generated repo is real: see
`.factory-data/products/<slug>` (`git log`).

## A second factory
One factory is one folder: its data is in `.factory-data/`, and its containers, volumes and cluster carry its name. For
another one on the same machine, clone into a new folder and give it a name before the first start:
```bash
make instance NAME=af-test   # writes the name and free ports to .env, e.g. UI 9080, apps 9081-9100
make start
```
Without a name of its own it would take over the first factory's containers, so `make up` and `make start` refuse.
- The two share nothing but Docker's CPU, memory and disk.
- Use a private window (or another browser profile) for the second UI: both are `localhost`, and a browser keeps one
  sign-in per host, so signing in to one signs you out of the other. Their data is not affected.
- `make local-ingress` (ADR-0026) is for one factory per machine: its app addresses keep port 8180.
- Remove it with everything it holds: `docker compose -p af-test down -v`, then delete the folder.

## Model access, one key per factory
Practice mode needs none. For live mode set one in `.env`:

| In `.env` | Billed to | Use it for |
|---|---|---|
| `ANTHROPIC_API_KEY` | the key's Claude Console workspace | anything others use, and any test you want to cap or revoke by itself |
| `CLAUDE_CODE_OAUTH_TOKEN` | your own Claude subscription (`claude setup-token`) | your own use only |
| `CLAUDE_CODE_USE_BEDROCK=1` and AWS settings | your AWS account | Claude through Amazon Bedrock |

Give each factory its own API key, in its own Console workspace with a spend limit: you see its cost apart and can
revoke it without stopping another factory. With the model gateway (`COMPOSE_PROFILES=gateway`, ADR-0036) the key stays
in the gateway, and every agent call gets a virtual key of its own, capped and revoked when the call ends.

## First live run
1. Set the model credential in `.env` (above).
2. Optional: set `GITHUB_TOKEN` (fine-grained, with Administration +
   Contents read/write on your account) so delivered products are pushed as
   private repos.
3. Set `FACTORY_MODE=live`, then `make start`. A first start downloads the cluster's node image; `make logs`
   shows `[bootstrap] cluster ready`.
4. The header pills should show `live`, `model ready` and `github on`.
5. Create the product. A first iteration usually takes 20–60 minutes, depending
   on fix loops.

## Before more than one person uses an instance
Nothing detects that a factory is shared, so say so: set `factory.shared: true` in the config (ADR-0048). It
then starts live only with the model gateway in api_key mode (`model_gateway.provider: litellm`,
`credential: api_key`), so no agent sandbox holds anyone's own model credential: each agent call gets a
virtual key that is capped, short-lived and revoked when the call ends. After turning it on, run one change
and check in the gateway's own key list that no key of a finished call is still valid. Auth and roles for
shared instances (invitations, per-product access) are not built yet: see the roadmap.

## Operating
| Situation | What to do |
|---|---|
| Change **held** | Read the Evidence panel. Fix the cause (config/template/prompt), or just click Resume to grant a fresh budget. |
| **Needs your answers** | Answer in the change panel; the change continues. |
| **Paused (usage limit)** | Nothing. It resumes when the window resets, or you can click Resume. |
| **Interrupted** after a restart | Click Resume. The change continues in its own worktree. |
| App not reachable on :8081 | `docker compose exec -u factory factory kubectl get pods -A` |
| **Locked out** / forgot the admin password | `make reset-admin` prints a one-time password (must be changed at sign-in). |
| Add a person | Admin → Add user (member or admin) with a temporary password; they choose their own at first sign-in. |
| Script or CI access | Account → API tokens; send `Authorization: Bearer <token>` to `http://localhost:8080/api/...` |
| **Sandbox preparing / failed** (header pill) | First start builds the sandbox image inside dind (a few minutes); changes wait for it. If it failed, the pill's tooltip and `docker compose logs factory` say why. Then `make sandbox-check`. |
| An agent needs a site that is blocked | Add `host:443` to `sandbox.egress` in `.agent-factory/config.yaml` and restart the factory. Denied attempts: `docker compose exec dind docker logs factory-egress \| grep deny` |
| Change **failed at readiness** | The repo lost an agent-readiness Level 3 signal (see the scorecard event). The build agent gets the missing list and fixes it; a secret found by the scan must also be rotated. |
| **Product refused: "preflight failed"** | The message lists the failing checks. Integrations shows every check with its reasons. Fix the cause, then **Check now**. Nothing was started and no model usage was spent. |
| **No free app port** | Open a product you no longer need → **Archive**. The app is removed from the cluster and its port freed; its repo and history are kept. |
| Want all 20 app ports (installs from before ADR-0015) | `make reset-cluster`, then re-deliver apps you still need (new product or feedback). Until then the readiness page shows how many ports the cluster maps. |
| **Upgrade the factory** | `make upgrade` (backup → pull → rebuild → check). Details and rollback: [upgrading.md](upgrading.md). |
| **Is the factory delivering? Who is it waiting on?** | **Outcomes** page (or `GET /api/outcomes?days=30`). Definitions: [outcomes.md](outcomes.md). The "Waiting on a person now" board lists every change that needs someone, and who. |
| **What did an agent actually do?** | Open the change → **Agent calls**: every call with model, turns, time, cost and tools, plus a transcript for the product's creator or an admin (what it said, each tool call and what came back; secrets redacted). Refused actions are listed at the top. |
| **Who may do what?** | Any signed-in member can create products and see everything. Only the product's creator or an admin can steer it: change requests (feature, bug fix, upkeep), answers, resume, cancel, spec decisions, archive, transcripts. Workflows and skills are changed by admins only. Everyone else gets 403. |
| **Hand over a change's evidence** | Open the change → **Evidence** → **Download bundle**: events, spec, review, traceability, SBOM, provenance and transcripts in one zip. Check it with `unzip` then `sha256sum -c SHA256SUMS`. The panel says **intact** while every file still matches its seal. |
| **Did a workflow change make things worse?** | Workflow page → **Evaluation**: the new version against the active one on the fixed suite, with the reasons for any regression. A blocked candidate activates by itself once it passes; **Activate anyway** needs a recorded reason. Rollback (activating an older version) is never gated. |
| **A change took far longer than its agents worked** | The machine probably slept. Look for "factory host was asleep" in the change's events, and **Host asleep** under Outcomes → Where the time goes. On a Mac, keep it awake while changes are active: `caffeinate -i` in a terminal, or Energy settings. |
| **A version says "candidate: not evaluated" or "evaluation not started"** | The evaluation couldn't start; the version list and the Evaluation card say why. Most often: not enough app ports (each case needs one; 6 for a first gated publish). Archive products you no longer need, or `make reset-cluster` if the cluster maps only a few ports (then re-deliver apps you still need). Then click **Run evaluation**. |
| **Try the cluster target locally** | `make reset-cluster` once (new kind settings; removes running apps), then `make local-ingress` (a registry next to kind and ingress-nginx). Set the blueprint's `environment: local-ingress` in `.agent-factory/config.yaml` and `make up`. Apps are then at `http://<app>.localtest.me:8180`. Readiness shows the registry and cluster checks ([ADR-0026](adr/0026-cluster-target.md)). |
| **Assess an existing repo** | Products → **Existing repo**: paste `https://github.com/<owner>/<repo>` (public for now). The factory clones it read-only and reports stack, readiness signals, findings, risks, test gaps, next changes and a proposed AGENTS.md (ADR-0031). Nothing is pushed. **Assess again** fetches the latest commit. |
| **Change an existing repo** | After its first assessment: on the product, ask for a feature, bug fix or upkeep, or press **Make this change** on a recommended change. The factory changes a branch, runs the repo's own tests, reviews it, checks change risk and opens a **pull request**; you merge (ADR-0033). Needs `REPO_GITHUB_TOKEN` in `.env`: a fine-grained token for those repos with Contents + Pull requests read/write. Without it the change waits before pushing. |
| **See what the scanners found** | Open the change → **Security checks**: one report per scan station (Secret, Code, Dependency, Config scan) saying who answered (*via Semgrep*, *via Snyk Code*, *via factory agent*) and its policy. To make a check stricter or quieter, edit the workflow and change the station's *fails on*; to pin an image, set `tools: {semgrep: {image: …@sha256:…}}` in the config (ADR-0034). If the provider couldn't answer, the report says why and that the factory agent answered instead (lower confidence). |
| **Route agents through the model gateway** | In `.env`: `COMPOSE_PROFILES=gateway`, `LITELLM_MASTER_KEY=sk-<random>`, `MODEL_GATEWAY_DB_PASSWORD=<random>` and, for `credential: api_key`, `ANTHROPIC_API_KEY`. In `.agent-factory/config.yaml`: `model_gateway.provider: litellm` (and `credential: subscription` to keep using your Claude login). `make up`, then check *Model access* in readiness and run `make sandbox-check` (the gateway allowed, direct model access denied). Each agent call's record shows its key alias, gateway spend and whether the key was revoked (ADR-0036). |
| **Use Snyk or GitHub for a check** | In `.agent-factory/config.yaml` set `checks.providers`, e.g. `{code: snyk, dependencies: github}`, then restart. Snyk: put `SNYK_TOKEN` in `.env`. GitHub (repos only): give `REPO_GITHUB_TOKEN` read access to Code scanning, Dependabot and Secret scanning alerts. A single workflow station can override this in the editor (*answered by*). `checks.fallback: none` holds the change instead of asking the agent (ADR-0035). |
| **Deploy to a real cluster** | Copy the `kind-registry` / `kind-ingress` integrations: e.g. `repository: ghcr.io/<owner>/factory` + `username` + `secret_ref`; `ingress_domain: apps.example.com`, `public_scheme: https`, `cluster_issuer`, kubeconfig as `secret_ref`, `pull_secret_ref` for a private registry. Add `*.apps.example.com:443` to `sandbox.egress`. Readiness tells you what's missing. |
| Check least privilege | `make privilege-check`: factory, auth and web are non-root with no capabilities; only dind is privileged (ADR-0018). |
| Back up / restore | `make backup` (safe while running) · `make restore BACKUP=backups/agent-factory-<ts>` |
| **A live product is down** (incident) | The factory restores service first, with no change (ADR-0049 §4): it snapshots the pods, then re-applies the recorded release if the live state drifted, or restarts the app once. Product → **Running it** shows the incident's state, what was tried and the timings. Until a factory restore drill is recorded it **proposes** the step: press the button. Held for you means re-apply and restart didn't restore it, or the live release is newer than the factory's record (it never undoes one): roll back or start a fix from **Next iteration**. Snapshots: `.factory-data/incidents/<product>/`. `operate.respond: ask` or `off` in the config changes this. |
| **Let incident response act on its own** | Run a factory restore drill: `make restore` of a recent backup into a separate checkout or host, check the evidence panels say **intact** and the products match their live releases, then `docker compose exec -u factory factory agent-factory factory-drill passed --by <you> --note "<where it was restored and what you checked>"`. Re-run it after an upgrade that changes the data format. `factory-drill show` prints the record. |
| Start over completely | `docker compose down -v && rm -rf .factory-data` |

## Troubleshooting
- **kind fails to create inside dind.** Give Docker Desktop at least 6 CPUs and
  12 GB of memory. On Rancher Desktop, use the dockerd (moby) engine.
  `make reset-cluster` recreates the cluster.
- **`docker info` fails in the factory container.** The factory reads dind's
  client certs from the `factory-certs` volume, which factory-init fills. Run
  `docker compose up -d`: it reruns factory-init and then the factory.
  `docker compose logs factory-init` shows what it copied.
- **"refusing to run as root".** The factory image runs as uid 10001 (ADR-0018).
  Start it with `docker compose up`, not `docker run --user root`.
- **Permission denied under `/data`.** Something wrote files as another user.
  `docker compose up -d` reruns factory-init, which hands `/data` back to uid
  10001. `make privilege-check` shows each container's user and capabilities.
- **The scan step is slow the first time.** The Build station runs the scanner
  (`scan_command` in `config.yaml`) as a container inside dind. The first run
  pulls the image and downloads its vulnerability DB into the `trivy-cache`
  volume. Pin the image to a digest you have verified.
- **A change is held at build with "base image" or "no fix released".** The image
  scan found a critical CVE the developer can't bump (ADR-0042). The hold names
  the package and the base image. Accept the risk with an expiry on the product's
  work ledger, then resume: until you do, Resume is refused with the same
  instruction (ADR-0043 §4). To move to a patched base image instead, cancel the
  change and start an upkeep change once the pack or Dockerfile is updated.
- **A change is held with "infrastructure: …".** The factory failed, not the
  product (ADR-0043): an expired or refused model key, the model API or gateway
  down, Docker or the cluster unreachable, an image pull. The engine already
  retried it (`infra_retries`, see the change's "retrying …" events) and sent
  nothing to the developer. Fix what the hold names (`make status`, the readiness
  pills, `docker compose logs`), then resume: the step runs again with a fresh
  attempt budget. "not set up" holds (gateway admin key, sandbox) are never
  retried: fix the setup first.
- **A change is held with "ran past its … limit" or "time budget".** One agent
  call ran longer than `agent_call_minutes`, or the run used
  `change_wall_clock_minutes` (both in agent time: host sleep doesn't count).
  Read the call's transcript (Agent calls) for a loop, then resume.
- **A scan says "scan scope: the whole worktree".** The committed-files copy
  couldn't be listed (the event gives git's error), so the scanner read the
  worktree, dependencies and build output included: expect extra findings.
  If the scan says "image findings not read", `scan_command` lacks `--format json`.
- **Image build fails downloading a tool.** Each tool has its own `RUN` line in
  `images/factory/Dockerfile`, so the failing layer names the tool. Bump that
  tool's `ARG` version.
- **Agent sessions fail immediately.** Check the auth and sandbox pills. Look in
  `docker compose logs factory` for the CLI's error.
- **Upgrading from before the sandbox.** `make up` recreates dind with the
  `.factory-data` mount it now needs. Existing workflows keep their stations:
  add the Readiness check in Workflows → Edit (drag it after verify), or reset
  the lane from the `default` template, and publish.
