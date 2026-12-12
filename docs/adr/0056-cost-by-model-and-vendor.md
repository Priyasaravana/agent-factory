# ADR-0056: Cost by model and vendor: a price book, every call priced from it, and estimates

**Status:** proposed · 2026-12-02 (asked for by Saravana 2026-12-02: "good cost estimation based on the model and
vendor: if I use Gemini it should pick the cost model accordingly"). Follows ADR-0055 (more than one model) on the
same branch. Number taken after ADR-0055; it may need a bump if another branch takes 0056 first.

## Context
A change's cost had two meters (L-5): the agent CLI's own price of each call, and with the model gateway (ADR-0036)
the gateway's. The CLI only knows Claude's prices. Once ADR-0055 lets a station run on Gemini, GPT, DeepSeek or a
local model through the gateway, the CLI's figure for that call is wrong (priced as if it were Claude, or not at
all). The gateway's meter is right but exists only in `litellm` mode, and neither could say *in advance* what a
product would cost on a different mix of models. The estimate under Create is the mean of what recent products cost,
so it can't answer "what if the developer ran on Gemini?".

## Decision
1. **A price book** (`pricing.py`, pure), USD per million tokens of each kind (input, output, cache read, cache
   write), assembled in order, the first that knows a model winning:
   1. `model_prices:` in the config: the install's own rates (a negotiated discount, a vendor the gateway doesn't
      price, a local model at 0);
   2. the **gateway's prices**: LiteLLM's maintained cost map for every model in its `model_list`, read from
      `GET /model/info` at the gateway check (best effort: a failure keeps the last prices) and kept in the state DB
      (`meta.model_prices_gateway`) with its date. This is what makes Gemini priced as Gemini without anyone typing
      Gemini's price;
   3. the **shipped list**: Anthropic's list prices from the official pricing page, dated (`SHIPPED_AS_OF`), with
      Claude Code's aliases (`opus`, `sonnet`, `haiku`) mapped to the models they resolve to on that date. Updated
      with its test (`test_the_shipped_book_is_anthropics_list_prices`). Only Anthropic is shipped: other vendors'
      prices move too fast to ship, and they are only reachable through the gateway, which prices them.
   Names are normalised (`anthropic/` prefix, a dated suffix, `5.5` → `5-5`, `[1m]`). No other vendor table is
   shipped on purpose.
2. **Every call is priced by the model that ran it.** After each agent call the station prices the call's per-model
   token usage from the book (`price_call`), so the change's first meter is now **the factory's** meter, not the
   CLI's. A model the book doesn't know keeps the CLI's figure **for that model** and is listed as unpriced: never a
   silent 0, never another model's price. The call record keeps the CLI's figure beside it (`pricing.cli_usd`) and
   the spec's tier (`tier`), so meters can still be reconciled (L-5) and calls re-priced later. Budgets are
   unchanged: the change budget still counts the higher of the factory's and the gateway's meter per call.
3. **An estimate per model mix.** `GET /api/cost-estimate` (the routing in force) and `POST /api/cost-estimate` (a
   proposed routing, nothing saved; a member action) take the tokens the window's delivered new products used,
   station by station (the same cohort as the estimate under Create, `overview.delivered_new`), and price each
   station's mean tokens on the model ADR-0055's `chain_for` would give it now; second opinions add the review's
   tokens once per extra model; failover isn't priced (it runs only when the primary can't). The answer lists
   every model in play with its price and where the price came from, the recorded cost of the same products for
   comparison, and says when a model has no price (incomplete). Other vendors' tokenizers count a little
   differently, so a cross-vendor figure is labelled ±20%. With no recorded usage it says so instead of guessing.
4. **On the Models card**, under the routing settings: the cost per new product with the settings on screen (live,
   as they are edited), "cheaper/dearer than now", and the price table (model, vendor, input, output, cache read,
   source and date).

## Consequences
- A change built partly on Gemini is charged Gemini's price; Outcomes, product spend, budgets and the event log all
  read the corrected figure. Labels that said "agent CLI" now say "factory".
- The first live estimate shows something the old mean could not: cache-heavy coding agents depend on cache-read
  prices, which differ far more between vendors than input prices. In the dry-run check with realistic token
  shapes, moving the developer from Sonnet 5.5 to Gemini 2.5 Pro made a product dearer, not cheaper.
- Not priced: Haiku 5.5's higher rate for prompts over 100,000 tokens (a call reports its turns together, so the
  per-request threshold can't be seen; the base rate is used), fast mode, batch, data-residency multipliers, and
  1-hour cache writes. Engine-owned agents (retro, suggestions) are priced the same way only if they report usage.
- Not built: a currency other than USD, per-product budgets in estimates, forecasting from fewer than one delivery.

## Best practices
Mapped to [practices.md](../practices.md).

| Practice | How this decision meets it |
|---|---|
| §7 Cost: unit cost | Cost per delivered product priced per model and vendor; a what-if before switching models; each call records its price, the CLI's figure and its tier. |
| §7 Cost: no silent gaps | An unknown model is flagged as unpriced, in each call and in every estimate; never priced as another model. |
| §7 Reliability | The gateway's prices are read best effort and kept; a failure never stops a call. |
| Compliance & evidence | The shipped list is dated and sourced; gateway prices carry the date they were read; the config's rates are reviewed like any config change. |
