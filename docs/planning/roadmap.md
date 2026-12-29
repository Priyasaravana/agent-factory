# Agent Factory: build plan

Updated 2026-11-17 (**end-to-end lifecycle audit in review on `test/e2e-lifecycle-audit`**: J1→J5 journey run, 6 findings fixed (security, reliability, cost), see J4/J5 below; **J4 and J5 merged as #185** (`702548e`), built in one PR (asked for by Saravana 2026-11-16, ahead of S-02's open part, whose placement stays his call); #182 merged 2026-11-17; 2026-11-16: **J3 closed; the security set "close the paths around the sandbox" is now, before J4**, both decided by Saravana 2026-11-16; S-01 merged (#181); S-02 (all but builds and the internet), S-04 and S-03's refusal in review on `fix/sandbox-paths` (#182, one PR for the rest, decided by Saravana 2026-11-16); 2026-11-15: **security assessment added to the backlog**, 18 findings, placement proposed: [../security/assessment-2026-11-15.md](../security/assessment-2026-11-15.md); 2026-11-13: **J3 slice 3 in review**, `feat/j3-pr-feedback`: the team's feedback answered or addressed on the same PR; slice 2 merged #176; 2026-11-12: **J3 slice 2 in review**, `feat/j3-ci-fix`: red CI fixed on the same PR, rebased on repository sources (#167, merged); slice 1 merged #166; 2026-11-08: **J3 started**, PR loop poll and webhook both, decided by Saravana 2026-11-08; 2026-11-06: **J2 closed** by Saravana on Plant watering's iteration 4; J3 next; **J1 closed** 2026-11-05 on Plant watering's first delivery; "Now" done: items 1–4 merged, item 5 done by hand; J2 next; correctness set first, decided by Saravana 2026-11-04, see "Now" below; live campaign closed: J2 blue/green migration, one-per-strategy and pre-switch rollback proved, J1 repeatability not run; findings and assessment in [plans/live-test-usability.md](plans/live-test-usability.md); earlier 2026-11-02: ADR-0046 slice 4, blue/green per product, merged, #134; template nextjs-web 1.5.1,
phone-ready controls measured by e2e, in review; order decided by Saravana 2026-11-02: 1.5.1 before the
blue/green live run, so one new product closes J1's repeatability bar and proves blue/green).
**This is the one page to read for "what's next".**
- How the plan is kept (and kept from drifting): [README.md](README.md).
- Why this plan: [critique-2026-10-21.md](critique-2026-10-21.md) (critical review, journey step by step).
- Long-term vision and principles: [master-plan.md](master-plan.md).
- Current working state and how we work: [handoff.md](handoff.md).
- How we judge the work: [docs/practices.md](../practices.md).
- Decisions: [docs/adr/](../adr/) (stack packs: ADR-0041; failure classes: ADR-0043; design decisions: ADR-0044).

> **Who edits this page (decided 2026-10-26, replaces the single-owner session of 2026-10-21):** any
> session, in the same branch as the work it describes (README rule 2). Ticking items, adding status and
> adding backlog entries need no one's agreement; reordering milestones, changing a "Done when" or lifting
> the freeze needs Saravana's, recorded with its date. Concurrent edits meet as git conflicts: keep both.

## 🎯 North star: the golden journey (decided 2026-10-21)
The factory must show **the whole life of a product**, live, end to end, on a product worth demoing:
launch → design choices agreed → build a good product → verify → publish → deploy → iterate safely →
team repo PR → run and maintain → end of life.

- **Freeze:** no new ADRs and no new control surface until J5 has run live once. Only the ADRs the
  milestones below need (ADR-0043, a trimmed ADR-0044, ADR-0046 for J2) go ahead.
- **Each milestone ends with a live run** whose sealed evidence is kept as the demo record, and a short demo.
- **A journey acceptance test** (scripted, dry-run, in CI) grows with each milestone, so a working step
  never silently breaks. J1 steps merged 2026-10-27 (`engine/tests/test_journey.py`, `fd81b9c`); each
  milestone adds its steps there when it lands.
- A new idea that isn't on the journey goes to the backlog.
- **Ready for, proven, owned** (decided 2026-10-31; [master-plan.md](master-plan.md) principle 7): every
  delivered product states what it is ready for, proves it, and has an owner for what happens after delivery.
  The delivery outcomes behind it (repeatable quality, then safe operation) are in the "Done when" of J1, J2
  and J4; team delivery and the improvement loop are the two phases after J5. The J-order and the freeze stay.

Journey at the critique (main `9604e60`): 7 of 23 steps live, 9 built but unproven, 7 missing.
**Now (main `a827cd4`, 2026-10-25): 9 live** (+ e2e before deploy, + publish to GitHub), **4 built but
unproven** (design sheet, align with the architect, modules and sign-in, the chart's admin Secret),
look and feel in progress, and J2–J5 not started.

## ⏭ Next, in order
**Now: close the paths around the sandbox (decided by Saravana 2026-11-16, ~3.5 days), then J4.** The four
findings of the [2026-11-15 assessment](../security/assessment-2026-11-15.md) where agent-written code
reaches something it shouldn't come before J4, in this order (the rest of the assessment keeps the placement
in the backlog entry below):
1. ✅ **S-01, the engine proves a request came from the gateway: merged 2026-11-16 (#181, `60c1408`).** `factory-init` makes one random secret; nginx adds it as
   `X-Gateway-Proof` to every request it passes to the engine; the engine (`identity.read_proof`, `proved`)
   answers nothing without it but its own health check, whatever identity is claimed, the webhook included,
   and refuses to start in gateway mode without one (ADR-0012, updated). Tests `tests/test_identity.py`,
   `tests/test_least_privilege.py`; the live probe is `scripts/gateway-check.sh` (`make sandbox-check`,
   CI `e2e`, where it passed on the real stack).
2. ✅ **S-02, S-04 and S-03's refusal: merged 2026-11-17 (#182, `f580a4c`; one PR for the three,
   decided by Saravana 2026-11-16; [ADR-0048](../adr/0048-paths-around-the-sandbox.md), proposed).**
   - **S-02, three of its four fixes.** dind's entrypoint (`cluster/dind-firewall.sh`) drops every new
     connection from a container inside dind to the compose network, so a build, a start check, a scanner,
     a kind node or a pod can't reach the engine, auth or the gateway (only the model gateway's port stays
     open, for the sandboxes' egress proxy); dind is healthy only with the rule. The start check runs without
     capabilities, bounded, and with the sandbox image to ask from, on an internal network with no way out
     (`base_images.start_check`). Both deploy providers apply a default-deny egress NetworkPolicy (DNS and
     the namespace itself) before every release (`providers/app_network.py`; `app_egress: open` per blueprint).
     **Review fix (2026-11-16, sarvap37 on `e3bdbe0`):** policies add up, so a chart that ships its own
     egress-allowing policy would undo it; a deploy now refuses such a chart before installing (also another
     plugin's policy kind, a Role that may change policies, `hostNetwork`) and reads the namespace back after
     the release. The cluster-side ceiling (admission policy) is proposed with S-05.
     **Second review (2026-11-16):** the firewall fails closed (two rules, the first before dockerd starts,
     established connections cut, a health check on the real rules); apps already running on the local
     cluster get the policy at start; the smoke test proves the cookie stays off the apps' host. **S-02
     stays partly open**, and the residual risks in ADR-0048 are not accepted until Saravana records an
     acceptance.
     Proved on the real stack in CI `e2e` by `scripts/sandbox-paths-probe.sh`, which also lifts the rule for
     a moment to show it is what closes the path. **Not run in live mode:** the start check's isolated path
     and the NetworkPolicy were never exercised with real builds and a real kind cluster (CI is dry-run).
   - **S-04.** Apps on `127.0.0.1:<port>`, the UI kept on `localhost` (the gateway redirects), writes to
     `/api` and `/auth` refused when `Origin` is another site. `scripts/gateway-check.sh` in CI `e2e`.
   - **S-03's refusal.** `factory.shared: true` starts live only with the gateway in api_key mode.
3. **S-02's open part, builds and the open internet (size not known; placement is Saravana's call, not
   decided).** A `RUN` step and the scanner containers still have the open internet. BuildKit in dind
   refuses a custom build network (seen in CI 2026-11-16), so it needs a design: a BuildKit builder on its
   own network behind the egress proxy, or `--network none` after a sandboxed dependency fetch (changes both
   templates' Dockerfiles). Proposed: with S-07 (images built from the lockfile) before J4, since both
   change how images are built. The probe reports it as KNOWN until then.
- ⏳ **J4 and J5: built, merged 2026-11-17 (#185, `702548e`; one PR, asked for by Saravana
  2026-11-16; [ADR-0049](../adr/0049-run-maintain-retire.md), proposed).** Every J4 and J5 item below is built and
  scripted in the journey test (J4.0–J4.8, J5.1–J5.3, dry-run). **Not run live yet:** the live run that closes both
  is [plans/run-and-retire.md](plans/run-and-retire.md). Decisions for Saravana: `policies.recover.mode` default
  (shipped `manual`), `operate.upkeep_start` (shipped `ask`), the owner may steer like the creator, and whether the
  local target's restore drill (a scratch database, the app doesn't run on it) is enough for production.
  - **End-to-end audit, 2026-11-17 (`test/e2e-lifecycle-audit`, decided autonomously as Saravana asked):** the
    full check suite and the scripted journey J1→J5 run in the cloud session (the containerised stack couldn't
    be built there: Docker Hub is outside its network policy). Fixed, each with a test that fails on `702548e`:
    (1) **[high, security/reliability]** a held, paused, interrupted or waiting change survived retirement and a
    Resume would deploy to and publish a retired product: the freeze now cancels them (each settling production
    first) and `_execute` never runs a change on a product being retired; production is never restored onto a
    product whose app was removed. (2) **[medium, cost]** `upkeep_start: auto` restarted the same failed fix on
    every cycle without end: an item gets one automatic try (`operate.auto_upkeep_pick`). (3) **[medium,
    reliability]** a backup had no size bound and could fill the factory's volume: `operate.max_backup_mb`
    (5 GB, `ulimit -f`). (4) **[medium, reliability]** the watch read products one after another, so a few
    unresponsive apps delayed every other product's alert: readings are side by side (8 at once). (5) **[low,
    safety]** a pack database named `restore_drill` would make the drill drop production's: refused at load.
    (6) **[delivery]** this entry said "in review" after #185 merged. **From the PR's review (2026-11-19):**
    a retired product's export is deleted after `retire.keep_export_days` (90) with a deletion record; security
    S-14 in part (idle timeout `AUTH_IDLE_MINUTES` 60, sign-in refused when the cookie would cross the network
    in clear) and S-17 in part (`make backup` encrypts with age, plaintext only with `BACKUP_PLAINTEXT=1`).
    Still open: MFA/SSO, scrypt cost, signed evidence manifests. **For Saravana:**
    `model_gateway.change_budget_usd` has no default, so only attempts, loops and the time budget bound a
    change's spend.

