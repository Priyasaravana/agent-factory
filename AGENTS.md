# Working on the agent-factory repo (for coding agents and humans)

- **Start with the plan: [docs/planning/README.md](docs/planning/README.md)**, then its `roadmap.md`
  (what's next) and `handoff.md` (current state, how we work). The plan lives only there: never keep
  a copy elsewhere (a chat project, a wiki), and update `roadmap.md` / `handoff.md` in the same branch
  as the work they describe. `tests/test_planning_docs.py` checks links, ADR numbers and copies.
- Engine: `engine/` (Python 3.12, uv). Tests are the contract: `make test`.
  Never call real models in tests; use `FakeAgentRunner` / `FakeExecutor`.
  `tests/test_journey.py` is the golden journey scripted over the HTTP API (roadmap): a change that
  breaks it broke a journey step; a milestone that lands adds its steps there, each assertion naming
  its step (J1.0, J1.1, ...).
- Run checks quietly (`scripts/check`, see its header): output goes to `.cache/check/<step>.log`
  and you get one line per step plus only the failures. While developing, run
  `scripts/check changed` (tests touched by the branch) or `scripts/check test <files> -k <name>`;
  before a commit or PR, `scripts/check all` (= `make verify`, the same checks as CI). Read a
  log only when a step fails, and rerun a single failing test with `--tb=long` rather than
  reading the whole log. mypy is judged against `engine/.mypy-baseline.txt`: never add to it to
  hide a new error; re-record it only after fixing known ones.
- If you change `models.py` or `actions.py`, run `make openapi` and commit
  `web/openapi.json` and `web/src/api/schema.d.ts` together (CI checks drift).
- Workflows (stations + agent specs + reference docs) are data and belong to the org, not a
  blueprint (ADR-0039): a workflow is a **lane** for one kind of work (`works_on`: factory |
  repo, `kinds`). The factory default lanes are listed under `workflows:` in the config and seeded
  from `workflow-templates/standard/lanes/`; org workflows are copies, found in the DB and
  assigned to products per kind (`Product.workflows`). A change runs its product's assignment,
  else the factory default lane (`ChangeManager.lane_for`); requesters never choose. Versions are
  immutable; "back to factory default" re-imports the shipped lane as a new version. Prefer
  template, spec and skill changes over engine changes (see docs/workflows.md). Data from before
  the lanes is not migrated: `agent-factory reset --confirm` (`reset.py`).
- `plugin/skills/` holds only our own skills. Upstream skills (BuilderIO) are
  imported at a pinned commit via `default_skills` in the config; never copy
  them into the repo. Layer guidance through `skill_prompts` instead of editing them.
- The engineering standards skills (ADR-0032: Well-Architected pillars, DevSecOps,
  ISO 12207) are in `plugin/skills/` and mirrored in `.claude/skills/` for Claude Code:
  use them when you design, build or review here too. Edit the `plugin/skills` copy and
  run `make skills-sync` (`tests/test_engineering_skills.py` checks they match).
- Stations must never report success without evidence. Missing evidence means
  FAILED or HELD.
- Guardrails live in `engine/src/agent_factory/agents/hooks.py`. Add a test in
  `tests/test_hooks.py` for every rule.
- `auth/` is a separate service (own package, container and database). It must not
  import the engine, and the engine must not import it: they meet only at the
  gateway headers `X-Auth-User` / `X-Auth-Role` (see ADR-0012). The headers count only with the
  gateway's proof (`X-Gateway-Proof`, `identity.read_proof` / `proved`): a new nginx location that
  passes to the engine sets it (`tests/test_least_privilege.py`), a new path the engine answers
  without it goes in `identity.UNPROVED_PATHS` deliberately, and nothing else ever holds or logs it.
- Agents and agent-written code (tests, Makefiles) run only in sandboxes
  (`engine/src/agent_factory/sandbox/`, ADR-0014): use `ctx.agent(...)` and
  `ctx.cmd(..., untrusted=True)`. Privileged steps (docker build, kubectl, helm,
  git publish) stay in the engine. New egress goes through `sandbox.egress`.
  Agent-written code also runs outside the sandbox, in dind (ADR-0048): a Dockerfile's `RUN` steps, the
  image start check (`base_images.start_check`: no capabilities, bounded, no way out when there is a
  probe image) and app pods (`providers/app_network.py`: the engine applies a default-deny egress policy
  to the namespace before every release; a new deploy path calls `egress_steps`, refuses a rendered chart
  that goes beyond ordinary app objects in its own namespace (`widening`: an allowlist, `APP_KINDS`; no RBAC,
  bindings, webhooks or cluster-wide objects, no egress rules) and reads the namespace's policies and bindings
  back after the release (`after_release`); a new way to widen egress gets a case in `tests/test_app_network.py`). Every deploy also labels the namespace for Pod Security admission (`providers/pod_security.py`, S-05): `restricted` when every rendered pod meets it, `baseline` for older charts, refused below; never lowered from `restricted` by a chart. A new deploy path calls `pod_security.prepare` before the release, and a pack chart keeps meeting `restricted` (`scripts/check-charts.py`). Nothing inside dind
  reaches the compose network (`cluster/dind-firewall.sh`: two rules, the first before dockerd starts; its
  `check` reads the real rules, never a marker); a new compose service that containers in
  dind must reach is a port in `DIND_COMPOSE_ALLOW_PORTS`, decided deliberately. Apps are never served
  on the UI's host (`local.off_the_factory_site`). `scripts/sandbox-paths-probe.sh` proves it on the
  running stack; a path it lists as KNOWN is open on purpose, for now.
- Generated repos must stay at agent-readiness Level 3 (`readiness.py`). A new
  golden path ships the same signals in its template.
- Stack packs (ADR-0041): what the factory builds comes from a **stack pack**, an ADR-0039 pack
  (`packs/<id>/pack.yaml`, listed under `packs:` in the config) with a `stack:` section: template,
  golden-path skill, verify command, technologies, port, chart and `readiness.yaml`. A blueprint
  names its pack (`pack:`) and keeps the install's own settings; a pack field the config sets anyway
  is an override, recorded in evidence. Signal ids, levels, points and pillars stay in
  `readiness.py`; the stack-specific signals (`STACK_SIGNALS`) are proved by the pack's declarative
  rules (`file`, `glob`, `contains`, `matches`, `all`, `any`: pure, nothing executed), and a pack
  that leaves one unproved is refused at load. Lanes stay stack-neutral: the product's pack skill is
  preloaded for the design, implement and deploy-repair agents (`STACK_SKILL_HANDLERS`), never listed
  in a lane. Each change records the pack's id, version and folder SHA-256 (`stack_pack` event,
  provenance, sealed manifest). Pack code is in `packs.py`; tests in `tests/test_packs.py`.
  Requesters pick the stack on the create form (`ConfigView.stacks`: one card per blueprint that builds
  new products; the product records `pack`). A stack conflict offers `Change.switch_to`
  (`stack.switch_options`, pure) only before the first build: the first change, with the product repo
  still only its template (`ChangeManager.switch_stack`, tests in `tests/test_stack_switch.py`).
  The engine also reads from the pack: the liveness path the deploy smoke check calls
  (`Blueprint.health_path`), the e2e command the acceptance station runs against the live app before
  the verifier (`_run_e2e`), how tests tag requirement ids (`requirement_tags` in `readiness.yaml`, read
  by `traceability.TagRule`; required), `egress` (a proxy per egress set, used only by that pack's
  products: `SandboxManager.proxy_name`) and `toolchain` (`sandbox/toolchain.py`: optional image layers
  such as `chromium` are built only when an installed pack asks; preflight refuses a pack whose
  toolchain the image lacks). Packs: `fastapi-service`, `nextjs-web` (tests in
  `tests/test_nextjs_pack.py`). A web pack's template pins `@playwright/test` to the sandbox's
  `PLAYWRIGHT_VERSION`.
  Adding a stack is adding a folder: change the engine only for a new rule kind or toolchain.
  Team repos (§5): the onboard station detects packs by their `detect` rules at the root and one
  folder down (`packs.detect`, pure; every match kept per folder on `Product.stack_matches`,
  re-detected at every assessment). A match is guidance only: matched skills are preloaded for
  `STACK_SKILL_HANDLERS` with their folder and "the repo's conventions win"
  (`StationContext.guidance_scope`), their signals are advisory per folder (`packs.advisory`, never in
  the Level), and their egress reaches only that product's sandboxes (`StationContext.pack_egress`).
  Tests in `tests/test_team_repo_packs.py`.
