"""What a model costs, by model and vendor (ADR-0056), and what a product will cost with the models
in force (pure).

Every agent call reports its tokens per model (`AgentResult.usage`: input, output, cache reads,
cache writes). The agent CLI also puts a price on them, but it only knows Claude's: a call that
went through the model gateway to Gemini, GPT or a local model is priced as if it were Claude, or
not at all. So the factory prices each call itself, from a **price book**, assembled in order
(the first that knows a model wins):

    1. `model_prices:` in the config      the install's own rates (a negotiated discount, a vendor
                                           the gateway doesn't price, a local model at $0)
    2. the model gateway's prices          LiteLLM's maintained cost map for every model in its
                                           `model_list` (read at the gateway check, kept in the
                                           state DB): Gemini, OpenAI, DeepSeek, Mistral, Bedrock...
    3. the shipped book (`SHIPPED`)        Anthropic's list prices, dated, from the official page

A model none of them knows is **unpriced**: the call keeps the CLI's own figure and says so, and an
estimate that needs it says it is incomplete. Never a silent $0, never another model's price.

`estimate` re-prices the tokens this factory's recent new products actually used, station by
station, with the models the current (or a proposed) model routing would give each station, so a
person sees what a product will cost on Gemini before switching to it. Tokens differ a little
between vendors' tokenizers; the estimate says so.
"""

from __future__ import annotations

import json
import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_factory.config import Models
    from agent_factory.model_routing import Routing

GATEWAY_META = "model_prices_gateway"  # the gateway's prices, as last read (state DB meta)
PER = 1_000_000  # prices are per million tokens (MTok)
KINDS = ("input", "output", "cache_read", "cache_write")


@dataclass(frozen=True)
class Price:
    """USD per million tokens of each kind."""

    input_usd: float
    output_usd: float
    cache_read_usd: float | None = None  # None: same as input (no cache discount known)
    cache_write_usd: float | None = None  # None: same as input
    vendor: str = ""
    source: str = ""  # config | gateway | shipped
    as_of: str = ""

    def cost(self, usage: Mapping[str, float]) -> float:
        return (
            usage.get("input", 0.0) * self.input_usd
            + usage.get("output", 0.0) * self.output_usd
            + usage.get("cache_read", 0.0) * (self.input_usd if self.cache_read_usd is None else self.cache_read_usd)
            + usage.get("cache_write", 0.0) * (self.input_usd if self.cache_write_usd is None else self.cache_write_usd)
        ) / PER

    def as_data(self, model: str) -> dict[str, Any]:
        return {
            "model": model,
            "vendor": self.vendor,
            "input": self.input_usd,
            "output": self.output_usd,
            "cache_read": self.cache_read_usd,
            "cache_write": self.cache_write_usd,
            "source": self.source,
            "as_of": self.as_of,
        }


# Anthropic list prices (USD / MTok), from https://platform.claude.com/docs/en/about-claude/pricing,
# read 2026-12-02. Cache writes are the 5-minute writes the agent CLI uses. Haiku 5.5's rate is its
# rate for prompts up to 100,000 tokens (a call reports its turns together, so the longer-prompt rate
# can't be told apart; it is five times higher). Update this table, its date and its test together.
SHIPPED_AS_OF = "2026-12-02"
_A = "anthropic"
SHIPPED: dict[str, Price] = {
    "claude-fable-5-2": Price(8, 40, 0.20, 10, _A),
    "claude-mythos-5-2": Price(8, 40, 0.20, 10, _A),
    "claude-opus-5-5": Price(4, 20, 0.20, 5, _A),
    "claude-opus-5": Price(5, 25, 0.50, 6.25, _A),
    "claude-sonnet-5-5": Price(2, 10, 0.10, 2.50, _A),
    "claude-sonnet-5": Price(2, 10, 0.20, 2.50, _A),
    "claude-sonnet-4-6": Price(3, 15, 0.30, 3.75, _A),
    "claude-haiku-5-5": Price(0.10, 0.50, 0.01, 0.125, _A),
    "claude-haiku-4-5": Price(1, 5, 0.10, 1.25, _A),
}
# Claude Code's aliases, as they resolve on SHIPPED_AS_OF (the latest model of each tier)
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}

