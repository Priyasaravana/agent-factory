# Threat model: agents in the factory

Status: living document · last reviewed 2026-11-16 (see [assessment-2026-11-15.md](assessment-2026-11-15.md):
its open findings are marked S-nn below).
It is structured on the [OWASP Top 10 for Agentic Applications (2026)](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/).

## Assets and trust boundaries
- **Credentials:**
  - the model token (sandbox + engine);
  - `GITHUB_TOKEN` and other secret references (engine only, resolved just in time);
  - the dind TLS keys and kubeconfig (engine only).
  - on a cluster target (ADR-0026): the registry password, a remote kubeconfig and an
    image pull secret, as secret references resolved per step and passed through the
    environment or stdin, never a command line or a lasting file (engine only).
- **Integrity of delivered software:**
  - the product repos;
  - the images;
  - the evidence records (events, readiness scorecards, SBOM, provenance), sealed
    per change with SHA-256 hashes (ADR-0023).
- **Independence of verification:** the holdout scenarios, which the builder
  must never see.
- **Boundaries:**
  - browser → gateway (auth) → engine;
  - factory audit record → external SIEM collector (ADR-0053). Audit records are confidential because they
    include account identifiers and product activity. The operator approves collector destinations, residency
    and retention. Disclosed credentials or misdirected records have high impact. Transport controls include
    verified TLS, redirect refusal and mounted credentials. A missing audit batch also has high impact.
    HTTPS advances after acceptance, syslog status reports best-effort sends, and operators can reconcile
    an export using a trusted record or checkpoint and an explicit sequence range.
  - engine → sandbox (untrusted);
  - sandbox → egress allowlist → internet;
  - engine → dind (privileged);
  - **agent-written code outside the sandbox (S-02, partly closed 2026-11-16, ADR-0048):** a Dockerfile's
    `RUN` steps at Build, the image start check and the deployed app pods are not on the sandbox network.
    Closed: none of them can open a connection to the compose network (dind's two firewall rules, the
    first in place before dockerd starts); the start check runs boxed in; app pods have default-deny
    egress that their own chart can't widen (where the cluster enforces NetworkPolicy).
    **Still open (ADR-0048, "Residual risks", none accepted):** a `RUN` step and the scanner containers
    have the open internet; DNS from app pods can carry data out; a cluster-side ceiling is missing;
  - **anything on the compose network → engine (S-01, closed 2026-11-16):** the engine takes
    `X-Auth-User` / `X-Auth-Role` only from a request carrying the gateway's proof, a secret only nginx
    and the engine hold (ADR-0012); every other caller gets 401, the webhook included. Containers inside
    dind can no longer reach the engine's port at all (ADR-0048);
  - **browser: factory UI ↔ generated apps (S-04, closed 2026-11-16, ADR-0048):** the UI is on `localhost`,
    apps on `127.0.0.1`: different hosts and different sites, so no cookie is shared; the gateway refuses
    writes whose `Origin` is another site. Open only if someone publishes the UI on the apps' host.

Untrusted inputs: requirements and feedback text, imported skills and templates,
package registries, and anything an agent writes (code, tests, charts).

## Privileges of the factory's own containers (ADR-0018)

| Container | Runs as | Capabilities | Notes |
|---|---|---|---|
| factory (API + engine) | uid 10001 | none (`cap_drop: ALL`, `no-new-privileges`) | Refuses to start as root. `docker compose exec` opens a non-root shell. |
| factory-init | root, once per `up` | CHOWN, FOWNER, DAC_OVERRIDE only; no network | Hands dind's client certs and `/data` to uid 10001, then exits. |
| auth | uid 10002 | none | Own database; never sees the factory's `.env`. |
| web (gateway) | uid 101 (unprivileged nginx) | none | The only published UI port, bound to 127.0.0.1. |
| agent sandboxes | uid 10001 | none; read-only image | ADR-0014. |
| **dind** | **root, privileged** | all | **Accepted risk**, see below. |

**Accepted risk: privileged dind.** Running a kind cluster inside Docker needs a
privileged container. A container escape from dind would reach the Docker
Desktop VM (or the Linux host).
- **Mitigations:**
  - dind publishes only the app ports, and only on 127.0.0.1;
  - its API needs mutual TLS, and only the factory holds the client key;
  - agents never reach it: sandboxes are on an internal network with no route to `docker:2376`, which `make sandbox-check` proves (builds and app pods are not on that network: S-02);
  - nothing untrusted runs in dind with privileges: sandboxes run as non-root, and app pods are held by the cluster's Pod Security admission: `restricted` for the pack charts, at least `baseline` (no privileged pods, host namespaces, host paths or added capabilities) for every app (S-05).
- **Removal path:**
  - phase 5 delivers to a real cluster (`deploy/helm`), so dind is needed only for local development;
  - rootless dind or Sysbox is an option for teams that need the local cluster on shared hosts.

## Risks and controls