- Every delivery provider implements `check()` (fast, read-only readiness) and
  `undeploy()` (archive) besides its capability methods. A deploy provider acts on `ctx.release_name`
  (the change's temporary release when `ctx.slot` is set, else the product's), never on the slug
  directly, and says whether it can give a change its own address (`validates_separately`, ADR-0046:
  `helm` yes, `local` no, so it validates in place). Production is changed only by `promote` (or an
  in-place deploy); rules in `validation.py` and `rollback.py`, tests in `tests/test_validation_env.py`
  and `tests/test_rollback.py`. A provider that can run blue/green has `deploy_colors`, `layout`,
  `renders_colors` and `preview_url` (`helm`); the rules are in `blue_green.py`, tests in
  `tests/test_blue_green.py`; blue/green holds unless the schema change is additive (`schema_compat.py`,
  which parses; a form it can't read must make the verdict `unsure`, never additive).
  Production only ever gets read-only checks (`_read_only_checks`): never run e2e, sign in or write there.
  A pack chart keeps blue the Deployment the app always had (name and selector unchanged), so a product
  can move to blue/green without replacing its pods; `scripts/check-charts.py` (CI job `charts`) checks it. New change-starting actions
  go through the preflight gate (`manager.preflight.gate`, ADR-0015).
- Changes to `images/`, Dockerfiles, `docker-compose.yml` or the golden path must
  keep CI `images` and `e2e` green (they test what ships, ADR-0016). Images are built from locked, verified
  inputs (S-07): Python from `uv export --frozen` with `--require-hashes`, every `FROM`, `COPY --from` and compose
  image as `tag@sha256:…`, every download against a checksum pinned in the Dockerfile. A new image or tool version:
  change the tag or version, then `scripts/pin-images.py --resolve --write` (CI's `images` job prints the values
  when this session can't reach the registries); `--check` gates it (`tests/test_locked_images.py`). The factory's
  Python (factory/auth images, CI) is one version; apps pick theirs from the
  sandbox's `APP_PYTHONS` (`tests/test_python_versions.py`).
- Generated apps are spec-driven (ADR-0017): every requirement in
  `docs/requirements.yaml` is covered by a scenario (`covers`) and a test tagged the
  stack's way (`@pytest.mark.req("R1")` in FastAPI, `@R1` in a test title in Next.js).
  Coverage checks live in `traceability.py`; keep them pure functions of the repo's files.
- No root in the factory's containers (ADR-0018). The factory image runs as uid
  10001 with no capabilities; the only root step is `cluster/init.sh` in the
  one-shot `factory-init` service. Dockerfile build steps that run the CLI set
  `AGENT_FACTORY_ALLOW_ROOT=1`. A new service gets `cap_drop: [ALL]` and
  `no-new-privileges`, and is added to `tests/test_least_privilege.py` and
  `scripts/privilege-check.sh`. Directories the engine creates for a sandbox go
  through `hand_to_sandbox`.
- Change status transitions are recorded by the state store itself (`change_transitions`,
  ADR-0019): always save changes through `store.save_change`. Outcome metrics are pure
  functions in `outcomes.py`; a new metric gets a definition in
  `docs/outcomes.md` and an exact-value test in `tests/test_outcomes.py`.
- The `code-review` station (ADR-0020) is judged by the engine (`review.judge`), not by
  the agent's own verdict. Keep that rule for any new judging station: the agent
  reports evidence, deterministic code decides.
- Nothing an agent suggests changes another agent's prompt without a person
  (ADR-0021): suggested learnings are vetted by `retro.vet`, accepted by an admin
  into the workflow draft, and apply only once published.
- Every agent call goes through `observe.AgentCall` (ADR-0022): station agents via
  `ctx.agent(...)`, engine-owned agents (like the retro) explicitly. Guardrails
  report denials through `on_deny`; never drop them.
- Every mutating action is classified in `tests/test_access.py`: admin-only (under
  `/api/workflows` or `/api/skills`, enforced by the identity middleware) or in
  `MEMBER_ACTIONS`. A new action must be added deliberately to one of the two.
  An action on an existing product or change also goes in `STEERING` and calls
  `_may_steer` (the product's creator or an admin).
- Change evidence is sealed by the engine when a change stops (ADR-0023). New evidence
  goes under `artifacts/<change>/` before the seal, so the manifest covers it; never
  write there after a change has stopped, and never put holdout text or secret
  values there.
- Every readiness signal has exactly one primary quality pillar (ADR-0024,
  `pillars.py`); a new signal also updates the mapping pinned in
  `tests/test_pillars.py` and practices §7. Pillars never change the Level gate.
- Workflow changes are measured by the evaluation harness (ADR-0025, `evals.py`):
  the verdict is the pure `evals.judge`; evaluation products carry `eval_run_id`
  and stay out of the products list and Outcomes. A new change-stopping path must
  still reach `ChangeManager._after_stop`.
- A blueprint declares its `stack`; intake reports what a request requires and
  `stack.conflicts` (pure) decides. A new blueprint declares its stack, and
  every requirement keeps a hidden scenario or a `no_live_check` reason
  (`_validate_spec`).
- Credentials a provider needs reach commands through the environment or stdin,
  never the command line, and temp files are removed in the same step
  (`providers/oci.py`, `providers/helm.py`, ADR-0026). `test_cluster_target.py`
  greps commands and events for leaked values.
- Station handlers are named after the DevOps phase they serve (ADR-0028,
  `workflow.HANDLER_INFO`: label, phase, hint). A new built-in handler gets an
  entry there. Names from before ADR-0028 are no longer read (ADR-0037 fresh start).
  Never rename event data keys (`readiness`, `review`) or evidence files to match.
- Change risk (ADR-0027): new products and feedback go through `ChangeManager.screen`
  (acceptable-use rules, refusals audited, never stored as products); diffs through
  the pure `risk.check_diff`. A new rule gets a test in `tests/test_change_risk.py`
  that also shows an ordinary change doesn't trip it. Approving a risky change is
  admin work and never by the requester except break-glass; nothing approves
  automatically (evaluations included). Test fixtures for refusals use operator
  rules with neutral wording, never real harmful requests.
- Vocabulary (ADR-0029): a **product** is one app, a **change** is one iteration of it,
  a **blueprint** is how a kind of app is built and run. Use these words in code,
  API, UI and docs. Stored names that must stay (`runs/` and `artifacts/` folders,
  `run/<id>` branches, the evidence manifest's `run`/`order` keys, `EvalRun`) are
  listed in the ADR. A renamed persisted field keeps its old name as a read alias.
- Work items (ADR-0030): every change has a `kind`, a `source` and `requested_by`; every
  product a `target`. Start changes through `ChangeManager.start_change` / `feedback`,
  which refuse kinds and targets that are not available yet (`AVAILABLE_KINDS`,
  `AVAILABLE_TARGETS`). Kind-specific agent instructions live in
  `stations.KIND_GUIDANCE`; keep `new` and `feature` prompts unchanged unless an
  evaluation measures the change.
- Existing repos (ADR-0031): onboarded by URL (`assess.parse_repo_url`, https on allowed
  hosts) and cloned read-only by `Workspace.sync_repo` (no hooks, submodules or push).
  Assessment stations never change the repository; the assessor is observe-only and
  judged by the pure `assess.judge`. Changes (ADR-0033) run the `repo-change` lane, are
  made on a branch of the clone and leave only as a pull request (`pull-request` station,
  token through the environment); the factory never merges.
  Repository sources (ADR-0047) say which credentials reach which repos: rules are pure in
  `repo_sources.py` (`choose`, `still_covers`, `check_floor`), kept by `engine/sources.py`
  (`ChangeManager.sources`; config sources plus admin-made ones in the DB). Every use of a team
  repo (clone, push, PR, reading the PR, webhook) goes through `sources.for_product`, which
  re-checks the product's recorded source and never swaps tokens. A private clone's token goes
  only through `workspace.token_env` (git config in the environment). Authenticated PR reads
  never follow redirects (`pr_watch._NoRedirect`). Change events are member-visible: name a
  source, never its token reference (`ctx.secret(..., shown=...)`). Source edits go to the
  append-only `repo_source_audit` log. Tests in `tests/test_repo_sources.py`. Pure helpers live in `repo_change.py`. New signals and rules go in
  `assess.py` with a test in `tests/test_existing_repos.py` that also shows a well-kept
  repo doesn't trip them. The report station folds every station's output (`rollup.py`, pure): issues
  deduplicated across the rules and the scans with every source kept, recommendations ranked
  by severity then impact (assessor's plus one per scan check it didn't ask for), and scan
  coverage stated: a scan that didn't run, was simulated or was answered by the agent is a
  gap, never a clean result. Tests in `tests/test_rollup.py`.
- PR loop (J3, `docs/planning/plans/pr-loop.md`): the factory follows a repo change's PR (`pr_loop.py`, pure;
  `engine/pr_watch.py`). Red CI offers a fix that **continues** the PR (`Change.continues`,
  `ChangeManager.fix_ci`, decided by the pure `pr_loop.ci_fix`): it starts at the failing commit on the PR's
  branch, is gated on its own diff (`base_ref`), and pushes fast-forward only: never `--force`, never a second
  `gh pr create`. The team's feedback (reviews, inline and conversation comments from authors with write access;
  `pr_loop.feedback_of`, `pr_loop.feedback_fix`) offers a change that continues the PR the same way
  (`ChangeManager.address_feedback`, `continues.reason` feedback): the engine judges its responses
  (`pr_loop.judge_responses`), and everything the factory posts on a PR carries `pr_loop.FEEDBACK_MARK` so it is
  never read back as feedback. Never give an agent feedback from outside the team. Tests in `tests/test_pr_loop.py`,
  `tests/test_ci_fix.py` and `tests/test_pr_feedback.py`. "The team" is an author's role on the repo read from the
  host (`pr_loop.with_roles`, failing closed), never their author association. Each reply is posted once: its
  `pr_loop.reply_marker` is looked for on the host before posting and after any failed POST.
- Product work ledger (ADR-0040): every delivered assessment is folded into the product's
  `work_items` by the pure `ledger.reconcile` (fingerprints, status, history). An issue is fixed
  only when its check really ran again; judgement items close only after a change addressed
  them. Changes address items through `FeedbackInput.items` (`ChangeManager.feedback`); won't
  do / accepted risk need a reason (`decide_work_items`, steering). Tests in `tests/test_ledger.py`.
- Scan stations (ADR-0034/0035): a `scan` check is named after what it checks (`check:`
  secrets | code | dependencies | config); the provider (local tool, github, snyk, agent) is
  chosen under `checks:` in the config or per station, with an agent fallback
  (`checks.plan`, pure). Tools are catalogue entries (`tools.TOOLS`, extended by `tools:`);
  parsers are pure (`tools.PARSERS`), and a new tool or parser gets a test in
  `tests/test_tools.py` on its real output format. Never keep or log a tool's raw output:
  only normalised findings, without matched text. Service tokens are references passed
  through the environment. Agent findings are judged by `checks.judge_agent` (real files,
  capped at high). Every scanner (secret scan, scan stations, repo scan) reads
  `stations.committed_files`: a copy of the tracked and new non-ignored files, never the worktree,
  so dependencies and build output are not reported as the product's findings
  (`tests/test_scan_scope.py`). A diff that adds or edits a scanner's exclusions (`.gitleaks.toml`,
  `.trivyignore`, …: `risk.SCANNER_EXCLUSIONS`) is held for a person (category 2).
- Image findings (ADR-0042): the Build station reads the image scan's Trivy JSON (`scan_command`
  with `--format json`) through the pure `image_scan.parse`/`judge`. Origin decides the route: a
  package the product's lockfile pins is an app dependency (fail to develop with the exact bump);
  OS packages and unpinned language packages are the base image's (hold for a person); no fix
  released holds until a person accepts the risk. The same app findings after a fix loop hold. Only
  normalised findings are kept (`artifacts/<change>/image-scan.json`), and every scan is folded into
  the work ledger (`ledger.fold_image_scan`, category `image`) so a person can accept a risk with an
  expiry and resume. Output that isn't Trivy JSON falls back to the exit code, and says so. Tests in
  `tests/test_image_scan.py`.