_DATED = re.compile(r"-(20\d{6})$")  # claude-opus-5-5-20260922
_VERSION_DOTS = re.compile(r"(\d)\.(\d)")  # claude-opus-5.5 -> claude-opus-5-5


def normalise(model: str) -> str:
    """The book's key for a model name as an agent, the CLI or the gateway spells it."""
    m = model.strip().lower().removeprefix("anthropic/").removesuffix("[1m]")
    m = _DATED.sub("", m)
    if m.startswith("claude-"):
        m = _VERSION_DOTS.sub(r"\1-\2", m)
    return ALIASES.get(m, m)


# ----------------------------------------------------------------- the book --
def from_config(entries: Mapping[str, Mapping[str, Any]]) -> dict[str, Price]:
    """`model_prices:` (USD / MTok) -> book entries."""
    out = {}
    for model, e in entries.items():
        out[normalise(model)] = Price(
            input_usd=float(e["input"]),
            output_usd=float(e["output"]),
            cache_read_usd=None if e.get("cache_read") is None else float(e["cache_read"]),
            cache_write_usd=None if e.get("cache_write") is None else float(e["cache_write"]),
            vendor=str(e.get("vendor") or ""),
            source="config",
        )
    return out


def from_litellm(body: Any, as_of: str = "") -> dict[str, Price]:
    """LiteLLM's `GET /model/info` -> book entries for every priced model in its `model_list`, under
    the `model_name` agents ask for. Its costs are per token; the book's are per million. A wildcard
    entry (`anthropic/*`) has no single price and is skipped: the shipped book covers it."""
    out: dict[str, Price] = {}
    rows = body.get("data") if isinstance(body, dict) else None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("model_name") or "")
        info = row.get("model_info") or {}
        if not name or "*" in name or not isinstance(info, dict):
            continue
        inp, outp = info.get("input_cost_per_token"), info.get("output_cost_per_token")
        if not isinstance(inp, int | float) or not isinstance(outp, int | float):
            continue

        def per_m(v: Any) -> float | None:
            return round(float(v) * PER, 6) if isinstance(v, int | float) else None

        params = row.get("litellm_params") or {}
        vendor = str(info.get("litellm_provider") or str(params.get("model", "")).split("/", 1)[0] or "")
        out[normalise(name)] = Price(
            input_usd=round(float(inp) * PER, 6),
            output_usd=round(float(outp) * PER, 6),
            cache_read_usd=per_m(info.get("cache_read_input_token_cost")),
            cache_write_usd=per_m(info.get("cache_creation_input_token_cost")),
            vendor=vendor,
            source="gateway",
            as_of=as_of,
        )
    return out


def gateway_prices(text: str | None) -> dict[str, Price]:
    """The gateway's prices as stored (`GATEWAY_META`); unreadable text is none."""
    if not text:
        return {}
    try:
        data = json.loads(text)
        return from_litellm(data.get("body"), str(data.get("as_of") or ""))
    except (ValueError, AttributeError, TypeError, KeyError):
        return {}


def book(config: Mapping[str, Price] | None = None, gateway: Mapping[str, Price] | None = None) -> dict[str, Price]:
    """The price book: the config's rates over the gateway's over the shipped list prices."""
    shipped = {m: replace(p, source="shipped", as_of=SHIPPED_AS_OF) for m, p in SHIPPED.items()}
    return {**shipped, **(gateway or {}), **(config or {})}


def lookup(prices: Mapping[str, Price], model: str) -> Price | None:
    return prices.get(normalise(model))


# ---------------------------------------------------------------- per call --
@dataclass
class Priced:
    usd: float
    cli_usd: float  # what the agent CLI said, kept for reconciling (L-5)
    by_model: dict[str, float] = field(default_factory=dict)
    unpriced: list[str] = field(default_factory=list)  # models the book doesn't know (the CLI's figure kept)

    def as_data(self) -> dict[str, Any]:
        return {
            "usd": round(self.usd, 4),
            "cli_usd": round(self.cli_usd, 4),
            "by_model": {m: round(v, 4) for m, v in self.by_model.items()},
            "unpriced": self.unpriced,
        }