| # | Risk | How it applies here | Controls | Open |
|---|---|---|---|---|
| 1 | Goal hijack / prompt injection | Requirements, feedback, skill text or a package README tell an agent to exfiltrate or skip checks | Sandbox has nothing to exfiltrate but the model token and the worktree, and egress is allowlisted. Deterministic stations re-check everything (verify, readiness, scan, acceptance); an agent's claim is never evidence | Mark requirements/feedback as untrusted in prompts, and team repo contents, PR comments and CI logs with them (S-11); model token behind an auth proxy (S-03) |
| 2 | Tool misuse | Bash used to delete, push, or reach the cluster | Sandbox: read-only image, worktree-only writes, no Docker/cluster. Hooks deny `git push`, destructive commands and credential reads. Observe-only roles limited to read commands | — |
| 3 | Identity & privilege abuse | Agent acts as a factory user or admin; a compromised service escalates to root | Agents cannot reach the engine or gateway (internal network). Identity only via the auth gateway (ADR-0012). Changing workflows, skills and repository sources is admin-only; team repos are reached with one least-privilege token per org (repository sources, ADR-0047: the recorded source is re-checked at every use and never swapped, admin-made sources may only name references the config allows); steering a product (feedback, answers, resume, cancel, spec decisions, archive, transcripts) is for its creator or an admin, pinned per action by `test_access.py`. No factory service runs as root or holds capabilities (ADR-0018) | Privileged dind (accepted, see above); the gateway's proof is one shared secret, as strong as the two volumes that hold it (rotation is by hand, ADR-0012); a single-user instance still has the engine's model credential in its sandboxes (S-03: refused only when `factory.shared` is set) |
| 4 | Supply chain | Malicious skill, template or package | Skills and templates pinned to commits and reviewed before install (scripts need consent). Lockfiles; Trivy scan; SBOM + provenance per image; Dependabot in generated repos | Image signing (with the registry provider); digest-pinned scanner images |
| 5 | Unexpected code execution | Agent-written tests or build scripts run with engine privileges | `make verify` runs in a sandbox (ADR-0014). Docker builds run in dind with no secrets | Builds, the image start check and app pods are not on the sandbox network: the route to the factory is closed (ADR-0048), but a `RUN` step and the scanners still have the open internet (S-02, open part); pod privileges are refused by the cluster (Pod Security, S-05); products delivered before it run at `baseline` until an upkeep change adopts the template's settings |
| 6 | Memory & context poisoning | Earlier iterations, learnings or docs steer later changes | Learnings are human-approved; context docs are versioned with the workflow; iteration history is summarised from engine records. Suggested learnings (ADR-0021) come from an observe-only retro, are vetted (no check-weakening lessons, evidence required), and reach agents only after an admin accepts them into a draft that is then published as a new version | Review learnings in the UI before publishing (workflow changes are admin-only: ADR-0012 middleware, pinned per action by `test_access.py`) |
| 7 | Insecure inter-agent communication | One agent's output misleads another | Agents never talk directly: the engine passes evidence only. The builder gets observed behaviour, never holdout text | — |
| 8 | Cascading failures | Fix loops burn budget or corrupt the repo; a change starts against a broken dependency | Attempt and loop budgets, wall-clock limit, usage-limit pause, HOLD on missing evidence, fresh worktree per change. Preflight refuses new products and changes while a guarding check fails (ADR-0015) | — |
| 9 | Human-agent trust exploitation | A plausible summary hides a failure | Every decision carries evidence (commands, outputs, scorecards). Each stopped change's evidence is sealed with SHA-256 hashes and re-verified on every view; changed, missing or added files are shown (ADR-0023). Publishing and merging follow policy; the feedback gate needs a person | Approval gate before shared-environment deploys (remote providers); signed manifests (someone with write access to both the data folder and the database could re-seal) |
| 10 | Rogue agents | An agent keeps working outside its task, or keeps trying forbidden actions | Sandboxes are per session and removed afterwards; changes cancel their containers; archiving removes the app and any leftover sandboxes, with an audit event; `max_turns` per spec. Every guardrail denial is a recorded decision, every agent call has a record and a redacted transcript, and Outcomes counts denials (ADR-0022) | Per-change egress log in the change view; OpenTelemetry export |

## How to verify
- `make sandbox-check` runs the isolation probe inside a real sandbox.
- A change's **Agent calls** panel lists every agent call and every guardrail
  denial, with a redacted transcript per call (ADR-0022).
- A change's **Evidence** panel says whether its sealed evidence is intact; a
  downloaded bundle checks with `sha256sum -c SHA256SUMS` (ADR-0023).
- `make privilege-check` proves that factory, auth and web run as non-root with
  no capabilities and `no-new-privileges`, that factory-init succeeded, and that
  only dind is privileged. CI e2e runs it on every change.
- `make test` covers:
  - hooks (`test_hooks.py`);
  - secret redaction (`test_secret_refs.py`);
  - the sandbox spec and egress proxy (`test_sandbox.py`);
  - readiness and SBOM (`test_readiness.py`);
  - preflight, archive and ports (`test_preflight.py`);
  - least privilege of the shipped compose file and images (`test_least_privilege.py`, `test_runtime_user.py`).
- CI runs OpenSSF Scorecard on the repo weekly (`.github/workflows/scorecard.yml`).
- `docker compose exec dind docker logs factory-egress` shows every allowed and
  denied connection.