- Base images (ADR-0045): a pack lists its approved runtime images in order (`stack.base_images`: a
  Dockerfile stage each, `login` naming a `registry_logins` entry); the template picks one with
  `ARG RUNTIME`. A hold on the base image's own findings makes Build try the next one
  (`--build-arg RUNTIME=<stage>`, scanned and started once: `_runtime_check`), keep the first that
  passes, record `artifacts/<change>/base-images.json` and propose it as the default
  (`ledger.propose_base_image`). Accepting a base-image risk is factory-wide (`base_images.record`,
  meta `base_image_risks`): honoured for every product on that image, closed when a scan no longer finds
  it. Registry tokens are secret references passed to `docker login --password-stdin` (capability
  `pull-image`). Pure helpers in `base_images.py`; tests in `tests/test_base_images.py`.
- Failure classes (ADR-0043): a failed step is `work`, `infra` or `decision` (`failures.py`, pure
  rule tables; anything unrecognised is `work`). `ctx.agent` and privileged `ctx.cmd` retry infra
  failures in place with backoff (`budgets.infra_*`) and set `ctx.stop` when retries don't cure
  them, so the pipeline holds instead of routing to `on_fail`; agent-written (`untrusted`) commands
  are never classified. Pass `retry=False` for a step that isn't safe to repeat (`gh repo create`,
  `gh pr create`). A new rule gets a case in `tests/test_failures.py` with an ordinary work failure
  that doesn't match it. A hold that a person must unblock sets `StationResult.required`; resume
  refuses until it is done (`ChangeManager._action_done`). Agent calls run under
  `agent_call_minutes` / `agent_stall_minutes` and the change's time budget, all in agent time.
  No-progress stop: before routing a failure to repair, the pipeline compares it with the last one it
  routed (`Change.last_routed`: station, `failures.failure_fingerprint`, committed tree from
  `Workspace.tree_id`); the same failure on the same code holds with the cause and what the repair agent
  said, instead of looping; resume clears it. Before live e2e and the verifier, acceptance probes the app's
  liveness path from the sandbox the way the test clients reach it (`target_probe_command`: through the
  egress proxy, or directly for loopback); unreachable is `infra`. Tests in `tests/test_no_progress.py`.