def price_call(usage: Mapping[str, Mapping[str, float]], cli_usd: float, prices: Mapping[str, Price]) -> Priced:
    """One agent call, priced from the book. A model the book doesn't know keeps the CLI's figure for
    it (per model, from `usage`) and is listed as unpriced. No usage at all: the CLI's total stands."""
    if not usage:
        return Priced(usd=cli_usd, cli_usd=cli_usd)
    total, by_model, unpriced = 0.0, {}, []
    for model, u in usage.items():
        p = lookup(prices, model)
        if p is None:
            cost = float(u.get("cost_usd", 0.0))
            unpriced.append(model)
        else:
            cost = p.cost(u)
        by_model[model] = cost
        total += cost
    return Priced(usd=total, cli_usd=cli_usd, by_model=by_model, unpriced=unpriced)


# ---------------------------------------------------------------- estimate --
@dataclass(frozen=True)
class CallRecord:
    """One past agent call of a delivered new product: what ran and how many tokens it used."""

    change_id: str
    station: str
    tier: str  # the spec's tier or model (`judgment`, `default`, `fast`, or a model name)
    usage: Mapping[str, Mapping[str, float]]


def tier_of(model: str, models: Models) -> str:
    """For a call recorded before calls kept their tier: the tier whose model it was, else the model."""
    for t in ("judgment", "default", "fast"):
        if models.resolve(t) == model:
            return t
    return model


def estimate(
    calls: Iterable[CallRecord],
    routing: Routing,
    models: Models,
    prices: Mapping[str, Price],
    deliveries: int,
) -> dict[str, Any]:
    """What a new product costs with `routing`, from the tokens the last `deliveries` new products
    used: per station, the mean tokens per product (a station a product didn't run counts as 0),
    priced on the model `routing` gives that station now. Second opinions add the review's tokens
    once per extra model. Failover isn't priced: it only runs when the primary can't."""
    from agent_factory import model_routing

    per_station: dict[str, dict[str, float]] = {}
    tiers: dict[str, str] = {}
    for c in calls:
        tokens = per_station.setdefault(c.station, dict.fromkeys(KINDS, 0.0))
        for u in c.usage.values():
            for k in KINDS:
                tokens[k] += float(u.get(k, 0.0))
        tiers.setdefault(c.station, c.tier)
    rows: list[dict[str, Any]] = []
    unpriced: list[str] = []
    n = max(deliveries, 1)
    for station, total in sorted(per_station.items()):
        mean = {k: v / n for k, v in total.items()}
        chain = model_routing.chain_for(routing, models, station, tiers[station])
        runs = [chain[0], *model_routing.second_opinions(routing, station, station, chain[0])]
        for i, model in enumerate(runs):
            p = lookup(prices, model)
            if p is None and model not in unpriced:
                unpriced.append(model)
            rows.append(
                {
                    "station": station,
                    "model": model,
                    "role": "second opinion" if i else "primary",
                    "vendor": p.vendor if p else "",
                    "tokens": {k: round(v) for k, v in mean.items()},
                    "usd": round(p.cost(mean), 4) if p else None,
                }
            )
    priced: list[float] = [float(r["usd"]) for r in rows if r["usd"] is not None]
    return {
        "deliveries": deliveries,
        "usd": round(sum(priced), 4) if rows else None,
        "complete": not unpriced,
        "unpriced": unpriced,
        "stations": rows,
    }


def recorded_mean(costs: Sequence[float]) -> float | None:
    return round(statistics.mean(costs), 4) if costs else None


def book_from(config_prices: Mapping[str, Any], gateway_text: str | None) -> dict[str, Price]:
    """The book from what the engine holds: `model_prices:` (pydantic or plain dicts) and the
    gateway's stored prices. One place, so a station and an estimate price alike."""
    entries = {m: (p.model_dump() if hasattr(p, "model_dump") else dict(p)) for m, p in config_prices.items()}
    return book(from_config(entries), gateway_prices(gateway_text))