**Before that (done):**
**Now: correctness before more live runs (decided by Saravana 2026-11-04, ~4.5 days).** The 2026-11-03/04
campaign showed the factory deciding on cut-off output, downgrading instead of stopping, and reporting more
than it proved ([plans/live-test-usability.md](plans/live-test-usability.md), "Assessment"). Results built on
that can't be trusted, so these come first, in this order; then J1's fresh-product run and the rest of J2.
The remaining usability findings wait in the backlog until J2 is done.
1. **Blue/green fails closed (L-3, ~½ day):** once production runs two colours, any reason to promote in place
   holds with that reason instead; the kept colour (the rollback target) is never removed by a fallback. Before
   any further blue/green run.
   ✅ **Merged 2026-11-04 (#150, `35d7073`):** `blue_green.in_place_refused` (pure) and the
   stations' `_keep_colors`, checked at both places production is changed in place: `deploy` for a change
   validated in place, and `promote` before announcing a fallback. On a production running two colours (or green
   alone) a blue/green product holds as a person's decision (`RequiredAction` `colors_in_place`, "Release this
   change in place" under "Needs you"), production untouched; resume only once the product is set to In place
   under Releases. A layout that can't be read holds as `infra`. Tests in `tests/test_blue_green.py`, including
   UX-20's case (the render check missing the colours).
   ✅ **Follow-up merged 2026-11-04 (#152, `5e7af04`), was `fix/blue-green-resume` (decided by Saravana 2026-11-04, review of #151):** a
   Resume without In place runs the blue/green checks again, so a cause a person fixed elsewhere carries
   on blue/green; if they still fail it holds again, production untouched. In place stays a separate choice.
2. **Cut-off output as a class (~1.5 days):** the executor keeps the full output in a file and marks a result
   `truncated`; code that decides on output reads structured output or refuses a truncated result, and a test
   finds decision code reading `.output`. Covers UX-13 (failing assertion kept apart from server logs), L-1
   (team-repo scan scope, a security check failing open), L-2 (design-doc guard), the call sites #147/#148
   fixed, and **UX-16** (the card's ticked item reaches intake whole, not `detail[:400]`; test: a suggestion with
   10 requirements arrives whole).
   ✅ **Merged 2026-11-04 (#151, `caef083`), was `fix/truncated-output`:** `CommandResult` keeps the tail in `output` (for
   people and the event log) and the complete output behind `whole()` / `lines()`, with `truncated` set;
   `whole()` raises `OutputCutOff` when only the tail is known (past 32 MB, or a source that kept only the
   tail). Every decision on a command's output reads it whole: L-1 (`_changed_files`, which also stops
   rather than scanning nothing when git can't list), L-2 (the design guards read `git status` whole and
   stop when they can't), #147/#148's Helm reads, the Ingress check, secrets, digests, ports, the PR URL,
   scanner reports, preflight. UX-13: a failed test command's hold leads with the failing tests picked
   from the complete output (`run_report.py`, pure: Playwright blocks and counts, pytest `FAILED`/`E`
   lines), then the tail, and keeps the complete output (redacted) in the change's evidence. UX-16:
   `ledger.request_text` sends each item whole; a suggestion past the sizes the card carries is sent back
   to its author, never cut (also stated in the suggestion schema). `tests/test_output_cutoff.py` fails on
   any new `.output` read that isn't a displayed tail or a listed display-only use.
3. **Waiting and budgets, minimum (~1.5 days):** reconcile the two cost meters first (L-5, UX-15); tell a
   provider rate limit from a spent quota and label a guessed reset as a guess (UX-18), resuming the station,
   not the whole acceptance; a re-entry caused by a pause doesn't count against the station's attempts (UX-19);
   a budget hold names the budget, its source, both meters and what to do (UX-15). The full waiting-state model
   (UX-12, UX-14, L-4) follows in the backlog.
   ✅ **Merged 2026-11-04 (`e0aad44`), was `fix/waiting-budgets`:** `waiting.py` (pure). **L-5 confirmed from the code:**
   a change's spend (`cost_usd`, so the campaign's $21.05) is the agent CLI's meter only; `max(CLI, gateway)`
   fed just the gateway's in-memory change budget, which a restart reset to nothing. Now the change records
   both meters (`gateway_spend_usd` beside `cost_usd`, both on the change card), the change budget counts
   from the change's recorded spend (`CallScope.spent_usd`), and each agent call keeps its tokens per model
   (input, output, cache read/write, the CLI's price) and says when the meters disagree. **The cause of the
   ~6× gap is not proved yet** (likely the gateway pricing cache reads differently): the next live run's
   agent-call events carry what's needed. UX-15: the gateway's per-call cap (`budget_exceeded`) is a new
   failure rule, `decision`, never routed to repair or retried; the hold leads with the budget (which cap,
   where it's set, both meters for the call and the change, what to do) and the factory never raises a cap.
   UX-18: a refusal is a **quota** (a named window, reset from the provider, or an estimate labelled so) or a
   **throttle** (the CLI's "not your usage limit", or no window: backoff 2→4→8→16→30 minutes, always labelled
   an estimate, never the quota's reset; after 8 in a row it holds for a person). `Change.pause` says which;
   "Needs you" and the summary say it. A paused change **keeps its temporary environment** and resumes the
   paused station (production is still settled; a restart's sweep removes it). UX-19: a pause never counts as
   an attempt, and redeploying an environment removed by a stop isn't one of deploy's. Tests in
   `tests/test_waiting.py`, plus cases in `test_failures`, `test_gateway`, `test_attention`, `test_pipeline`,
   `test_validation_env`. **Review fixes (2026-11-04):** the change budget is one sum on both paths (per call the
   higher meter, `Change.budget_spend_usd`, through `waiting.charge` for station, retro and suggestion calls),
   saved at each call's completion, so a restart neither reopens a spent budget nor loses a paid call; a throttle
   streak ends only when the paused station passes, not a redeploy on the way back. A change saved before
   the field starts its budget from the spend it recorded (the higher meter), never from zero.
4. **Phones checked, not estimated (UX-04, ~½ day; decided 2026-11-04: now, with this set):** the pack's e2e
   fails a route that scrolls sideways at 390 px, beside the tap-target check (nextjs-web patch release); a
   serious UI-review defect is shown in the delivery status and offered on the next iteration's card.
   ✅ **Merged 2026-11-05 (#154, `325c3ef`), was `fix/phones-checked`, nextjs-web 1.5.2:** `e2e/sideways-scroll.spec.ts` beside
   the tap-target check (both on `e2e/phone.ts`): every route at 390 px in every look, signed in where needed,
   fails when the page is wider than the screen or `<html>`/`<body>` hides sideways overflow, and names what
   sticks out. Run in a real browser against the template's preview: a 576 px row fails, hidden overflow fails,
   a 12-column `Table` passes, whole suite passes. **Found on the template itself:** `<Page>`'s grid column
   grew to its widest child, so a wide table widened the whole page (likely Expense claims' Manage page); the
   column is now `minmax(0,1fr)`. UI review: each finding is `serious` (stops a person using that screen: cut
   off, off-screen, wider than the phone, unreadable, broken) or `minor`; still never blocks. At delivery
   (`pipeline._fold_ui_review`, `ledger.fold_ui_review`) a serious finding becomes an open `ui` work item on its
   screenshot (a `bug`, high), recognised again by screen and wording, fixed when a later complete review
   looked at that screen and no longer reports it, reopened if it comes back, and back on the card when the
   change that addressed it is delivered still serious (review of #154); a person's decision stands.
   Shown in "Iteration N delivered" (a "serious screen defect" pill beside "verified live" and the list under
   "For the next iteration"), on the Look and feel panel, and as **Screen fixes** on the Next iteration card.
   Tests: `test_nextjs_pack`, `test_ui_review`, `test_next_iteration`.
5. **UX-02 by hand (no code):** re-publish the default New product lane from the current template (Back to
   factory default) so it has Promote; if a fresh product then runs on it, J1's repeatability run needs no
   new control (UX-01 stays in the backlog).
   ✅ **Done 2026-11-05 by Saravana:** on main `325c3ef` (nextjs-web 1.5.2 loaded), Back to factory default made
   New product **v14** active (from v13): acceptance → promote → handover, no update pending, draft discarded,
   design decisions autonomous, evaluation gate block (not triggered by a restore).
- **Then:** J1's fresh-product run (also J2's first proof of recovery **after** a blue/green switch), J2's CVE
  fix from the card, and J2's accepted/closed state and "Ready for" statement (UX-22, a change that moves the
  product's address says so, goes with it).
  **Decided by Saravana 2026-11-05: run J1 now, no create-time strategy.** A product's first change starts
  when it is created and a run reads the release strategy once, at its start, so the first delivery goes out
  in place; set Blue/green under Releases after it, and iteration 2 migrates (as Expense claims did). One
  fresh product does both: J1 on its first delivery, then J2 (switch, recovery after it). Choosing strategy
  and lane at creation stays UX-01, in the backlog; a running change never picks up a strategy changed mid-run.

**J0. Finish the open thread** ✅ folded into the J1 live run (2026-10-22). The evaluation harness can't run
pack cases yet (it always builds with the first blueprint), so the Next.js cases ran as ordinary products;
per-pack evaluation is in the backlog.

**J1. Launch, done well** ✅ closed 2026-11-05 (started 2026-10-21; see "Done when" below)
1. ✅ **ADR-0043 PR 2, e2e before deploy** (`936bfca`, nextjs-web 1.1.0; loopback fix `d161b28`, 1.1.1).
2. **ADR-0044, trimmed to J1 and agreed 2026-10-23** ([docs/adr/0044-design-decisions-modules.md](../adr/0044-design-decisions-modules.md)); four PRs:
   - ✅ **PR 1, decision sheet** (patch 0049, `ce49828`): the pack's catalogue, options, recommendation,
     pillar rationale, "Other…"; lane setting `decisions: autonomous | ask` with `decision_constraints` per
     question; engine-checked; answers become ADRs in the product repo; per-product pillar roadmap folded
     into the ledger.
   - ✅ **PR 1b, align with the architect** (patch 0050, `eb60339`, `d5df28b`): intention → spec → plan; open
     questions go to the architect, not back to the requester; the person's choices, answers and comments
     go to the architect together in one turn; a requirements change goes back to intake; one approval on
     the align panel. Autonomous lanes never stop for questions.
   - ✅ **PR 2, modules and sign-in** (`a827cd4`, nextjs-web 1.3.0, merged 2026-10-25): auth, authz,
     logging, metrics and tracing behind ports, adapters and contract tests; local accounts with sign-in
     pages; first admin from the chart's `<release>-admin` Secret; live e2e and the verifier sign in (by env
     name, redacted); signals `modules_isolated` and `module_contracts`; **Design decisions** setting in the
     workflow editor.
   - ✅ **PR 3, look and feel** (`8a94f8b`, nextjs-web 1.4.0, merged 2026-10-26; follow-ups `69d9fe3`,
     `008a09d`, `c5ec9b0`): Tailwind + shadcn/ui, shared tokens, designer agent, screenshots per route,
     accessibility and interaction states, UI review reporting only. Folded in: the factory's product page at
     phone width, a **"Needs you"** panel, collapsible panels with summaries, engine-decided **event levels**,
     and the name **Agent Software Factory**.
   - ✅ **Approved base images** (ADR-0045, `66054c0`, nextjs-web 1.3.1): approved images, a fallback at Build,
     factory-wide image risk decisions. (A new ADR during the freeze: accepted because base-image CVEs held
     every live run.)
   - ✅ **Live e2e reaches the app** (`9564283`, nextjs-web 1.3.2): Playwright ignores `HTTP_PROXY`, so the
     template sets `use.proxy` when `BASE_URL` isn't loopback. Found by Book lending (2026-10-25), whose three
     `ENOTFOUND` failures were routed to the developer as work and held the change after ~$4.90.
   - ✅ **Planning in the repo** (`0794b67`, merged 2026-10-26): `docs/planning/` is the only copy of the plan,
     checked by `engine/tests/test_planning_docs.py`, so any agent on any account can pick up the work.
   - ⏳ **Before the acceptance run (~2.5 days):**
     - ✅ **No-progress stop and target probe (ADR-0043 follow-up; `9888491`, merged 2026-10-27):** the same failure (fingerprint) at the same station on the same committed tree, after a
       repair that changed no code, holds with the cause and what the repair agent said instead of looping
       (`RoutedFailure`, `failures.failure_fingerprint`); before live e2e and the verifier, acceptance probes the
       app's liveness path from the sandbox the way the test clients reach it (through the egress proxy, or
       directly for loopback), and an unreachable target is `infra`: retried in place, then held, never sent
       to the developer. Tests in `tests/test_no_progress.py`. Later, optional: classifier rules for
       `ENOTFOUND` / `ECONNREFUSED` on the target host; the golden-path skill stops the preview by pid, not `pkill`.
     - ✅ **Journey acceptance test (`fd81b9c`, merged 2026-10-27):** a scripted
       dry-run of the J1 flow, run by CI's engine tests (`engine/tests/test_journey.py`): one Next.js product
       driven through the HTTP API as a person would: Design decisions set to ask in the editor → request →
       review gate under "Needs you" → align (a choice, an open-question answer, a comment) → approve →
       Level 3 with the module signals → e2e against the preview before build → live e2e signed in as the
       chart's admin, after the target probe → publish to the org → sealed evidence. Each assertion names its
       journey step (J1.0–J1.7), so a failure says which step broke; it grows with each milestone.
     - ✅ **Pin the scanner images (`5d2c42a`, merged 2026-10-28):** Trivy and syft
       off `latest`, pinned by version: `aquasec/trivy:0.76.0` in the image scan, the config check (`tools.py`)
       and CI; `anchore/syft:v1.54.1` for the SBOM (the versions `latest` served on 2026-10-28, so findings
       don't move). `tests/test_scanner_pins.py` fails on a moving tag and on two Trivy versions (they share
       the `trivy-cache` DB). **Digests** (`823d72b`, merged 2026-10-28): index digests resolved by Saravana on
       the Mac, appended to every reference (`aquasec/trivy:0.76.0@sha256:2416d1f7…`, `anchore/syft:v1.54.1@sha256:3eb5379b…`);
       the test now requires a digest. This is the
       slice of "upgradable selections" J1 needs; the rest stays in the backlog.
3. ✅ **Publish to GitHub live** (2026-10-22): a dedicated GitHub org as `policies.publish.owner`, with a
   fine-grained token (Administration, Contents, Workflows read/write).
4. ✅ **First live run** (2026-10-22): "Book keeping" (nextjs-web 1.1.x): 9/9 requirements verified live by
   hidden scenarios, review 9/9, Level 3, published, $3.64. It found four factory bugs, all fixed and
   merged: preview probe blocked by the egress proxy (`d161b28`); git "dubious ownership" on the Mac mount
   widened the scan scope (`661badc`); image and tool scans bypassed infra retries (`d547252`); dind kept a
   stale base image, so builds now `--pull` (`dcf8c71`). Also merged: the product's Spend card and
   iteration summary (patch 0048, `40c8e8e`).
5. ✅ **Book lending, two live runs (2026-10-25 to 2026-10-27; not the acceptance run):** built on nextjs-web
   1.3.0, before the new look (1.4.0), the target probe and the no-progress stop. **Proved live:** a person
   choosing a design decision on the review page (look: warm) and the architect aligning to it; sign-in as the
   app's admin from the chart's `book-lending-admin` Secret on the cluster; 6/6 hidden scenarios live; Level 3
   (71/71); published to the org; a second iteration (`234341c4a9c5`, audit log and member erasure, $5.70)
   delivered and pushed to the product's `main` (by design: the factory owns its products' repos; branches and
   PRs are for team repos, J3). **Bug found and fixed** (`9013b79`, merged 2026-10-28): the iteration's autonomous design check made the architect take its recommendation,
   so the person's **warm** look became **neutral**. Now a person's earlier answers stand in autonomous mode
   (lane constraints still win) and keep their name in the ADRs.
6. ⏳ **J1 acceptance run** after PR 3, with Design decisions set to **Ask a person**: proves the align flow,
   modules, sign-in with the chart's admin Secret on the cluster, the target probe and the no-progress
   stop, and the new look, on one product. The journey acceptance test is its dry-run twin.
   **Run 2026-10-28/29: "Kudos board"** (product `5ff547d402cb`, change `75fd61391452`, nextjs-web 1.4.0,
   delivered, $6.38). **Proved live:** the review gate and alignment (the person changed the look to
   neutral-compact), sign-in from the chart's `kudos-admin` Secret, the target probe, the scanner digests, a
   hidden scenario catching a real bug (duplicate account 500 → 409, fixed by the loop), 11/11 requirements
   verified live, Level 3 (71/71), published and deployed. **Not met:** "a polished responsive UI": UI review
   3.4/5, responsive 2/5, controls about 28–30 px tall against R9's 44 px (the UI review only reports; the
   verifier uses curl). The no-progress stop didn't trigger (nothing to stop). **Factory bug found:** the Mac
   slept 1h04 during `make preview`; the preview never answered and went to the developer as code work (~15
   min, no change). Fixed (`6438826`, `d3fec2b`, merged 2026-10-29), broadened (agreed 2026-10-29: not about the
   Mac, about whether the environment is available, wherever the factory runs): after a failed command, the
   factory checks what it depended on (host sleep, Docker disk, sandbox, the environment's registry, deploy, scan
   and publish integrations) and retries or holds when something is down, instead of sending it to the developer.
   **Iteration 2, 2026-10-29** (change `d5e3de869ac0`, feature, product-change lane, autonomous decisions, $6.02,
   54 min): "every control at least 44 px on phones, keep the look". **Proved live:** the person's look stayed
   *neutral-compact, decided by admin* (decision sheet unchanged, `9013b79`); UI review 4.0/5, responsive 2 → 4
   ("controls reach 44 px, nothing scrolls sideways at 390 px"); the environment check's note reached the
   developer on a real e2e failure ("…checked what the command depends on (Agent sandbox; Docker disk space) and
   it is all available", `d3fec2b`); a hidden scenario caught a real phone bug (a 60-character name made the board
   scroll sideways), fixed by the loop; 11/11 verified live; Level 3. Not exercised: the sleep retry (the Mac
   stayed awake). **Found:** (1) the cause is the template: the *neutral-compact* look scales spacing by 0.75 and
   the root font to 14 px, so `min-h-11` renders ~29 px in every product on that look (template 1.4.1, shipped as **1.5.1**);
   (2) the verifier has no browser and judged the phone layout from the CSS, estimating widths (backlog); (3) on
   phones the header became a ~110 px two-row block and no longer shows the signed-in email (a candidate first
   suggested feature for J2). **J1 status (2026-10-29):** Kudos board meets the "Done when" after iteration 2;
   a new product would still start with small controls until template 1.5.1. Closing J1 on this run, or after
   1.5.1 and a new-product run, is Saravana's call (decided 2026-10-31: after, see "Done when"). J2 starts in the next session.
- **Done when:** a new product, built from scratch, is one Saravana would show a client: agreed design
  choices, auth on protected writes, a polished responsive UI, published repo, deployed, Level 3.
  **And repeatable (decided 2026-10-31):** a second product of a different shape, built from scratch on
  template 1.4.1, meets the same bar **on its first delivery, without an iteration**, with tap targets measured
  by the pack's e2e so a miss fails the build. Kudos board alone needed iteration 2, so J1 stays open until then.
  🔄 **Template 1.4.1 ships as nextjs-web 1.5.1** (`feat/template-1.5.1`, in review; 1.5.0 was taken by the blue/green
  charts): a `phone` variant in px (`@media (width < 640px)`) and `phone:min-h-[44px]` on Button (also `min-w`),
  Input, Select, Textarea, the dialog and toast close buttons, the app name and the nav links; `e2e/tap-targets.spec.ts`
  measures every route at 390 px in every look (signed in where the route needs it) and fails on a control under
  44 × 44 px; the UI design skill says so. Run in the cloud session against `make preview` with local sign-in: before the
  fix every look failed (inputs and the sign-in button 40 px in the default look, 26 px in neutral-compact; the
  app name 21–24 px), after it the whole e2e suite passed (23/23). Engine test:
  `test_every_control_is_phone_sized_in_every_look_and_e2e_measures_it`.
  **Order (decided by Saravana 2026-11-02):** 1.5.1 first; then the blue/green live run (J2) is a **new product of a
  different shape** from Kudos board, built from scratch on 1.5.1, so the same run is J1's repeatability proof.
  ✅ **J1 closed 2026-11-05 (decided by Saravana): met on first delivery; one Resume after a factory fault.**
  Plant watering (`9e7e05c0c395`, nextjs-web 1.5.2, New product lane v14), iteration 1, no second iteration:
  decision sheet of 5 answers (autonomous, recorded in the repo); R7 "Writes need sign-in" and R8 admin-managed
  accounts verified live; **10/10 requirements verified live**, six hidden scenarios pass; preview e2e passed
  with the phone checks (tap targets, sideways scroll at 390 px, every look); UI review 3.6/5, **0 serious**;
  repo `software-factory-apps/plant-watering` published; validated in a temporary environment, then Promote
  put the tested image (`sha256:88d6…`) into production, read-only checks passed; **Level 3, 71/71**. Cost
  $5.78 CLI / $5.61 gateway: the meters agree (the campaign's ~6× gap did not appear). The qualification: the
  first pass's fix (H5, UX-11's 500 on a duplicate email) held at implement on Chromium "Target crashed" in
  the sandbox, a factory fault fixed in #156 (`--shm-size`, one rerun on a pure browser crash); after one
  Resume, preview e2e passed first time. Left for iteration 2: 9 minor UI findings, mostly drift from the
  designer's `docs/ui.md`, and the phone table's Status column starting off-screen with no scroll hint.
  UX-11 seen on two products: fix it in the template (backlog, next template release).

**J2. Iterate safely** ✅ closed 2026-11-06 (~4.5 days; ~10 with validate, promote and roll back, decided 2026-11-01; see "Done when" below)
- **First, plan the next iteration (~1.5 days; agreed 2026-10-26).** Today a delivered product continues
  through the feedback box or by ticking items in the Work items panel (pillar roadmap deferrals as
  "recommendation" items, image CVEs), but nothing suggests the product's **next features**, and the panel
  sits further down the page with assessment wording.
  - **Suggested features:** at each delivery, the **architect** proposes next features (from out-of-scope
    requirements, "later" answers to open questions, and obvious next user needs) and the **designer** adds UX
    improvements from the route screenshots; 3–5 in total, ranked by value, each with rough size and the
    requirements it would add. They go into the ledger in a new **`feature`** category, to accept, reject
    (with a reason) or leave for later.
  - **A "Next iteration" card in "Needs you"** once a change is delivered, grouped as Features (suggested),
    Quality (deferred pillar items) and Security fixes (open CVEs with a fix); tick, optionally add free text,
    **Start the next iteration**. The feedback box and the work items become this one flow (wording no longer
    says "assessment" for factory products).
  - **The engine picks the change kind** (pure, tested): CVE-only → upkeep; any feature → feature, carrying
    the fixes.
  - 🔄 **Build started 2026-10-28, alongside the J1 acceptance run** (asked for in the session that day; the live
    J2 run still waits for the J1 product). **Slice 1, merged** (`3a92577`): pure ledger
    functions, no API or web change: `parse_suggestions` (1–5, each with value, size and the requirements it
    would add), `fold_features` (category `feature`; a rejected suggestion stays rejected), `next_iteration`
    (features, quality, security fixes with a released fix), `pick_kind`, and a delivered feature closes on
    delivery (its acceptance verified it). Tests: `tests/test_next_iteration.py`. **Slice 2, merged** (`94ec787`,
    `b6538a6`): `suggest.py`, after each delivery of a factory product (like the retro:
    never delays or fails it), the architect (from the spec's out-of-scope, "later" answers and next needs, up to
    4) and, when the change kept route screenshots, the designer (UX improvements from them, up to 2) suggest
    next features, observe-only; the engine vets each one (`suggest.vet`: valid, no duplicate, best value first,
    top 5) and folds them into the work ledger; the prompts list earlier suggestions, so a rejected one isn't
    suggested again and an open one keeps its title. Tests: `tests/test_suggest.py`. **Slice 3, merged** (`f21ebdb`): `FeedbackInput.kind` optional: left out, the engine picks it from the ticked items
    (`ledger.pick_kind`; the feedback event records `kind_by` engine or person); `GET
    /api/products/{id}/next-iteration` (`NextIterationView`: features, quality, security, `can_start`, the
    latest change and its status). OpenAPI regenerated; `schema.d.ts` mirrored by hand (npm blocked), CI's web
    job confirms it. **Slice 4, merged** (`4c19e26`, 2026-10-31): the "Next iteration"
    card (`web/src/components/NextIteration.tsx`) right under "Needs you" on a factory product's page, from
    `GET /next-iteration`: Features (value and size), Quality and Security fixes to tick, optional free text,
    **Start the next iteration** → `POST /feedback` without a kind (the card previews the kind the engine will pick).
    Hidden while a change runs or is held. It replaces the change panel's feedback box for factory products (team
    repos keep their pull-request box); "Needs you" now points a delivered factory product at the card
    (`attention.py`, panel `next-iteration`); the work ledger no longer says "assessment" in its change text. The
    CI smoke test starts iteration 2 from the card. Not built or screenshotted in the session (npm blocked in the
    cloud and on the Mac's agent shell): CI's stack build and smoke test are the check.
    **Iteration 3 live, 2026-10-31** (Kudos board, change `2d17c4f736c8`, feature, delivered 17:08, ~$4.9): "on
    phones, show the signed-in email in the header; keep the header to one row" (R12). Live e2e failed once and the
    loop fixed it; 6/6 hidden scenarios, Level 3, published. **The first suggested features landed** (architect 3,
    designer 2: e.g. "Show Accounts only to admins", "Totals for this month"). Found: (1) Saravana found the page
    confusing (2026-10-31): two places started an iteration (the card and the Work items panel, which has its own
    kind dropdown, so this iteration was started there with the kind chosen by a person), empty groups vanished
    without a reason, nothing said what would start, and the card disappeared while a change ran; (2) the designer
    found no live screenshots (`screenshots/live/` missing) and suggested from `docs/ui.md` instead (backlog);
    (3) the host slept 5 min during implement (retried fine).
    **Slice 5, merged** (`61096f5`, 2026-10-31; layout decided by Claude at
    Saravana's request, his review of the feel to follow): one place starts an iteration. On factory products the
    Work items panel has **Add to next iteration** (ticks the item on the card) instead of its own start button
    and kind dropdown; team repos keep "Make a change". The card shows all three groups, an empty one says why
    ("None yet: suggested at each delivery", "No open vulnerabilities with a released fix"); long groups show 3 and
    "show N more"; a summary above the button says "Iteration N will be a feature (…): 1 feature, 1 security fix";
    while a change runs the card says "Iteration N is running" with its kind, what was asked and **Follow it**.
    `NextIterationView` gains `latest_iteration`, `latest_kind`, `latest_request`. Built and screenshotted at
    desktop and 390 px against a dry-run engine.
    **Next:** Saravana reviews the page; then iteration 4 on Kudos board from the card with a suggested feature
    (and a CVE fix if one is open: none was at iteration 3, so that half is his call), then rollback.
    **CVE half decided by Saravana 2026-11-02:** include a CVE fix if one is open when iteration 4 starts; if none
    is, the feature alone meets the Done when, and the evidence says no CVE with a released fix was open.
- Feedback → change → redeploy, run live on the **J1 acceptance product** (decided 2026-10-25: built on
  nextjs-web 1.4.0 with modules and the new look; not Book keeping, which predates modules).
- **Iterations keep agreed design decisions** (fixed 2026-10-28, see J1 item 5): the J2 live run checks that
  a person's earlier answers survive iteration 2 unchanged.
- **Validate, promote, roll back** (decided by Saravana 2026-11-01, replaces "rollback with `--atomic`";
  [ADR-0046](../adr/0046-validate-promote-rollback.md), proposed): production is never where a change is
  developed, debugged or repaired. Four slices (~6 days):
  1. ✅ **Last healthy release and rollback** (~1.5 days, PR #131, merged 2026-11-01, `8680c44`): deploy saves its
     intent before touching the cluster, then the Helm revision and the running image digest; the release
     is recorded and saved when acceptance passes. A deploy or acceptance failure, and any stop short of
     delivery (hold, cancel, engine error, restart), restores it: diagnostics first, then, fail closed, `helm rollback` to
     the recorded revision only if the record is complete, names this cluster, namespace and release, and
     the revision is in the history with the recorded image; then history, image, rollout, digest, liveness
     and readiness verified. Anything short of that holds as `infra` for a person. No `--atomic`.
  2. ✅ **Temporary validation environment** (~2 days; built with slice 3, decided by Saravana 2026-11-01, since
     slice 2 alone would never update production on a `helm` target; PR #132, merged 2026-11-01, `72a7f7c`): each change
     deploys to its own release and namespace (`<slug>-c<id>`, own ingress host, empty data, its own admin
     Secret); live e2e, verifier and repair run there; removed when the change stops and on archive, with a
     start-up sweep; a resumed change deploys a new one before acceptance. The `local` NodePort provider, and a
     lane version without `promote`, validate in place, and the event log says why.
  3. ✅ **Promote the tested image** (~1 day, same PR): a `promote` station after acceptance deploys the same
     image to production, checks it runs the tested digest, probes and runs e2e there; a failure rolls back and
     holds for a person; only then is the release recorded. Tests: `tests/test_validation_env.py`.
  4. ✅ **Strategy per product** (~2 days; PR #134, merged 2026-11-02, `56f12dc`): `in-place` (default) or `blue-green`,
     defaulted by the pack. **Shape decided by Saravana 2026-11-01:** two colours in production's one Helm
     release sharing its database (the charts run Postgres in the release, so two releases would split the
     data). Charts nextjs-web 1.5.0 and fastapi-service 1.1.0 render a Deployment per colour (blue is the one the
     app always had); `promote` stages the tested image on the idle colour, checks its digest, probes and runs e2e
     at `<release>-next`, then switches the Service; the old colour keeps running, so a rollback to the recorded
     revision switches users back without restarting it. Products made before these pack versions, the `local`
     target, and changes validated in place are promoted in place, and the event log says why. A **Releases**
     panel on the product page sets it per product. Tests: `tests/test_blue_green.py`.
     **Safeguards before merge (decided by Saravana 2026-11-01, schema check tightened after his review
     2026-11-02):** blue/green holds for a person unless the schema change is additive against the version kept
     for the switch back (`schema_compat.py`: parsed, not pattern-matched; anything it can't read needs a person's
     approval for those exact commits, or In place); production gets
     read-only checks only, on the preview and after any promotion (ADR-0046 decision 6 changed: e2e and the
     verifier run only in the temporary environment); the charts are checked in every strategy by real Helm in CI
     (`scripts/check-charts.py`, job `charts`), and the `Main` ruleset on `main` requires engine, auth, web, golden-path, images, e2e and charts to pass
     before merge (`charts` added by Saravana 2026-11-02; the session's proxy refuses ruleset writes).
- An **accepted / closed** state for a delivered change, so Outcomes can tell done from waiting.
- **"Ready for" statement** (decided 2026-10-31): each delivery states its tier, **demo**, **pilot** or
  **production**, worked out by the engine (pure, tested) from the sealed evidence, plus what the next tier
  still needs. First cut: demo = Level 3 and requirements verified live; pilot adds a named owner and a proven
  rollback; production adds J4's availability target, alert and tested restore. Shown on the product page and
  in the evidence; a product with no owner can't be above demo.
  ✅ **Merged 2026-11-05 (#157, `66a2b62`), was `feat/ready-for` (order decided by Saravana: build this and the accepted/closed
  state before J2's live runs):** `ready_for.py` (pure): demo = delivered + Level 3 + every requirement verified
  live (one with a stated no-live reason counts only with tests, and is named); pilot adds a named owner and a
  rollback proven on this product (a verified `rollback.ok` in any of its changes); production lists J4's three
  needs until J4 exists, so nothing is above pilot yet. Handover writes `ready-for.json` (sealed) and a
  decision event; `GET /api/products/{id}/ready-for` works it out again (the owner can change).
  **Owner** (`Product.owner`): the creator by default, an admin names another (`POST …/owner`, admin-only).
  **UX-22:** a delivery that changes the product's address says so at handover (event, `ready-for.json`,
  the panel), old and new. A "Ready for" panel on the product page (tiers, proven, next tier's needs, owner).
- **Accepted or closed** (decided by Saravana 2026-11-05: accept, and close with a reason; UX-14, and the
  blue/green drill's held trial `e56fb20c67ad` that nothing could close). 🔄 **In review, `feat/accept-close`:**
  `Change.outcome` (accepted | closed, who, when, note), recorded once, never changed, and the evidence
  re-sealed with it. **Accept** (`POST /api/changes/{id}/accept`): a delivered iteration only; deployed is not
  accepted until someone says so. **Close** (`POST …/close`, a reason required): a held or waiting change stops
  as Cancel does (production settles to its last healthy release if it was left serving this change's); a
  delivered one stays live, recorded as not accepted; a running change is cancelled first, never closed under
  its own feet. Both steer the product (its creator or an admin). Shown in the change panel (prompt, then the
  outcome; an "accepted" or "closed" pill beside the status) and on the Next iteration card ("Iteration N
  accepted by …" or "delivered, not accepted yet").
- **Done when:** iteration 2 is started from the "Next iteration" card with a suggested feature and a CVE fix,
  and a deliberately broken iteration rolls back while the previous version keeps serving. **And** every
  delivered change states what it's ready for and what the next tier needs (decided 2026-10-31). **And**
  (decided 2026-11-01) a change is validated in a temporary environment that is gone when it stops,
  production changes only by promoting the tested image, and one product runs blue/green while another
  stays in place.
- **J2 status (2026-11-05, Plant watering):** iteration 2 (`cce943a96980`) was started from the card ("Edit
  and remove plants, undo a watering"; no security fix was open, so the feature alone counts, as decided
  2026-11-02): 14/14 requirements verified live, Level 3, iteration 1 **accepted** (first live use of Accept).
  But it ran on the **Product change lane v2 (no promote)**: item 5 had only restored New product. So it went
  straight over production in place, though blue/green was chosen; its first live test failed and production
  was **rolled back to iteration 1** (`helm rollback`, health and readiness checks passed). **Decided by
  Saravana 2026-11-05:** that rollback counts as J2's rollback proof (Ready for: pilot), and a blue/green
  product on a lane without promote now **holds before deploy**, production untouched (in review,
  `fix/blue-green-lane`). Left for J2: restore the Product change lane, then **iteration 3**, a normal small
  change that does the first blue/green release (migration, temporary environment, promote).

- **J2, after iteration 3 (2026-11-06):** iterations 2 and 3 ran on Product change v2 (no promote): the
  restore had gone to New product twice (UX-23). Product change restored to **v3** (with promote) on
  2026-11-06. Left for J2: **iteration 4**, the first blue/green release. Lane findings: UX-23 to UX-25 in
  `plans/live-test-usability.md`.
- ✅ **J2 closed 2026-11-06 (decided by Saravana)** on Plant watering's iteration 4 (`c4888c5614a1`, Product change
  v3), "Filter plants by location", a suggestion started from the card (no security fix open: the feature alone
  counts, as decided 2026-11-02). Validated in a temporary environment (`plant-watering-cc4888c5614a1`),
  production untouched: its **first attempt failed its live test there and never reached users**, was fixed
  and redeployed to the same environment, then all six hidden scenarios passed. Promote put exactly that
  image (`sha256:0ebdf34…`) into production **blue/green**: staged on green while blue served, green checked
  read-only, users switched to green; blue (iteration 3) kept for an instant switch back. The first blue/green
  release, so Plant watering migrated from in place. The temporary environment and its namespace were removed
  at delivery. Ready for: **pilot** (production waits for J4). Rollback proof: iteration 2's verified in-place
  rollback (decided 2026-11-05). In place: the campaign's products. Cost $5.32 CLI / $4.50 gateway. Not
  proved, and not asked of J2: a rollback to the kept colour after a bad switch (J4's restore drill can
  add it).

**J3. Team repo (~3 days)** ✅ closed 2026-11-16 by Saravana (live acceptance completed 2026-11-15; its steps are `test_j3_team_repo` in `engine/tests/test_journey.py`, J3.0 to J3.4); started 2026-11-08; design and slices in [plans/pr-loop.md](plans/pr-loop.md)
- **Order decided by Saravana 2026-11-08:** build the PR loop first while he prepares the throwaway repo
  and token; one live run then proves the push and the loop together. Updates by **poll or webhook**, chosen
  per factory (`existing_repos.pr_updates`), both reading the PR itself from the REST API, plus Refresh.
- ✅ **Slice 1 merged (#166, 2026-11-09):** read and show the PR (CI, reviews, head commit; what couldn't
  be read is said); merged → outcome **merged**, items await verification; closed unmerged → **abandoned**,
  items reopen; a person's own outcome stops the following. Signed webhook `POST /api/hooks/github` (off unless
  chosen, HMAC checked, payload only names PRs). Pure rules in `pr_loop.py`, watcher `engine/pr_watch.py`,
  tests `tests/test_pr_loop.py`. Token needs Checks: read and Commit statuses: read besides Contents and
  Pull requests. **Review fixes (2026-11-08):** latest status per context and run per check; every page read
  (on the API origin, 10 pages at most); a CI or review source not read whole shows unknown, never passing;
  a merged or closed outcome finishes its event, items and seal idempotently, resumed by refresh, poll or restart.
- ✅ **Slice 2 merged (#176, 2026-11-13):** red CI on the PR's head commit offers **Fix CI**: a
  change that continues the PR (`Change.continues`, source `ci`) from the failing commit on the PR's branch,
  gated on its own diff, pushed fast-forward to the same branch (checked with `ls-remote` first; never forced,
  never a second PR), then the PR is read again. A member starts it (creator or admin, Needs you), or the lane
  does when its new **CI fix** setting is autonomous: once per failing commit, at most
  `existing_repos.ci_fix_auto_rounds` (2) per PR. A moved branch or a PR that got its outcome holds the fix with
  nothing pushed; merged or closed, the outcome carries to the fixes. Rules in `pr_loop.ci_fix` (pure); tests
  `tests/test_ci_fix.py`.
- ⏳ **Slice 3 in review (`feat/j3-pr-feedback`, 2026-11-13; scope widened by Saravana 2026-11-13 to "comments,
  changes requested, inline review, any form of feedback: answer it or address it"):** reviews with a body,
  inline comments and conversation comments are read with the PR and listed on the change page (new, answered,
  outside the team). **Answer feedback** starts a change that continues the PR (source `review`) and gives each
  piece one response: **addressed** (code changed and pushed fast-forward to the same branch), **answered** (a
  reply) or **declined** (with why), judged by the engine (`pr_loop.judge_responses`). Replies go in each inline
  comment's thread and in one conversation comment for the rest, all marked so the factory never reads itself
  back, and each reply is posted once (its own marker, checked on the host). Only feedback from people whose role
  on the repo (read from the host, failing closed) is write or above is acted on. A member starts it, or the lane when its new
  **Feedback** setting is autonomous (never twice for the same feedback, at most
  `existing_repos.feedback_auto_rounds` (3) per PR); one change continues a PR at a time, red CI first. Rules in
  `pr_loop.feedback_fix` (pure); tests `tests/test_pr_feedback.py`.
- **Next:** the live run (slice 4).
- ✅ **Repository sources merged (#167, `feat/repo-sources`, [ADR-0047](../adr/0047-repo-sources.md), asked for by
  Saravana 2026-11-09):** team repos from several orgs and hosts (github.com, GitHub Enterprise), each through a
  source with its own token and webhook secret; admins add sources on Integrations (no rebuild, no restart),
  members pick one when onboarding; private repos are cloned with the source's token (environment only); a
  `read` source assesses but never pushes; the recorded source is re-checked at every use and never swapped.
  Config keeps the floor (`allowed_hosts`, `source_token_refs`). Tests `tests/test_repo_sources.py`. Not yet:
  GitLab/Bitbucket providers, GitHub App tokens (after ADR-0038), onboarding many repos at once.
- **Live test** of the push/PR path (only tested against a fake `gh`): a throwaway copy of one of Saravana's
  repos with a small CI workflow; `existing_repos.write_token_ref` = a fine-grained token (Contents + Pull
  requests read/write on that repo only).
- **PR loop:** read checks, reviews and merge state (schedule + "Refresh"); red CI → fix on the same branch,
  same PR; any feedback from the team → a change that continues the PR and answers or addresses each piece
  (a member starts it, or the lane); merged → change closed,
  ledger items "awaiting verification"; closed unmerged → abandoned.
- **Done when:** an assessment item becomes a PR, CI fails once and is fixed on the same PR, and the merge
  closes the change.

**J4. Run and maintain (~4 days; ~6.5 with the 2026-10-31 additions)** · ✅ built and merged 2026-11-17 (#185), audited the same day, **run live by Saravana 2026-11-21** (the golden journey is complete; the freeze lifts)
- **First, a named product owner** (decided 2026-10-31; master plan §3J, still "later" in `models.py`): each
  product has an owner, its creator by default, reassignable by an admin; incidents, upkeep changes and the
  retire flow name the owner, and "Needs you" routes product items to them.
- **Availability target and alert per product** (decided 2026-10-31): the pack sets a default target (e.g.
  health success rate over a window), the product may tighten it; a breach is the alert that opens the
  incident below.
- **Product data backup and tested restore** (decided 2026-10-31): the pack declares the product's data and
  how to back it up; a scheduled backup, and a restore into a scratch release that the e2e reads back. A
  backup that has never been restored doesn't count.
- **A run survives a factory restart** (decided 2026-10-31): restarting the factory mid-change resumes the
  change at its station (durable state, idempotent stations), instead of losing or failing it.
- **A minimal Operate phase:** watch health and error rate from the app's `/metrics` and health endpoints;
  a breach opens an **incident** item in the product ledger; "Make this change" turns it into a fix change.
- **Scheduled upkeep:** dependency bumps and image rescans per live product; a new CVE or outdated
  dependency opens an upkeep change (confirmed 2026-10-26: rescans of live products stay here; until then
  CVEs are found at build and fixed by hand from the Next iteration card).
- **Done when:** an injected fault becomes an incident, a fix change and a redeploy without anyone opening a terminal.
  **And** (decided 2026-10-31): the product has a named owner and a declared availability target whose breach
  alerts; its data is backed up and a restore is proven; a factory restart mid-change resumes the change.

**J5. End of life (~2 days)** · ✅ built and merged 2026-11-17 (#185), audited the same day, **run live by Saravana 2026-11-21** (the golden journey is complete; the freeze lifts)
- A **retire** flow: freeze changes, final sealed evidence, data export, undeploy, archive the product repo,
  a decommission record on Outcomes.
- **Done when:** the J1 product is retired and its full history, from first request to decommission, can be
  shown from the evidence.

**Next, in order (decided by Saravana 2026-11-21): the golden journey is complete** (J4 and J5 ran live
2026-11-21), so the freeze lifts. The work is planned as **complete phases at AI build speed**, not by Saravana's
hours: each phase is one or a few PRs, built and reviewed by AI, and ends with a "Done when" that Saravana validates
(live where it touches a running product). Dates are targets with buffer before the release.

**Phase A. Close out the journey and harden (by 2026-11-26)**
- **Review (2026-12-02):** Owner-approved rollback, diagnosis evidence and release mirror recovery were corrected in review. The image job has 45 minutes to complete the runtime tests and scans.
1. Record the J4/J5 live run: its evidence and findings ([plans/run-and-retire.md](plans/run-and-retire.md),
   "What to write down"), in handoff and the plan.
   ✅ **Written up 2026-11-25** (`outcomes/baselines`): passes, what wasn't proven (J4.6 restart-resume) and findings
   UX-29 to UX-35 in [plans/live-test-usability.md](plans/live-test-usability.md); UX-29 (macOS probe) and UX-34 (approval
   hidden in Advanced) fixed in the same branch.
2. **Baselines** (vision G0): autonomy, change failure rate, lead time p50/p90, cost per delivered change (failures
   included, both meters), requirements verified live and share at Level 3, from the live runs so far, in
   [../outcomes.md](../outcomes.md).
   🟡 **Mac baseline recorded in #215 (2026-11-26):** all six measures from the 2026-11-25 reference snapshot
   are in [../outcomes.md](../outcomes.md#baselines-g0), with sample sizes and the gateway coverage caveat.
   `make baselines` can regenerate the dated section from the reference install.
3. **Incident response, slice 0** ([plans/stations-and-teams.md](plans/stations-and-teams.md)): snapshot first,
   re-apply, restart once, rollback when additive, the restored window, the states, DORA timings, the incident ↔
   change link; `operate.respond: auto`. An ADR-0049 §4 amendment.
   🟡 **Minimal slice in review (2026-11-22, `operate/incident-response-slice-0`):** snapshot first, re-apply,
   restart once, never over a newer release, the restored window (3 readings since the step, read every 10 s), the
   states, DORA timings and the incident ↔ change link; `auto` by default, acting alone only once a factory restore
   drill is recorded (`agent-factory factory-drill`) and, after a factory restore, once each record matches the live
   release; until then the owner runs the proposed step. **Next:** rollback when additive, the diagnosis agent,
   proven-defect bug changes. **Live 2026-11-22:** a deleted web pod recovered in about 32 s; the drift re-apply
   did not restore the release (cause being traced: failed steps now keep their command's output); not done.
   Drill gate and 120 s settle kept (decided 2026-11-22).
   🟡 **The rest of slice 0 merged on 2026-12-08 in #240** (asked for by Saravana 2026-12-01):
   ladder step 3, **roll back to the previous healthy release** (`respond.previous_release`; automatic only when
   `schema_compat` says the newer change is additive, else proposed to the owner), the healthy record moving back with
   it; a **confirmed release regression** (failed after a restart, restored by the rollback) raises a bug item linked to the
   incident (`ledger.defect_item`; started as a change only with `operate.upkeep_start: auto`); the **diagnosis agent**
   (`engine/diagnose.py`: one capped read-only call on a copy of the snapshot, beside the restore, never on its path; a
   suspicion is a suggestion, never a change). Tests: `tests/test_recovery.py`, `tests/test_operations.py`. **Left:** the
   live drift re-apply run (Saravana).
4. **The security groups that slipped:** S-05, S-06, S-07, S-08, S-10, S-11 (backlog entry "Security assessment").
   ✅ **S-08, S-10 and S-11 in review on `security/s08-s10-s11` (2026-11-24, stacked on the roll-up branch):**
   S-08: `.github/workflows/security.yml` (gitleaks over every commit with `.gitleaks.toml` allowing three exact
   test values, pip-audit on the engine and auth lockfiles, npm audit on the UI's runtime packages, CodeQL on
   Python, TypeScript and the workflows), a blocking scan of the factory, auth, web and sandbox images in
   `images` (fixable CRITICAL fails), every action pinned to a commit; tests `tests/test_ci_gates.py`. S-10:
   `web/security-headers.conf` on every response (CSP without inline scripts, the theme script moved to
   `/theme.js`), sign-in and the webhook rate limited per address; `tests/test_static_ops.py`,
   `scripts/gateway-check.sh`. S-11: `untrusted.py` marks a request, feedback, answers, CI and pod output, diffs
   and file names in every prompt, every agent's system prompt says what the blocks mean, and
   `tests/test_untrusted.py` fails on a prompt that puts a request, feedback or answers in unmarked.
   S-05 merged 2026-11-25 (#201). ✅ **S-07 merged 2026-11-25 (#204):** images from the
   lockfiles with hashes (checked against each image in CI), every image by digest, every download by a pinned
   checksum (`scripts/pin-images.py`, `tests/test_locked_images.py`). ✅ **S-06 in review on `security/s06-secret-files`
   (2026-11-25):** tokens as mounted files by default (`NAME_FILE`, `make secrets-files`) and short-lived GitHub App
   installation tokens (`github-app://`); `tests/test_secret_files.py`.
5. **One Dependabot roll-up**, and a **secrets scan of the whole history** (anything found is rotated first).
   ✅ **In review on `deps/rollup-2026-11-24` (2026-11-24):** the eleven open Dependabot PRs in one (engine and auth
   lockfiles, the web group, `ossf/scorecard-action` 2.6.0; engine pydantic taken to 2.14.4 to match auth). History
   scan ([../security/history-scan-2026-11-24.md](../security/history-scan-2026-11-24.md)): 421 commits on every
   branch, 7 findings, all test values or comments; nothing to rotate. A secret scan on every push is left to S-08.
6. **Factory continuity, issue #236** (added 2026-12-01 at Saravana's request, with the mirror built now):
   🟡 **Built 2026-12-01 on `feat/phase-a-recovery-continuity`** ([ADR-0057](../adr/0057-factory-continuity.md),
   proposed): the single-instance warning (`make up`, `agent-factory continuity`), the runbook
   [../recovery.md](../recovery.md) (backups off the host, failover, failback), the **signed healthy-release mirror**
   (`continuity.mirror`: one record per product pushed to a repository you control after every release and rollback,
   `engine/mirror.py`), `scripts/rollback-from-mirror.py` (roll back without the factory), `agent-factory mirror
   verify|promote`, and `scripts/site-loss-drill.sh` with RTO/RPO recorded by `factory-drill`. **Left:** the site-loss
   drill with failover and failback on a second machine (Saravana), which closes #236.
- **Done when:** an injected drift and a crash each restore in under 5 minutes with no development cycle, live;
  the six security findings are closed; the baselines are recorded.

**Phase B. Evidence anyone can verify (by 2026-11-29)**
- Evidence manifests **signed**, not only hashed; a **verifier** anyone can run on a downloaded evidence bundle.
  ✅ **Merged 2026-11-25 (#202, ADR-0050, proposed):** every seal (a change's and the
  decommission record) signs `manifest.json` with the factory's ed25519 key as an OpenSSH signature
  (`manifest.json.sig`, checkable with `ssh-keygen -Y verify`), records the signer, and the re-check fails on a
  removed, foreign or broken signature. `scripts/verify-evidence.py` (Python's standard library, plus ssh-keygen or
  `cryptography`) checks a zip or folder against a key or fingerprint given from outside the bundle. Key: `agent-factory
  evidence-key show|rotate`, `GET /api/evidence/key`, the evidence panel. **Left:** the live bundle on another machine
  (Saravana), then the config split on its own branch.
- `.agent-factory/config.yaml` split into the tracked default and a gitignored local override.
  ✅ **Merged 2026-11-25 (#203):** `config.local.yaml` beside the default, merged over it at
  start (`config.merge`, pure: mappings key by key, everything else replaced; `FactoryConfig.local_overrides` logged),
  read only when `FACTORY_CONFIG_LOCAL` is set (compose sets it to a read-only mount; the file never enters an image, `.dockerignore`; tests never read a developer's file). `make
  config-split` moves an install's edits out of the tracked file once and proves the result loads identically;
  `make upgrade` refuses while the tracked file has local edits.
- **Done when:** a sealed live run's bundle verifies on another machine, and a tampered copy fails.

**Phase C. Open core seam (by 2026-12-04)** · code split **confirmed by Saravana 2026-11-26**: one repo with
`licensed/` under a custom commercial licence (not ELv2 or BSL); telemetry (O1–O7, below) after the seam, on its own branch
([plans/open-source-release.md](plans/open-source-release.md))
- **Review (2026-12-02):** Owner-aware cluster read-back and OTLP partial rejections are checked on the branch.
- `LICENSE` (Apache-2.0 with a directory map), the `licensed/` folder with its own licence, the CI guard, the
  extension entry points, the offline licence key, two signed images (core, enterprise) with SBOMs from one tag.
  ✅ **Merged 2026-11-27 (#220); built 2026-11-26 on `feat/open-core-seam` ([ADR-0051](../adr/0051-open-core-seam.md), proposed):** root `LICENSE`
  with the directory map; `licensed/LICENSE` (draft, for a lawyer before phase E) and `NOTICE`; the boundary test
  (`tests/test_licence_boundary.py`) and a CI build of core from a checkout without `licensed/`; `extensions.py` (five
  points; the evidence signer and change audit events wired); the offline key (`agent_factory_licensed.licence`,
  `make licence-issuer` / `licence-issue`); the first licensed feature, `siem`'s hash-chained audit file; Dockerfile
  targets `core` (default) and `enterprise`; `release.yml` (both images, SBOMs, cosign keyless, SBOM attested);
  `GET /api/edition` and the Edition card. **Left for Saravana:** make the issuer key on the Mac and commit its public
  line; then the live check below. **Revised 2026-11-27 after the review:** registration is staged and published
  whole; the licence is checked while running (`licence.Live`, every 10 minutes and each day); a signer is used only
  when named (`AGENT_FACTORY_EVIDENCE_SIGNER`) and fails closed if it didn't load; no tenancy point: one factory per
  customer, tenancy enforced by the core when it comes (ADR-0051 §9; the two-tenant test is the gate before
  self-service SaaS).
- **Logs, metrics and traces on open standards** (decided by Saravana 2026-11-26, all of it in this phase):
  slices O1–O7 of [plans/telemetry-standards.md](plans/telemetry-standards.md): one log contract on the
  OpenTelemetry log model for the factory and both packs, the factory's `/metrics` and `gen_ai.*` traces, a tested
  redaction boundary, both collector modes with engine-owned egress (read back against the expected policy, and
  supported for production per adapter only once its live enforcement check passes), the standard HTTP duration
  metric delivered at each pack's own path, the setup card with a Test connection that reports each hop it proved,
  then a live validation (O7, Saravana). Every signal carries a trusted factory and
  product id, readback is isolated by the backend, and readback never touches objects the factory doesn't own.
  About 20.5 h of AI build and 6 h of checks (revised for the two reviews of #218).
  ✅ **O1–O3 merged (#224); built 2026-11-28 on `feat/telemetry-o1-o3`** (parallel to phase D's branches, decided by Saravana
  2026-11-28): the log contract `schemas/telemetry/log-record.v1.json` (copies in both packs' `telemetry/`, kept identical
  by `tests/test_log_contract.py`); the engine's `telemetry/` package (`logs` on the contract with the OTLP logs bridge
  and `AGENT_FACTORY_LOGS_INGEST`, `metrics` at `GET /api/metrics`, `traces` change → station → agent call → tool call
  with `gen_ai.*` and one trace per change, `redact` the boundary with allow-lists and fail-closed drops counted on
  `telemetry_redaction_failures_total`); the factory id in the store's meta; the trace id in the evidence manifest;
  fastapi-service 1.3.0 and nextjs-web 1.7.0 on the contract with trace context, the bridge (`TELEMETRY_LOGS_INGEST`)
  and the boundary for logs and spans. The PR #224 review follow-up adds fail-closed exporter diagnostics,
  finite metric labels, post-validation station outcomes and persistent trace parentage. The Mac acceptance
  steps are in [upgrading.md](../upgrading.md#verify-telemetry-o1o3). promtool runs in CI `engine`. O1–O3 merged
  2026-11-29 (#224).
  🟡 **O4–O6 built 2026-12-01 on `feat/phase-c-telemetry-o4-o6`** ([ADR-0055](../adr/0055-telemetry-egress-and-readback.md),
  proposed; asked for by Saravana 2026-12-01 with the rest of the build): `Product.telemetry` (off | existing |
  bundled), engine-owned egress adapters (`telemetry/egress.py`: ten mechanisms, API detection, fail-closed plan,
  labelled and hashed objects), the factory-owned collector chart (`cluster/charts/telemetry-collector`, checked by
  `collector.chart_problems` in CI `charts`), readback by owner after every release (`app_network.after_release`
  brought under it: what the factory didn't make is held as `foreign_egress`, never deleted), the live enforcement
  probe and its evidence (`telemetry-egress.json`); O5: fastapi-service 1.4.0 and nextjs-web 1.8.0 emit
  `http.server.request.duration` beside the old counter, the watch reads `_count` with a legacy fallback,
  `GET /api/operations/old-counter`; O6: the Telemetry card on the product page, `GET|PUT /api/products/{id}/telemetry`,
  hop-by-hop Test connection (`telemetry/connection.py`) with isolation-declaring query adapters
  (`telemetry/backends.py`), the two-factory test (`tests/test_telemetry_tenancy.py`). **Not built:** the factory's own
  collector in compose (it exports with `OTEL_*` already), a per-pod token in existing mode (refused by design),
  `otelcol validate` in CI. **Left for Saravana:** pin the cluster images (`scripts/pin-images.py --resolve --write`),
  then [verify O4–O6](../upgrading.md#verify-telemetry-o4o6) and O7 live.
- **Done when:** the core image builds and passes CI without `licensed/`; the enterprise image loads an extension
  with a valid key and refuses it with an invalid one; O7's live validation passes (a log line's trace id matches
  the evidence manifest, Test connection reaches "Verified at destination" and names the backend hop when it fails,
  real request counts arrive for both packs in both modes, the live enforcement check passes, and no planted secret
  reaches telemetry).

**Phase D. First paid features (by 2026-12-14)**
- **Integration (2026-12-07):** #237 and #239 merged. Phase D reloads the factory scope after password sign-in.
- **Review (2026-12-02):** Factory scope, compliance evidence and the Insights smoke path were corrected in review.
- SSO (OIDC first, then SAML), audit export to a SIEM, evidence signed with the customer's KMS, the compliance
  report pack ("aligned with", never "compliant"; the first to slip to January).
  ✅ **SSO part 1, OIDC, merged 2026-11-27 (#221); built 2026-11-26 on `feat/sso-oidc`** (stacked on phase C's `feat/open-core-seam`;
  [ADR-0052](../adr/0052-single-sign-on.md), proposed): the auth service's own seam (`factory_auth/extensions.py`,
  point `sign_in`); `/auth/sso/{id}/start` and `/callback` in core (state bound to the browser, `AUTH_PUBLIC_URL`
  only, no takeover of a local account, disabled stays out, fixed error codes); the licensed OIDC provider (PKCE,
  nonce, discovery and JWKS over https without redirects, RS256/PS256/ES256 only, group and domain mapping);
  auth image targets `core` / `enterprise`; sign-in page buttons; SSO badge on Admin. **Left:** SAML, then SIEM
  delivery, customer KMS signing and the compliance pack; the live check with a real identity provider (Saravana).
  **Revised 2026-11-27 after the review:** accounts bound to the verified `(issuer, subject)` through an immutable
  `uid` (rename keeps the account; a reused name or a replaced issuer never inherits it); no API tokens for SSO
  accounts; `/auth/sso/` rate-limited per address in nginx and capped per address in auth; SSO stops when the
  licence lapses while running; log lines cleaned (CodeQL). **Second review:** a deleted account's name is retired
  for good (the engine grants steering by name), `= /auth/sso` matched exactly in nginx (the e2e CSP failure),
  the provider's registered id in the log (CodeQL). **Next, before one sign-in serves several factories:** the
  account `uid` through the gateway headers into the engine's ownership records.
  ✅ **Part 2, SIEM delivery and the account uid, merged (#223); built 2026-11-28 on `feat/siem-export`**
  ([ADR-0053](../adr/0053-siem-delivery.md), proposed): the audit file is the record and the queue; per destination a
  cursor and a forwarder thread ship the lines byte for byte to an HTTPS collector (NDJSON or Splunk HEC) or syslog
  over TLS (RFC 5424/5425), in order with capped retry backoff. HTTPS acknowledges acceptance and syslog reports
  best-effort sends. The licence is checked before every batch, with one process per destination.
  `agent-factory-siem verify` checks an export's chain and verifies completeness for an explicit sequence range;
  delivery state, counts and lag on Settings → Edition (`audit_sink.status()`, `GET /api/edition` `audit`). The uid:
  `X-Auth-Uid` from auth through nginx, honoured only with the proof; `Product.created_by_uid`,
  `Change.requested_by_uid`, risk holds and audit events. A UID-bound creator record requires a matching caller UID.
  **Left:** the live check with a real collector (Saravana); the owner's id (named by name); SAML, customer KMS
  signing and the compliance pack.
  ✅ **SSO part 2, SAML 2.0, merged (#227); built 2026-11-28 on `feat/sso-saml`** (ADR-0052 amendment, proposed): the licensed SAML
  service provider (`licensed/…/sso/saml.py`, id `saml`: SP-initiated HTTP-Redirect AuthnRequest, signatures checked
  by signxml at a fixed place with SHA-256 or stronger, one assertion per document, no DTD or comments, Audience,
  Recipient, Destination, InResponseTo, time with 120 s skew, a one-time assertion cache, `(issuer, NameID)` as the
  subject, transient NameIDs only with a subject attribute, group roles as for OIDC, metadata from a file or https);
  in core, a posted callback held against its state and bounced to a same-site GET, the SP metadata route
  `/auth/sso/{id}/metadata`, and nginx's one cross-site POST path. Review fixes: a posted callback is consumed
  only by the browser that started the sign-in, each audience restriction is checked on its own, and metadata
  expiry is honoured. **Left:** the live check with a real identity
  provider (Saravana); signed AuthnRequests, encrypted assertions and single logout when a customer needs them.
  ✅ **Customer KMS signing merged 2026-11-29 (#226); built 2026-11-28 on `feat/kms-signing`** ([ADR-0054](../adr/0054-customer-kms-signing.md),
  proposed; licence feature `kms`): the core and `scripts/verify-evidence.py` check ECDSA P-256 and RSA (SHA-2) SSHSIG
  besides ed25519; the licensed signer (`licensed/…/kms`) signs with a key in AWS KMS, Google Cloud KMS or Azure Key
  Vault / Managed HSM (SigV4 / OAuth over plain HTTPS, workload identity first, only a digest sent, every reply checked
  before use, key pinning, public halves cached so trust never needs the KMS, rotation through
  `AGENT_FACTORY_KMS_ALSO_TRUST`). Seals are signed before they are written: a signer that can't sign leaves the earlier
  seal untouched, shows "not sealed" with the reason and offers **Seal the evidence again**. Not built: PKCS#11 (an
  on-premises HSM). Review fixes: the whole evidence update is staged before publication and the returned
  signature is checked; shutdown lets a seal under way finish. **Left:** the live check with a real KMS key (Saravana).
  🟡 **The compliance pack built 2026-12-01 on `feat/phase-d-compliance-ui`** ([ADR-0056](../adr/0056-compliance-report-pack.md),
  proposed; built in December, decided by Saravana 2026-12-01, ISO/IEC 27001:2022 Annex A and SOC 2): `licensed/…/compliance`
  (facts from the sealed folder, 24 controls, "aligned with" only, HTML, JSON and CSV), registered at `report_pack`
  behind `licence.Live`; core `GET /api/report-packs` and `GET /api/changes/{id}/reports/{pack}` (the seal verified
  first, the pack reads a copy, nothing written into the evidence). **Left:** the live check on the enterprise image
  with a `compliance` licence (Saravana).
- **The factory UI, simple by default** (placed here by Saravana 2026-11-26; mockups first, the direction still his
  call): the design review in [plans/ui-redesign.md](plans/ui-redesign.md) (UI-01 to UI-60) and six web slices: the
  shell and a Simple / Advanced switch, home and New product, the product page, Insights, factory settings, the
  sign-in page and a public site (published in phase E). Three mocked-up directions to choose from (Quiet, Console,
  Guided; recommended in the review of #219: Guided for the first product, Quiet for daily work, Console-style detail
  on demand). The signature page is the product page: is it healthy, what changed, what next (health card with app
  and telemetry health apart, release and incident timeline). Core, not a paid feature. If the phase runs short,
  slices 1–3 first and 4–6 before the rehearsal. PR #225 checks authenticated reflow at 320 px, stack
  availability, health freshness, navigation with delayed responses and the new-product estimate cohort.
  **Direction decided by Saravana 2026-11-28: the recommended mix.** ✅ **Slices 1–3 merged (#225); built 2026-11-28 on
  `feat/ui-redesign-1`:** the shell (Work and Factory groups, one health dot from the engine, the practice banner,
  no `/auth/me` in local mode, the "Show engineering details" switch), Home (what waits first, filter chips, a guided
  empty start) with New product and Bring a repository on their own pages and the engine's estimate under Create,
  and the product page (one "What's next" from the engine, the health card with app and telemetry apart, the release
  and incident timeline, More menu). Engine: `overview.py`, `timeline.py`, `GET /api/products/{id}/overview`,
  `GET /api/estimate`, `HealthView.sign_in` / `summary`. Checks: `web/e2e/ui_redesign.py` in CI `e2e`. **Left:**
  the rehearsal with a seeded incident and a person; questions 2–6 of the plan are built on its proposed answers until
  Saravana says otherwise.
  🟡 **Slices 4–6, the factory scope and UI-24 built 2026-12-01 on `feat/phase-d-compliance-ui`**
  ([plans/ui-redesign.md](plans/ui-redesign.md), "Built: slices 4–6"): Insights against baselines, the admin-only
  Factory settings API and page, the workflow editor's tabs, the integrations summary, the sign-in page, the static
  site in `site/`, the server-decided factory scope with its two-factory test, and UI-24's remaining fields.
- **Acceptance against stand-ins, 2026-11-29 (`qa/acceptance`):** the paid features run unchanged, over TLS with checked
  certificates, against independent implementations: Keycloak 26.8.2 (OIDC and SAML, its own login page, discovery,
  JWKS, metadata and signatures), Vector 0.62.0 (HTTPS NDJSON, Splunk HEC and syslog/TLS collectors; every line byte for
  byte and `verify_export` over what they kept) and moto (AWS KMS: ECDSA P-256, RSA 2048/3072, checked by the core and by
  `ssh-keygen -Y verify`). `licensed/tests/standins/`, `scripts/standins.sh` (pinned by SHA-256), CI job `standins`
  (about 1 min). Found and fixed: SAML metadata refused by Keycloak (406: only the metadata media type was acceptable);
  Splunk HEC batches refused with indexer acknowledgement on (no `X-Splunk-Request-Channel`). Stand-in limits: moto
  lacks `MessageType: DIGEST` (the fixture adds what AWS does); no local stand-ins for Cloud KMS or Key Vault; HEC
  acceptance is "received" (polling Splunk's indexer acknowledgements is not built). Real vendors stay Saravana's
  live checks.
- **Done when (paid features):** each works on the enterprise image and is absent from core; safety features stay
  in core.
- **Done when (the UI, core; its own criterion, since the "absent from core" gate above doesn't apply to it):** every
  page fits a phone (390 px) in light and dark and reflows at 320 CSS px; no page in Simple uses engineering words
  (a test); one primary action per page from the engine; the admin-only Factory settings API passes its member-denial
  and secret-omission tests; every read is scoped to one factory by the server, and the two-factory test
  passes (a direct link into another factory is denied); and the operating-task rehearsal passes: a product owner opens a degraded product from
  Home, identifies the affected release and reaches the correct action or owner without help, in Simple, keyboard
  only, at 320 CSS px.

**Phase E. Release v0.1.0 (rehearsal by 2026-12-20, public by 2026-12-31)**
- **Review (2026-12-02):** The rehearsal runs the verified release images. The Helm preview refuses live mode until sidecar isolation is verified.
- 2026-12-02: built on `feat/phase-e-release-readiness`: Helm chart and [install doc](../install-helm.md), licence
  audit (`THIRD_PARTY.md`, CI check), DCO, SECURITY, CONTRIBUTING, CODE_OF_CONDUCT, README to the vision, the
  [SaaS design](plans/saas-design.md), the rehearsal script. Left for Saravana: name and trademark, the lawyer's
  review, the rehearsal from the public images, the v0.1.0 tag.
- Licence audit (the Claude Agent SDK and CLI terms, every bundled image, template and skill → `THIRD_PARTY.md`),
  name and trademark, DCO, SECURITY.md, CONTRIBUTING, CODE_OF_CONDUCT, install by compose and Helm, the README
  rewritten to [vision.md](vision.md).
- A release rehearsal: a fresh install from the public images takes one product through the whole journey, sealed
  and checked with the verifier. Then v0.1.0 tagged and signed. The SaaS design doc (design only).
- **Done when:** v0.1.0 is public and the rehearsal's bundle verifies.
- **Easy start and ARM (2026-12-29, asked for by Saravana, in review on `feat/easy-start-multi-arch`):** `make doctor`
  (what a machine has and lacks), `make start`, `make instance` (a second factory with its own name, data and ports);
  release images for Intel/AMD and ARM, built on real machines of each; CI `e2e-arm` runs the stack on ARM and a second
  factory beside the first. Also fixed: `make up-live` started practice mode (`.env` won over it), and the rehearsal
  would have taken over a factory on the same machine; and on Linux `make up` made a `.secrets` folder the factory's
  user could not open, so it stopped at start. **Left (Saravana):** a run on another Mac and on Intel/AMD.
  **Not covered:** the release's push, join and signing steps run for the first time at `v0.1.0-rc1`; `local-ingress`
  on a second factory; other vendors' keys (the compose file passes the model gateway only `ANTHROPIC_API_KEY`).

**After v0.1.0 (2027):** phase **T** is the stations-and-teams slices 1–6 (secret store; teams, rota, RACI and
modes; the provider framework with Snyk, SonarQube / SonarCloud and Grafana Cloud; station workspaces and discuss
mode; operability artifacts and the readiness veto; start anywhere and the design pack), with concurrent changes.
Phase **I** (improvement loop) starts after slice 2, alongside slice 3, once teams and the G0 baselines exist. The
first external pilot is a **UK or EU scale-up** through consulting, on the **full package** (decided 2026-11-21).

## ⏸ After J5
Two named phases follow the journey (decided 2026-10-31). Their place is set (2026-11-21): after the v0.1.0 release,
T as the stations-and-teams slices 1–6 and I from slice 2 ("Next, in order" above).

**First open-source release, v0.1.0, public by 2026-12-31 (decided by Saravana 2026-11-21):** phases A–E in
"Next, in order", ahead of the stations-and-teams slices 1–6 below. It covers the signed evidence and verifier, the security
groups that slipped (the highs are closed), one repo with an Apache-2.0 core and a licensed folder (split proposed), the first paid features (SSO, SIEM
export, customer KMS signing, compliance pack), the release blockers and the SaaS design (design only). Week by week:
[plans/open-source-release.md](plans/open-source-release.md); goals in [vision.md](vision.md).

**Stations as team members, owned by teams (direction and order decided by Saravana 2026-11-21):**
[plans/stations-and-teams.md](plans/stations-and-teams.md). Stations hand off through typed, versioned artifacts
and structured requests in the ledger; production is watched externally first (the factory responds and keeps the
record); first integrations Snyk (secure), SonarQube / SonarCloud (verify), Grafana Cloud (operate). Order:
0 incident response slice (phase A; the J4/J5 live run ✅ 2026-11-21) → 1 secret store → 2 teams, rota, RACI and modes on every station
(T's ownership part) → 3 provider framework and the three integrations → 4 station workspaces and discuss mode →
5 operability artifacts and the readiness veto → 6 start anywhere, station-as-a-service and the design pack.
Slice 0's three decisions are recorded in that page (2026-11-21).

**T. Team delivery:** ownership, review responsibilities, concurrent work.
- Composable-SDLC step 2 (human modes, owners, separation of duty) and step 3 (start anywhere).
- Team permissions per product: members, reviewers and approvers by role; approval responsibilities recorded
  in the evidence; traceable handoffs between people and stations.
- Concurrent changes on one product and several products at once (needs J4's durable runs), with a merge rule
  when two changes touch the same files.
- Discuss mode at other person-owned stations (spec review, risk approval, assessment triage).
- **Done when (draft):** two people deliver two concurrent changes on one product, each reviewed and approved by
  someone other than its requester, with the handoffs in the evidence.

**I. Improvement loop:** real outcomes decide which workflow changes are adopted.
- A workflow, skill or model change runs on the representative product set (backlog) against the current
  version, and is adopted only if outcomes hold or improve (principle 3 applied to the factory's own workflows).
- Production outcomes feed back: incidents, rollbacks, escaped defects and user feedback per product, as trends
  on Outcomes.
- **Skill usage and upkeep** (planned 2026-10-21, ~3.5 days): usage roll-up per skill × role; drop/archive
  suggestions into the workflow draft (archived = hidden, kept for pinned versions, restorable); try-without
  evaluations for preloaded skills; skill gap report from the retro. The roll-up page alone (~1 day) can come
  earlier if it's wanted.
- **Done when (draft):** a workflow change is rejected by the evaluation on outcomes, and another is adopted
  with its before/after recorded.

**Other deferred work:**
- **The rest of ADR-0044:** rate limits, caching, flags, UI shell module; chart modules (HPA, PDB); UI review
  blocking delivery once the rubric is calibrated; FastAPI modules (products built before nextjs-web 1.3.0
  keep Level 3 until an upkeep change adopts modules).
- **Packs:** `react-spa` (built modular, with generated-app resilience: timeouts, retries on idempotent calls,
  graceful shutdown, reliability signals); per-pack evaluation gating; full-stack Next.js + FastAPI; static
  site, agent service, worker / data pipeline.
- **Control plane integrations beyond GitHub** (Jira, Slack, Argo CD, Grafana, …): after the journey proves one.
- Secret store (ADR-0038, [plans/secret-store.md](plans/secret-store.md)), then gated promotion (ADR-0039 Q2
  still open); cluster-target live check on `local-ingress`.
- 1d lane rebase from the standard; GitHub App; GitHub Issues intake; release hygiene; Settings → Packs page.

## ✅ Done (merged to main)
1. Workflows, lane builder, skills imported from GitHub and pinned.
2. Phases 1–2: pluggable delivery providers; secret references with redaction and audit.
3. Sign-in service, admin UI, API tokens; new UI with themes and ⌘K.
4. Agent sandbox with egress allowlist; Level 3 app template and readiness station; SBOM and provenance; threat model.
5. Readiness checks and preflight; archive; 20 app ports; OpenSSF Scorecard and Dependabot.
6. Upgrade safety: CI tests shipped images; full-stack dry-run smoke test; `make backup` / `restore` / `upgrade`.
7. Spec-driven development (ADR-0017).
8. Least privilege (ADR-0018); SQLite reads under the lock.
9. Outcomes page (ADR-0019).
10. Spec review station (ADR-0020).
11. Learning from runs (ADR-0021).
12. Agent observability (ADR-0022).
13. Access rules for every mutating action.
14. Evidence manifest (ADR-0023).
15. Quality pillars (ADR-0024).
16. Evaluation harness (ADR-0025).
17. Host sleep shown as "Host asleep".
18. Intake hardening.
19. Evaluation start fix.
20. Phase 5a cluster target (ADR-0026): `oci` + `helm` providers (live check still pending, deferred).
21. Composable SDLC 1a, 1b-1, 1b-2, 1b-3a lanes, 1b-3b phase registry and capability boundaries (ADR-0037, ADR-0039).
22. Assessment rollup; scanners read the whole report; activity log; product work ledger (ADR-0040); quiet checks.
23. 1c builder: phase board with station drawer, presets per lane, Full package restores the standard, evaluation gate only on new-build lanes.
24. ADR-0041 stack packs: the ADR; step 1 pack foundation with FastAPI extracted; step 2 stack cards and "switch to <pack>"; step 3 `nextjs-web` with `a11y`, and the engine reading health, e2e, tag rule, egress and toolchain from packs (`340acc1`).
25. Next.js image scan scope (patch 0038, `891c180`): distroless runtime image (nextjs-web 1.0.1); scanners read only committed files; change-risk holds scanner exclusions; CI builds and scans the template images.
26. Dependabot bumps of 2026-10-18 in one change (`a36316a`).
27. Image findings as evidence, routed by type (patch 0039, ADR-0042, `f527a40`).
28. Time budget per run restarts when a person approves, answers or resumes (`fix/wall-clock`, `4b320d2`).
29. Team repos: stack packs detected per folder, as guidance and advisory signals (patch 0040, ADR-0041 §5, `bb83015`).
30. First live Next.js product, Guestbook (2026-10-20; `guestbook-2`, nextjs-web 1.0.1, Level 3, 8/8 requirements verified live, $3.45; not pushed: no `GITHUB_TOKEN`). It showed: virtual keys expiring mid-call and routed as code failures; e2e fixes needing a full build → deploy loop; a base-image CVE needing two resumes; 16 harmless reviewer denials; scanners silently reading the worktree; and **product quality below the bar** (plain UI, no auth, no modules).
31. ADR-0043 PR 1, failure classes (patch 0042, `9604e60`): every failure is `work`, `infra` or `decision`; infra retried in place with backoff, jitter and a cap (3 retries ≤ ~7 min), never sent to the developer or counted in budgets; an expired key renewed by an immediate retry; a 45-min limit per agent call and a 15-min stall check; the time budget enforced inside a station; decision holds name the action (`accept_risk`); loud scanner fallback; the observe-only guardrail allows harmless read commands; infra retries on Outcomes; scans no longer skip a large repo's first files.
32. ADR-0043 PR 2, e2e before deploy (`936bfca`, `d161b28`).
33. J1 first live run, "Book keeping" (2026-10-22), its four factory fixes (`d161b28`, `661badc`, `d547252`, `dcf8c71`), and the product summary: spend by phase, iteration summary (patch 0048, `40c8e8e`).
34. ADR-0044 PR 1 decision sheet (0049, `ce49828`), PR 1b align with the architect (0050, `eb60339`, `d5df28b`), PR 2 modules and sign-in (`a827cd4`, nextjs-web 1.3.0).
35. Approved base images (ADR-0045, `66054c0`, `4fc2c6f`, `65efb2d`; nextjs-web 1.3.1); live e2e through the egress proxy (`9564283`, 1.3.2).
36. ADR-0044 PR 3, look and feel plus factory UI usability: "Needs you", collapsible panels, event levels, phone width, the name Agent Software Factory (`8a94f8b`, `69d9fe3`, `008a09d`, `c5ec9b0`; nextjs-web 1.4.0).
37. Planning in the repo (`0794b67`): `docs/planning/`, one copy, drift checked in CI; the chat project keeps only a pointer.
38. No-progress stop and e2e target probe (ADR-0043 follow-up, `9888491`).
39. Journey acceptance test, J1 steps (`engine/tests/test_journey.py`, `fd81b9c`).
40. Scanner images pinned by version and digest: Trivy 0.76.0, syft v1.54.1 (`5d2c42a`, `823d72b`).
41. A person's design decisions survive autonomous iterations (`9013b79`, found on Book lending).
42. J2 slice 1: suggested features in the ledger, the next-iteration groups and the change-kind rule (`3a92577`, pure).
43. The environment check: a failed command is checked against what it depended on (host sleep, disk, sandbox, the delivery environment's integrations) before it goes to the developer (`6438826`, `d3fec2b`).
44. J2 slice 2: next features suggested at each delivery by the architect and the designer, vetted and folded into the work ledger (`94ec787`, `b6538a6`).
45. J2 slice 3: the engine picks the change kind from the ticked items; `GET /api/products/{id}/next-iteration` (`f21ebdb`).
46. J2 slices 4 and 5: the "Next iteration" card, and one flow to start an iteration (`4c19e26`, `61096f5`).

## 🔄 In review
- `security/envelope-encryption` (2026-12-07, asked for by Saravana 2026-12-07): [ADR-0058](../adr/0058-envelope-encryption.md)
  (proposed) and the [cryptography standard](../security/cryptography-standard.md). Envelope encryption (`envelope.py`:
  AES-256-GCM DEK per value, scope required and bound into the tags, one KEK per factory, local or OpenBao/Vault
  transit, rotation and rewrap), an offline post-quantum recovery key (`recovery.py`: X25519 + ML-KEM-768),
  `agent-factory keys`, scrypt at OWASP cost with stored parameters (S-14 in part), crypto and encoding rules for
  generated products in the `security-pillar` skill. Tests: `engine/tests/test_envelope.py`, `auth/tests/test_auth.py`.
- `feat/multi-model-routing` (2026-12-02, asked for by Saravana 2026-12-02; outside phases A–E, its place before
  v0.1.0 is his call): [ADR-0059](../adr/0059-multi-model-routing.md) (proposed), more than one model. Off by default;
  failover chains per tier for failures that lie with the model, station pins, second opinions on the code review
  (merged and judged by the engine), and an admin switch at runtime (Integrations page, `PUT /api/model-routing`).
  Same branch, 2026-12-02 (asked for by Saravana): [ADR-0060](../adr/0060-cost-by-model-and-vendor.md) (proposed),
  cost by model and vendor: a price book (config rates, the gateway's LiteLLM prices, Anthropic's dated list), every
  call priced by the model that ran it, and a what-if estimate per model mix on the Models card.
  **Left:** a live run with a real failover (a spent Opus window falling to Sonnet) and a non-Claude second opinion
  through the gateway, and checking the gateway's prices arrive (Saravana).
- `feat/j2-rollback` (2026-11-01): ADR-0046 (proposed) and J2 rollback slice 1, the last healthy release and rollback.

## 🗂 Backlog
- **Factory continuity, later** (issue #236, ADR-0057 §6, designed not built): a warm SaaS standby (a second factory
  reading the mirror and the backup stream, promoted by a person, never two writers) and recovery to a second cloud
  (backups and the mirror replicated to another provider). Placement is Saravana's call.
- **Encryption at rest, next slices (ADR-0058, proposed 2026-12-07; placement is Saravana's call):** seal holdout
  scenarios and admin-made repository source settings with `envelope.encrypt` (one-time re-seal of old plaintext); a
  `key_encryption` point in core, then a customer-KMS KEK in `licensed/` beside ADR-0054; ML-DSA-65 signatures beside
  Ed25519 for evidence and licences before 2030 (NIST IR 8547); age's post-quantum recipient for backups; the
  two-tenant test before self-service SaaS (ADR-0051 §9).
- **The factory beside a company's estate** (added 2026-11-27, research only, kept for reference): environments
  (dev/test/stage/prod with different tools each), short-lived minted credentials, stations owned by teams or an
  accountable person, product visibility by team, audit and encryption, and the factory never a single point of failure,
  compared with Argo CD, Flux, Kargo, Humanitec, Harness, Spacelift, Backstage, Port and GitHub/GitLab environments, in
  [plans/enterprise-integration.md](plans/enterprise-integration.md). Proposes cheap commitments before v0.1.0 (three
  ADRs, three AGENTS.md invariants, audit fields in O1, a factory-off check in the rehearsal), phase T slices 1–2
  widened, and two new phases after it (P environments and promotion, R continuity and runners). **Placement and the
  eight decisions are Saravana's call.**
- **Stack packs breadth** (added 2026-11-27, discussion of 2026-11-26, kept for reference): packs stay as the proof
  layer; three tiers (certified, factory-drafted with a person publishing, best effort for team repos), a pack
  authoring guide and `pack check` as the open-source lever, in [plans/stack-packs-breadth.md](plans/stack-packs-breadth.md).
  **Which stacks and when are Saravana's call.**
- **User experience and journeys** (added 2026-11-22, review only, nothing run; revised after the PR #192 review):
  six people walked step by step through main `70d3282` (open-source adopter, engineering leader, product owner,
  station teams, business owner / executive, CISO), each finding labelled observed, code-confirmed or inferred, in
  [plans/user-journeys.md](plans/user-journeys.md). Biggest gaps: nothing tells a person when the factory needs
  them, saved settings that aren't what runs, one person standing in for every team (no read-only role), ADR-0048's
  residual risks unaccepted, no data-flow statement, and a README and licence that don't yet match the vision.
  Proposed fixes sit inside phases A–E; the notifier comes in two steps (in-app first, outbound only after the
  secret store, under the integration rules). **Placement is Saravana's call** (five questions at the end of the page).
  The screens these journeys share (home, create form, product page, sign-in) are redesigned in phase D
  ([plans/ui-redesign.md](plans/ui-redesign.md)), which takes A6, A7, C1, C2, C5, C7 and E3 into its slices.
- **Security assessment 2026-11-15** (added 2026-11-15; code review and scanners on main `43b36d3`, nothing run
  live): 18 findings, 4 high, in [../security/assessment-2026-11-15.md](../security/assessment-2026-11-15.md),
  each with evidence, a fix and a size. The main class: agent-written code also runs outside the sandbox
  (`docker build`, the image start check, app pods), on a network with open internet and a route to the
  engine, which trusts `X-Auth-*` from any caller. **Placement: the first group decided by Saravana
  2026-11-16 (now, before J4: see "Next, in order"); the other groups are still the proposal:**
  - **Now, before J4 (~3.5 days), "close the paths around the sandbox":** S-01 the engine proves
    a request came from the gateway; S-02 builds, the start check and app pods get no open network and no
    route to the engine; S-04 the factory's session cookie never reaches generated apps on `localhost`; and
    S-03's refusal (a shared instance won't start with the subscription token in sandboxes).
  - **Decided by Saravana 2026-11-19:** the two groups below ("Inside J3" and "Before J4", ~4 days) slipped
    past J3 and J4's build; they come **after the J4/J5 live run**, before phase T. Dependabot updates open
    then are rolled up after the run too, not under a live acceptance run.
  - **Inside J3 (~1.5 days):** S-11 external text marked as untrusted in every prompt (the item under
    "Security and models" below, widened to team repo contents, PR comments and CI logs); S-06's
    short-lived GitHub App tokens.
  - **Before J4, with "Upgradable selections" (~2.5 days):** S-05 Pod Security `restricted` on app
    namespaces (🟡 in review 2026-11-24 on `security/s05-pod-security`, built in parallel with #199 and #200; in
    Saravana's order of 2026-11-24 it comes after phase B, so its merge is his call; status under S-05 in the
    assessment); S-07 images built from the lockfile, checksummed downloads, digests; S-08 security gates in
    the factory's own CI (with "Actions pinned to SHAs" below); S-10 gateway headers and rate limits; the
    `opentelemetry-api` bump to 1.45.2 in both lockfiles.
  - **With auth and roles for shared instances (after J5):** S-03's auth-injecting proxy, S-09 token expiry
    and scope, S-12 to S-15, S-17, and the rest of S-06 with the secret store (ADR-0038).
  - **Any time:** S-16, S-18.
- **Live-test usability findings** (added 2026-11-03, a separate task from the four-run live campaign, which
  hasn't started): 14 findings from the Expense claims delivery and campaign set-up, in
  [plans/live-test-usability.md](plans/live-test-usability.md), with proposed slices. Three are High and block
  a clean campaign set-up: a new product can't get a dedicated lane before its first change starts (UX-01), an
  engine upgrade keeps an old published lane without Promote (UX-02), and the upgrade's CLI check can pass while
  the server reports the sandbox failed (UX-03). Ordering, and UX-01/UX-02 during the freeze, are Saravana's call.
  **Updated 2026-11-04** after the campaign: 22 findings plus 5 latent ones from the code. The biggest class is
  decisions made on truncated command output (UX-17, UX-20 fixed in #147, #148; still live in the team-repo
  check scope and the design guard). Before another blue/green run: promote must fail closed when production
  already runs two colours (L-3). **Decided 2026-11-04 (Saravana):** L-3, the truncation class (with UX-16),
  the waiting/budget minimum (UX-15, UX-18, UX-19, L-5), UX-04 and UX-02 by hand moved to "Now" under
  "Next, in order". Still here, after J2: UX-01, UX-03, UX-05 to UX-10's eligible time, UX-12, UX-14, UX-21,
  L-4 (the full waiting-state model), and UX-11 to watch.
- **Blue/green follow-ups** (added 2026-11-01, slice 4): a migration tool in the packs with expand/contract
  steps the schema guard understands (today it reads `create table` SQL and SQLAlchemy models); an upkeep change that brings an existing product's
  chart up to its pack's version (Kudos board and Book lending predate colours); a "switch back" button needs
  a person-facing control, so it waits for the freeze to lift.
- **Readiness outcomes** (added 2026-10-31, from the capability review: discovery, design, engineering,
  delivery, operations, team collaboration, continuous improvement). Items the J-milestones don't already carry:
  - **Representative product set:** 3–5 product shapes (CRUD with sign-in, public read-only site, admin
    workflow with roles, data-heavy list and search, an agent service once its pack exists) as evaluation
    cases with hidden scenarios and visual checks; repeated runs per case. Feeds J1's second product and phase I.
  - **Visual standards enforced, not reported:** UI review blocking once calibrated against the product set
    (the rubric already scores; today it only reports); tap targets and sideways scroll at 390 px measured in
    the pack's e2e (tap targets in 1.5.1; sideways scroll in 1.5.2, Now item 4, in review). Still open: the
    UI review blocking, and cut-off content inside a box that hides its overflow (left to the UI review).
  - **Database migrations as a signal:** a schema change ships a forward migration, tested against the last
    release's data, and a rollback path; a release with an unmigrated schema change fails Level 3.
  - **Performance budget:** the pack declares a latency target for key routes; a short load smoke test in
    acceptance records p95 in the evidence (measured, not asserted by an agent).
  - **Staged releases:** canary on the cluster target, promoted on health, before production tier is claimed
    (with gated promotion, ADR-0039 Q2). Blue/green moved into J2 (ADR-0046 slice 4, decided 2026-11-01).
  - **Interruption recovery beyond host sleep:** a killed agent call, a lost sandbox and a cluster restart each
    resume or hold with a cause, tested (the environment check covers host sleep and disk today).
  - **Defect trends on Outcomes:** escaped defects (a fix change that follows a delivery), rollbacks and
    incidents per product and per pack version, so quality is a trend and not one run.
- 🔄 **Template 1.4.1, phone-ready controls in every look** (found on Kudos board, 2026-10-29; building as
  nextjs-web 1.5.1, see J1 "Done when"): the *neutral-compact*
  look scales spacing by 0.75 and the root font to 14 px, so the template's `min-h-11` renders ~29 px. Recipe
  proven by Kudos board iteration 2: a `phone` custom variant in px (`@media (width < 640px)`) with
  `phone:min-h-[44px]` in the base Button, Input, Select and Textarea, the shell's nav links, the dialog close and
  the toast close (also `min-w`); plus an e2e check that measures tap targets at 390 px in every look, so it fails
  the build instead of being reported. Then a short new-product run proves new products start phone-ready.
- **Phone header** (Kudos board iteration 2): ~110 px, two rows, no signed-in email. In the template's shell, or as
  the product's first J2 suggested feature.
- **Upgradable selections** (decided 2026-10-18: every choice the factory makes is versioned data with an owner, a scan and an upgrade path):
  - one inventory of every pinned choice: pack base images, Node/Python/Playwright in the sandbox, scanner images (Trivy and syft pinned by version and digest in J1; Semgrep, OSV-Scanner and Snyk still on moving tags), Actions, models;
  - pin by digest; Dependabot/Renovate opens the upgrade PR; the evaluation harness gates it before it serves products;
  - template images scanned weekly in CI (blocking on the scheduled run) (live product rescans are in J4);
  - pack upgrades reach existing products: a new pack version offers each product an upkeep change bringing its Dockerfile, chart and CI up to the pack.
- **Per-pack evaluation:** `eval_blueprint` per case's pack, so pack cases run in the harness (today they always build with the first blueprint).
- `make preview` for `fastapi-service` (preview e2e is Next.js only; FastAPI's comes with its next minor version).
- Per-station cost for priced providers (Snyk, cloud runners) once one is in use; spend is model-only today.
- Image findings follow-ups (ADR-0042): require an expiry when accepting an image risk; show the image findings on the change page next to the SBOM.
- Rename lanes "existing repo" → **Team repo** (or Connected repo) and the factory side → **Factory product**. (The "Existing repo" switch on the Products page create card is easy to miss: make it a clear second option.)
- Assessment: top recommendations with "Make this change".
- Skill studio: create and edit skills by chat, test-run, versions; retro skill diffs with evaluated acceptance (master plan §3D).
- Re-enable the evaluation gate on the New product lane.
- Factory map page.
- Product creation form: provided entry artifacts.
- Builder scope bar (phase rail behind "Custom scope") and tidy-up (drop built-in template dropdown, GitHub import as a link, mark unused agents).
- Evaluation: repeated runs per case; side-by-side models; scheduled re-evaluation for drift.
- Hidden-scenario verifier for web apps with a browser (today it uses curl; the pack's Playwright suite covers the browser side). Kudos board iteration 2 (2026-10-29): it judged a phone layout from the CSS, estimating widths, because it had no browser.
- Security and models:
  - OpenTelemetry GenAI export: now part of [plans/telemetry-standards.md](plans/telemetry-standards.md), in v0.1.0
    phase C (decided 2026-11-26);
  - model profiles and fallback;
  - Actions pinned to SHAs.
- Execution: parallel tasks; staged rollouts.
- Code quality: split `actions.py` (1,875 lines), `stations.py` (1,973) and `pipeline.py` (1,136); a good moment is when J-milestones touch them.

## 🧹 Housekeeping
- The ruleset on main requires `engine`, `auth`, `web`, `golden-path`, `images` and `e2e`.
- Agents push feature branches and open PRs from the cloud workspace; Saravana reviews and merges (decided 2026-11-01). Agents never push to main, merge, or force-push a branch under review.
- The agent's shell on the Mac has no network (checked again 2026-10-28: GitHub, PyPI, npm and Docker Hub refused by its proxy): agents clone the public repo in the cloud and check it matches his local `main`; work goes back as a pushed branch and PR (a bundle only when pushing isn't possible). Commands that need the network (`git fetch`, `docker buildx imagetools inspect`) run in Saravana's own terminal.
- In an agent's cloud workspace, run the CLI with `AGENT_FACTORY_ALLOW_ROOT=1`.

### J3 live evidence follow-up — 2026-11-15
Core journey passed on sample-app PRs #8/#9. PR #10 proved automatic once-only feedback and CI-first serialization (iterations 15–18, all merged outcomes). Token permission-loss hold/Resume, inline reply threading, question-only answers, decline and own-reply filtering passed on PR #9. Outside-team exclusion proved before collaborator promotion; UI permission label added in `fix/j3-live-controls`. UI controls for shipped Handover lane repaired; Docker web build passed and local UI activated. Original manual lane policies restored as v4 after v3 trial. Final outside-account retest passed on PR #11: read access displayed, outside the team, no answer action or continuation. All 11 live cases completed (token recovery exercised on answer-only replies). See handoff for source-change validation status.