- Model access goes through the gateway seam (ADR-0036, `gateway.py`): `ClaudeAgentRunner`
  opens a gateway session per agent call (a virtual key behind a gateway) and closes it in
  a `finally`. A sandbox never gets a credential the session withholds
  (`SandboxSpec.withhold_env`); a refused key holds the call, never falls back to direct
  access. A new gateway is one class in `gateway.PROVIDERS`, tested with a fake HTTP
  function in `tests/test_gateway.py`.
- More than one model (ADR-0059, `model_routing.py`, pure): off by default (`model_routing.enabled`), then one model
  per tier exactly as before. On: `chain_for` gives a call its models (a station pin, else the spec's tier; the tier's
  chain, its own model first); `StationContext.agent` moves to the next at once only when `fails_over` (ADR-0043 rules
  that lie with the model, or a usage-limit refusal: never a work failure, the gateway, the network or a budget), each
  a `model_failover` decision event and its own gateway session. Second opinions (`second_opinions`, code-review only):
  the engine merges the reports (`merge_reviews`) and `review.judge` decides; a second opinion that can't be had is
  recorded and left out. `errors` refuses what can't run (a non-Claude model without the litellm gateway, a model
  outside `allowed_models`, judges on the fast tier) at config load and on `PUT /api/model-routing` (admin; the
  override is `meta.model_routing`, read at every call). A new judging station that takes second opinions needs its
  own merge rule first. Tests in `tests/test_model_routing.py` (`FakeAgentRunner.model_fail`, `review_findings`).
