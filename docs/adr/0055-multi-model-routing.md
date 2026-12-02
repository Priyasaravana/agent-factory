# ADR-0055: More than one model: failover chains, station pins and second opinions

**Status:** proposed · 2026-12-02 (asked for by Saravana 2026-12-02: "multiple models in the factory workflow to avoid
a single point of failure, and different models engaged for a better outcome, with a control switch to turn it on and
off and choose the models"). Number taken after ADR-0054; it may need a bump if another branch takes 0055 first.

## Context
Every agent call gets one model: its spec's tier (`judgment`, `default`, `fast`) resolved through `models:`
(ADR-0005). That model is a single point of failure. When its provider is overloaded (529), rate limits (429),
refuses the key, or a usage window is spent, ADR-0043 retries the same model with backoff, then holds the change, or
pauses it until the limit resets (`paused_limits`). On one subscription a spent weekly Opus window can stop the
factory for days while Sonnet is free.

One model is also a single point of judgement. The code review (ADR-0020) is one model's report; a defect that
model doesn't see reaches the customer. Different models make different mistakes, and a second reviewer is the
oldest way to catch the first one's.

Clients will bring other models (2026-11): the model gateway (ADR-0036, LiteLLM) already reaches any provider by
name, so the agent CLI can call a non-Claude model through it. What was missing is a way to use more than one.

## Decision
1. **One switch, off by default.** `model_routing:` in the config; `enabled: false` keeps today's behaviour exactly
   (one model per tier, `chain_for` returns `[models.<tier>]`, nothing fails over, no second opinion). Every other
   setting waits for the master switch.
2. **Failover chains per tier.** `chains: {tier: [model, …]}` in order of preference; the tier's own model leads
   unless the chain names it. A call that fails for a reason that lies with the **model** moves at once to the next
   model in its chain: `model_overloaded`, `rate_limited`, `auth_failed` (ADR-0043 rules) and a usage-limit refusal
   (`rate_limited` from the CLI). It does not wait or count as an infra retry. Nothing else fails over:
   - a **work** failure (the agent's own output) stays the agent's: another model would only hide it;
   - the gateway being down, the network, the sandbox: every model is behind the same ones;
   - a **budget** (`call_budget`, `model_budget`) is a person's decision (UX-15).
   `failover` has its own switch, `max_failovers` (0–5, default 2) bounds the chain. When the chain is used up the
   ADR-0043 path takes over unchanged (retry with backoff, hold, or pause). Each failover is a `decision` event
   (`model_failover`: from, to, rule, cause, chain), and each attempt is its own agent-call record with its model.
3. **Station pins.** `stations: {station id: tier or model}` replaces a station's spec tier, e.g. the developer on
   the judgment tier or a coding model, without editing the workflow. A pinned model that heads a chain keeps that
   chain's fallbacks.
4. **Second opinions on judging stations.** `second_opinion: {enabled, stations, models, mode}`. After the primary's
   complete review, each other model reviews the same change with the same prompt. The **engine** merges the reports
   (`model_routing.merge_reviews`, pure) and judges the merge with the unchanged `review.judge` (ADR-0020: the agent
   reports, deterministic code decides):
   - the primary's requirement list decides what is reviewed; each requirement takes the strictest status any model
     gave it (missing > partial > implemented), and `where` names the model;
   - findings are the union, deduplicated on (severity, message, file), each tagged with its models;
   - `strict` (default): any model's blocker blocks; `advisory`: the others' blockers are kept as minor.
   A second opinion only adds. One that can't be had (an error, a limit, an incomplete report) is recorded and left
   out; the primary's review stands. A budget stop is still a stop. `review.json` keeps every model's report and
   judgement under `second_opinions`. Only `code-review` can merge today; other judging stations need their own merge
   rule first, and the validation refuses them until then.
5. **An admin changes it at runtime.** `GET /api/model-routing` (everyone) shows what is in force, where it came from
   (config or an admin, who, when), the chain each tier and pinned station uses now, and any problems.
   `PUT /api/model-routing` (admin only: `identity.requires_admin`) flips the switches, sets chains, pins and second
   opinions; a field left out keeps its value; `reset` goes back to the config. The override is one row in the state
   DB (`meta.model_routing`), read at every agent call, so it applies from the next call, with no restart. A damaged
   row counts as none (back to the reviewed config). The Integrations page has the card.
6. **Refused when it can't run** (`model_routing.errors`, pure, at config load and on every PUT):
   - a non-Claude model without `model_gateway.provider: litellm` (only the gateway reaches it);
   - a model outside `model_gateway.allowed_models` (its virtual key would refuse it; `gpt-*` patterns allowed);
   - the judgment chain falling back to the fast tier's model, or a judging station pinned to it (`workflow`'s rule
     that judges never run on `fast`, ADR-0005);
   - second opinions on with no models, or on a station whose reports can't be merged; an unknown tier.
7. **The gateway seam is unchanged.** Each attempt opens its own gateway session (a virtual key scoped to that
   attempt's model, ADR-0036) and closes it; the sandbox never gets a credential the session withholds. A non-Claude
   model is a `model_list` entry in `images/model-gateway/config.yaml`.

## Consequences
- A provider outage or a spent window on one model no longer stops a change when another model is configured; the
  event log says which model did what. Cost may rise: a failover can land on a pricier model, and a second opinion
  is one more review call per iteration (bounded by the change budget and the call cap).
- A stricter merged review can send a change back more often. The no-progress stop (ADR-0043) still ends a loop on
  the same failure, and `advisory` is there for a team that wants the extra eyes without the extra loops.
- Engine-owned agents outside stations (retro, suggestions) keep one model for now.
- Not built: weighted or cost-aware routing, health-based ordering (skip a model known to be down), voting among
  three or more for other stations, and evaluation of model mixes with the harness (ADR-0025). Each can come behind
  the same `chain_for` / `merge_reviews` seam.

## Best practices
Mapped to [practices.md](../practices.md).

| Practice | How this decision meets it |
|---|---|
| §7 Reliability: no single point of failure | A model or provider failing hands the call to the next in a bounded chain at once; ADR-0043's retry, hold and pause stay the fallback. |
| §7 Reliability: fail safe | Off by default; refused when it can't run; a damaged override falls back to the reviewed config; a missing second opinion never fails a change. |
| §5 Agent engineering: deterministic decisions | Failover is decided by ADR-0043's rule table; the merged review is judged by the same pure `review.judge`. |
| §7 Security: least privilege | Changing routing is admin-only; each attempt gets its own virtual key scoped to its model (ADR-0036). |
| §7 Cost | Bounded failovers, budgets never fail over, judges never fall to the fast tier; each call records its model and cost. |
| Compliance & evidence | Every failover is a decision event; every model's review is kept in the sealed `review.json`; the override records who changed it and when. |