- Cost by model and vendor (ADR-0060, `pricing.py`, pure): every agent call is priced by `price_call` from the price
  book (`model_prices:` over the gateway's LiteLLM prices, kept in `meta.model_prices_gateway` at the gateway check,
  over the shipped Anthropic list `SHIPPED`, dated `SHIPPED_AS_OF`); `cost_usd` is the factory's meter, the CLI's
  figure stays in the call record (`pricing.cli_usd`). A model the book doesn't know is unpriced and flagged, never
  priced as another. `pricing.estimate` re-prices delivered new products' tokens per station on the models
  `chain_for` gives now (`GET/POST /api/cost-estimate`). Never ship another vendor's prices: the gateway knows them.
  Updating the shipped list updates `SHIPPED_AS_OF` and `test_the_shipped_book_is_anthropics_list_prices` together.
  Tests in `tests/test_pricing.py` (`FakeAgentRunner.usage`).
- Station contract (ADR-0037): every station follows a type in `contract.STATION_TYPES` that fixes
  its column, `needs` and `gives` (versioned artifact types such as `spec@1`). Publishing checks
  container fit (column, data, floor) and owner role ids (`contract.fit_errors`, pure). When code
  changes, test, a secret scan and change-risk must run after the last branch change and before
  any `image`/`url`/`pr`; a repair that changes the branch re-enters verify. The engine records
  entry artifacts and each station's outputs in `artifacts/<change>/ledger.json` and checks them
  against `schemas/artifacts/<type>.v<n>.json` (`engine/handoff.py`): an invalid output fails its
  station. A breaking change to an artifact is a new schema version, never an edit; a new
  built-in handler gets a type and a collector, with a test in `tests/test_station_contract.py`.
  A station's handler follows its lane's `works_on` (`handler_for`); publish refuses a station
  without one, so a run shows only its lane's stations (`WorkflowDoc.plan`).
- Phases and capabilities (ADR-0039 §2–§5): columns come from the phase registry
  (`contract.PhaseRegistry`: the seven built-ins, org look-and-decide columns from `phases.columns`,
  pack phases from the packs under `packs:`). Each station uses capabilities inside its phase's `allows`
  (`contract.capability_errors`); a new built-in type declares `uses`. At runtime a station gets only
  its grant (`WorkflowDoc.grant`): agent tools through `ctx.agent`, credentials through
  `ctx.secret(ref, purpose, capability)`. A new credential use names the capability it serves; never
  call `ctx.secret` without one inside a station. Tests in `tests/test_phases.py`.
- The builder (ADR-0039 1c): what a phase box offers comes from `station_templates.py` (built-in
  types, scans per check, a custom step, pack stations). Keep it pure; the draft stores, publish
  still checks everything. A new built-in type is offered automatically in its column; a new preset
  gets a case in `tests/test_builder.py` showing it publishes on each default lane.
- Design decisions (ADR-0044): a stack pack may ship `decisions.yaml` (questions, options, pillar). The
  design station (`engine/design_station.py`) has the architect answer every question in the product's
  `docs/decisions.yaml` and write `docs/roadmap.md`; the pure `decisions.judge` decides, never the agent.
  The lane's `decisions` (autonomous | ask) and `decision_constraints` (allowed options per question,
  checked at publish against installed packs) say who answers; ask mode waits on the same review page as
  the spec gate (`Change.decisions_pending`). The engine renders one ADR per answer (`render_adrs`) and
  folds deferred roadmap rows into the work ledger (`ledger.fold_roadmap`). Intake's open questions
  (`docs/open-questions.yaml`), blocking ones included, go to the architect, who answers them in the sheet;
  in a lane with a design station intake stops only on a stack conflict. On the review page everything a person says goes through
  `ChangeManager.align` (choices, open-question answers and comments, sent together): one alignment turn
  of the design station (`Change.discuss_pending`) where the architect may change only the design docs;
  a requirements change it reports (`Change.rework_requirements`) goes back to intake, then design.
  Tests in `tests/test_decisions.py`.
  Modules (ADR-0044 §3, `nextjs-web` 1.3.0): the template's auth, authz, logging, metrics and tracing are
  ports with adapters and contract tests under `src/modules/`; `modules_isolated` and `module_contracts`
  are the pack's own signals. The pack's `admin_secret` names the Secret holding the deployment's first
  admin; the acceptance station reads it through the deploy provider's optional `read_secret` (not
  recorded, values redacted) and passes it to e2e and the verifier only by environment name
  (`E2E_ADMIN_*`; a sandboxed command inherits a redacted value by name, an agent session through
  `AgentRequest.secret_env` / `SandboxSpec.allow_env`). Never put a credential in a prompt or argv.
  Tests in `tests/test_app_sign_in.py`.
- Look and feel (ADR-0044 §4, `nextjs-web` 1.4.0): a pack's `stack.ui` names the designer's skill, the UI
  rubric and the folder the e2e suite saves route screenshots in. The design station runs the designer
  after the architect (`design_station._designer`, `ctx.agent(..., spec=...)`; only `docs/ui.md` may
  change). Screenshots become evidence (`_keep_screenshots`); the code-review station's UI review is
  judged by the pure `ui_review.judge` and is reported only, never a failure. Tests in
  `tests/test_ui_review.py`.
- What the product and change pages show a person (the factory UI): pending actions come from the pure
  `attention.pending_actions` (`GET /api/attention`, `ChangeDetail.actions`), and every event's level
  (error, warn, info, debug) from the pure `levels.level_of` (`Event.level`). Decide these in the engine,
  never in the page; a new status, hold or event shape gets its case in `tests/test_attention.py` or
  `tests/test_levels.py`.
  The redesigned UI (plans/ui-redesign.md) reads the same way: the product page's status phrase, health card (app
  and telemetry apart), one primary action and release/incident timeline come from `overview.py` and the pure
  `timeline.of_product` (`GET /api/products/{id}/overview`), the shell's health dot from `HealthView.summary`, the
  estimate under Create from `GET /api/estimate`. Simple is the default and uses plain words only;
  "Show engineering details" (`web/src/simple.tsx`) reveals detail in place, never a pending action.
  `web/e2e/ui_redesign.py` (CI `e2e`) checks phone fit at 390 and 320 px, light and dark, the plain-words list and
  one primary action; a new page joins its list.
- Run and maintain, then retire (J4, J5, ADR-0049): what running a stack takes is the pack's `stack.operate`
  (availability target, metrics, data commands naming `{database}`, upkeep check). The Operate watch
  (`engine/operations.py`) reads live factory-built products read-only, never while a change deploys, and keeps
  numbers only; verdicts are the pure `operate.py` (`evaluate`, `judge_backup`, `judge_restore`, upkeep parsers
  on the tools' real formats). A breach is an `incident` ledger item and an upkeep finding an `upkeep` one
  (`ledger.fold_watch`): fixed only when the check ran again after the fixing change stopped. A backup counts
  once a restore drill, away from production, matched its fingerprint; backups and command output are never
  logged. Retiring (`engine/retirement.py`, pure `retire.py`) goes in recorded steps and seals a decommission
  record; nothing starts on a retired product (`start_change`). Product items go to the owner
  (`attention.product_actions`); the owner may steer. Tests in `tests/test_operate.py`,
  `tests/test_operations.py`, `tests/test_retire.py`.
- Evidence is signed (ADR-0050, `signing.py`): every seal (a change's and the decommission record) writes
  `manifest.json.sig` (OpenSSH SSHSIG, ed25519, namespace `agent-factory-evidence`) with the key in
  `<data>/keys/evidence/` and records its fingerprint (`signed_by`); a new kind of seal calls
  `evidence.sign_manifest` and checks with `evidence.verify(..., signed_by, trusted)`, never by hashes alone.
  `scripts/verify-evidence.py` is the verifier anyone can run: Python's standard library only (it must never import
  the factory), and it never trusts a key from inside the bundle. Tests in `tests/test_signing.py`.
  Key types (ADR-0054): ed25519, ECDSA P-256 and RSA 2048+ with SHA-2 (never SHA-1, never another curve), so a key in a
  customer KMS signs the same SSHSIG. A seal is **signed before anything of it is written**; a signer that can't sign
  records `evidence_seal_failed` (error level), leaves the earlier seal untouched, and the change offers `reseal`
  (`POST /api/changes/{id}/evidence/seal`). The KMS signer is licensed (`licensed/…/kms`, feature `kms`: AWS KMS, Cloud
  KMS, Key Vault over plain HTTPS, only a digest sent, every reply checked before use, trust only the current key and
  `AGENT_FACTORY_KMS_ALSO_TRUST`). Tests in `tests/test_kms_signing.py` and `licensed/tests/test_kms.py`.
- Config (phase B): `.agent-factory/config.yaml` is the shipped default and stays free of an install's edits; those go
  in the gitignored `config.local.yaml` beside it, merged at start by `config.load_factory_config` (pure `config.merge`;
  read only when `Settings.factory_config_local` is set, so tests never see a developer's file). A new entry point
  that runs the factory loads its config with `load_factory_config`, never `load_config` alone. Tests in
  `tests/test_config_local.py`.
- Secrets (S-06): a credential is a reference, resolved by `secret_refs.SecretResolver` just in time. Tokens are files
  by default: `env://NAME` reads `NAME`, else the file `NAME_FILE` names (`.secrets/`, mounted read-only at
  `/run/secrets`; `make secrets-files` moves values out of `.env`). `github-app://<app>/<installation>[#repo,…]` mints a
  GitHub App installation token per use (key from a mounted file, https, no redirects). A new token in `.env.example`
  ships as `NAME_FILE=/run/secrets/<name>`, never a value line. Tests in `tests/test_secret_files.py`.
- Text from outside the factory (a request, feedback, answers, PR comments, CI or pod output, a diff, file
  names) reaches an agent only inside `untrusted.block(source, text)` (S-11); every station agent's system
  prompt carries `untrusted.RULE`, and an agent run outside `ctx.agent` (retro, suggestions) puts it in its
  prompt. `tests/test_untrusted.py` fails on an f-string that interpolates a request, feedback or answers
  without it; a place that builds text no agent reads is listed there deliberately.
- The factory's own CI keeps its security gates (S-08, `.github/workflows/security.yml`, the image scan in
  `images`): every action pinned to a commit with its version in a comment; `.gitleaks.toml` allows exact
  values only, never paths or rules (`tests/test_ci_gates.py`). Security headers are one snippet,
  `web/security-headers.conf`, included again in any nginx location with its own `add_header` (S-10).
- Open core (ADR-0051): everything outside `licensed/` is Apache-2.0 and never imports it
  (`tests/test_licence_boundary.py`: imports, package deps, SPDX headers in `licensed/`, the core image stage). Paid code
  plugs in only through `extensions.py`'s entry-point group `agent_factory.extensions` at the named `POINTS`
  (`evidence_signer`, `audit_sink`, `report_pack`, `ui_slot`); a feature needing a new point adds it in core
  first. Safety (floor, sandbox, guardrails, sealing, signing checks, verifier, local sign-in, MFA) is never a point,
  and neither is tenancy: one factory serves one customer, and tenancy is enforced by the core when it comes
  (ADR-0051 §9). Registration is staged and published whole. An extension's signer is used only when named
  (`AGENT_FACTORY_EVIDENCE_SIGNER`) and fails closed (`SignerUnavailable`), never falling back to the local key.
  Licensed components check `licence.Live` before each use, never only at start.
  The licence key is checked only in `licensed/` (`agent_factory_licensed.licence`, offline ed25519, issuers in
  `issuers.txt`); every source file there starts with `SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial`.
  The factory image's default target is `core`; `--target enterprise` adds `licensed/` with `--no-deps`. Tests for
  `licensed/` live in `licensed/tests/` (`scripts/check licensed`).
- Single sign-on (ADR-0052): the auth service has its own seam (`factory_auth/extensions.py`, group
  `factory_auth.extensions`, point `sign_in`). A provider only proves identity (`start`, `finish` → `Identity`); the
  core decides everything else in `app.py`'s `/auth/sso/...`: browser-bound one-time state, redirect address from
  `AUTH_PUBLIC_URL` only, accounts bound to the verified `(issuer, subject)` through an immutable `uid`
  (`Store.sso_user`, `sso_identities`; names and emails are profile attributes; a taken name is refused, so no
  takeover; a deleted account's name is retired for good in `retired_usernames`, since the engine grants rights by
  name), disabled stays out, no API tokens for SSO accounts, at most `SSO_PENDING_PER_SOURCE` pending sign-ins
  per address, fixed `sso_error` codes only, log text through `_clean`. A provider may offer `available()` (the
  live licence), asked before listing, start and callback. Auth mounts only `.secrets/auth/`, never the factory's tokens. Tests in
  `auth/tests/test_sso.py` (core, fake provider) and `licensed/tests/test_oidc.py` (a fake identity provider).
  SAML (ADR-0052 amendment 2, `licensed/…/sso/saml.py`): an identity provider's form post to `/auth/sso/{id}/callback`
  decides nothing; the core holds it against a pending state of that provider (once, bounded) and bounces to the same
  path by GET, checked like any callback. That path alone takes cross-site POSTs in nginx. Signatures are checked only
  by signxml, at a fixed place (child of the Response or the Assertion), and every value is read from the signed
  element; one assertion per document, no DTD, no comments in the assertion. Tests in `licensed/tests/test_saml.py`
  (a fake identity provider that signs real assertions).
- Tests stay hermetic and run in parallel (`pytest -n auto` in CI and `scripts/check all`): a test never depends on the
  machine having Docker, a registry or a cluster (`make_factory` reports the environment up; a test about an outage
  sets its own `env_check`), and no test shares state through files outside its `tmp_path` or ports it didn't pick.
  The licensed features are also tested against independent implementations (`licensed/tests/standins/`: Keycloak,
  Vector, moto), skipped unless `AF_STANDINS=1`; a new integration gets a stand-in there when one exists, pinned in
  `scripts/standins.sh` by SHA-256 or locked in the `standins` extra.
- Record significant decisions as ADRs in `docs/adr/`. Every ADR has a **Best practices** section mapping the decision to
  `docs/practices.md` (from ADR-0041 on); update practices.md in the same change when a decision
  closes or opens an item there.
- SIEM delivery and the account id (ADR-0053): the `siem` audit file is the record and the queue; each destination
  (`licensed/…/siem/delivery.py`: HTTPS NDJSON or Splunk HEC, syslog over TLS) has a cursor and ships lines byte for
  byte, in order, in its own thread, asking `licence.Live` before every batch; a failure is counted
  and retried, never in a change's way, and its reason is a status code or exception type, never a body or token.
  HTTPS advances on the collector's explicit acceptance (HEC: an integer `code` 0). Syslog advances on a socket
  write and reports best-effort sends. `agent-factory-siem verify` checks an export's chain and verifies
  completeness against an expected start (`--from-genesis` or `--from-seq`) and end (`--through`,
  `--checkpoint`, or a readable `--record`). A risk hold names the change's requester. A sink may report `status()` (`Registry.audit_status`, shown
  on the Edition card). The engine reads `X-Auth-Uid` only with the gateway proof; records that name a person keep
  the id beside the name (`created_by_uid`, `requested_by_uid`), and checks of "is this the same person" go through
  `identity.is_person`, never a bare name comparison. Tests in `licensed/tests/test_siem_delivery.py` and
  `engine/tests/test_identity.py`.
- Incident response, the rest of slice 0 (`respond.py`, `engine/operations.py`, `engine/diagnose.py`): the ladder is
  re-apply → restart → **rollback to the previous healthy release** (automatic only when `schema_compat` says the newer
  change is additive; otherwise asked). A rollback that restores service after a failed restart confirms a release regression
  (`respond.release_regression`) and raises a `defect` work item; the diagnosis agent only **suggests** (read-only, a copy of the
  snapshot, beside the restore, its text through `untrusted.block`). Tests in `tests/test_recovery.py`.
- Factory continuity (ADR-0057, `continuity.py`, `engine/mirror.py`): mirror records hold identities and digests only and
  are signed with the evidence key over `continuity.signed_message` (a domain prefix, never the bare bytes). Pushes are
  fast-forward only, token through `workspace.token_env`, never in a change's way. Anything that reads a mirror checks the
  signature against a fingerprint given out of band (`continuity.read_mirror`, `scripts/rollback-from-mirror.py`, which
  never imports the factory).
- Report packs and the compliance pack (ADR-0056): a licensed `report_pack` renders from a change's sealed evidence only
  after the core verified the seal (`download_change_report`), from a copy, never writing into `artifacts/<change>/`.
  The compliance pack (`licensed/…/compliance`) states facts read from named evidence files and maps them to controls
  (evidenced | partial | gap | not covered; absent is never a pass), says "aligned with", never "compliant", and keeps
  control descriptions in our own words. A new control or framework gets a case in `licensed/tests/test_compliance.py`.
- Factory scope (plans/ui-redesign.md): every request is about this factory. An `X-Auth-Factory` assertion that isn't
  this factory's id answers 404 for every `/api` path but the public ones (`identity.out_of_scope`); nginx clears the
  header from browsers. Admin-only reads are listed in `identity.ADMIN_READS` (`/api/factory-settings`, built on the
  `settings_view.APPROVED` allowlist: a new config field is hidden until added, credentials are a status only). The UI
  hashes every query key with the scope (`web/src/scope.ts`). Tests in `engine/tests/test_factory_scope.py`.
- Products' telemetry (ADR-0055, `telemetry/egress.py`, `collector.py`, `deploy.py`, `connection.py`, `backends.py`):
  `Product.telemetry` is `off` (default), `existing` or `bundled`. The app's chart gets only `OTEL_*` env; egress
  objects are the engine's (one adapter per mechanism, labelled with the factory id and a spec hash) and a chart that
  renders any is still refused by `widening`. `telemetry_deploy.prepare` fails closed before anything is installed;
  `telemetry_deploy.check` reads back by owner after the release (`egress.classify`: ours drifted → re-applied and
  failed; this release's widening → removed and failed; anything else widening → held as `foreign_egress`, **never
  changed or deleted**), then runs the live enforcement probe (`egress.cases` / `judge_enforcement`) and writes
  `artifacts/<change>/telemetry-egress.json`. `app_network.after_release` uses the same owner test. Cluster images are
  `telemetry.collector_image` / `probe_image`, digest-pinned or unset (`scripts/pin-images.py`). Readback from a
  backend only through an adapter that declares isolation (`tenant-credential` | `dedicated`), selecting by factory and
  product id, never `service.name`; test records never count as real data. A new adapter gets its cases in
  `tests/test_telemetry_egress.py`; tenancy in `tests/test_telemetry_tenancy.py`. Request series (O5): the watch reads
  the pack's `http_server_request_duration_seconds_count` and falls back to `http_requests_total`
  (`operate.request_series`).
