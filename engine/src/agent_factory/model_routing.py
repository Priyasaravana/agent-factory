"""Multi-model routing (ADR-0055): no single model is a single point of failure, and a second
model can check the first one's judgement.

Off by default. With the switch off every agent call gets one model, exactly as before:
`models.<tier>` resolved for the station's agent spec. With it on:

    failover        an agent call that fails for a reason that lies with the MODEL (its provider
                    overloaded, rate limiting, refusing the key, a spent quota) is tried again at
                    once on the next model in its tier's chain, instead of waiting or holding.
                    A work failure (the agent's own output) never fails over: another model
                    would only hide it.
    station pins    a station can be given its own primary model or tier (e.g. the developer on a
                    coding model, the architect on a reasoning model).
    second opinion  judging stations (the code review first) run again on other models; the engine
                    merges the reports deterministically (`merge_reviews`) and judges the merge
                    (ADR-0020: the agent reports, the engine decides). `strict`: any model's blocker
                    blocks. `advisory`: the others' blockers are recorded as minor.

The settings come from `model_routing:` in the config; an admin can flip the switches, the chains
and the pins at runtime (`GET/PUT /api/model-routing`), stored as one override in the state DB and
validated by the same `errors` as the config. Everything here is pure and unit-tested in
`tests/test_model_routing.py`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_factory.config import ModelRoutingConfig, Models

TIERS = ("judgment", "default", "fast")
META_KEY = "model_routing"  # the admin's runtime override (state DB meta)

# Model names Claude Code resolves itself (aliases) or that the Anthropic API serves. Anything
# else (gpt-…, gemini-…, a local model's name) is reached only through the model gateway, which
# maps the name to its provider (images/model-gateway/config.yaml `model_list`).
CLAUDE_ALIASES = frozenset({"opus", "sonnet", "haiku", "opusplan", "best", "sonnet[1m]", "opus[1m]"})

# failure rules (`failures.AGENT_RULES`) that lie with the model or its provider: another model
# may well answer. `gateway_down`, `network`, the sandbox and the budgets are not: every model is
# behind the same gateway, network and sandbox, and a budget is a person's decision.
FAILOVER_RULES = frozenset({"model_overloaded", "rate_limited", "auth_failed"})

SEVERITY_ORDER = {"implemented": 0, "partial": 1, "missing": 2}


# ------------------------------------------------------------------ models --
def is_claude(model: str) -> bool:
    m = model.strip().lower()
    return m in CLAUDE_ALIASES or m.startswith(("claude-", "anthropic/"))


def resolve(models: Models, tier_or_model: str) -> str:
    """A tier (judgment | default | fast) to its model; a model name stays itself."""
    return models.resolve(tier_or_model)


# ---------------------------------------------------------------- settings --
@dataclass(frozen=True)
class Routing:
    """The effective settings for one agent call: config merged with the admin's override."""

    enabled: bool = False
    failover: bool = True
    max_failovers: int = 2
    chains: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # tier -> models, in order
    stations: Mapping[str, str] = field(default_factory=dict)  # station id -> tier or model
    second_opinion: bool = False
    second_opinion_stations: tuple[str, ...] = ("code-review",)
    second_opinion_models: tuple[str, ...] = ()
    second_opinion_mode: str = "strict"  # strict | advisory
    source: str = "config"  # config | admin
    updated_by: str | None = None
    updated_at: str | None = None

    def as_data(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "failover": self.failover,
            "max_failovers": self.max_failovers,
            "chains": {k: list(v) for k, v in self.chains.items()},
            "stations": dict(self.stations),
            "second_opinion": {
                "enabled": self.second_opinion,
                "stations": list(self.second_opinion_stations),
                "models": list(self.second_opinion_models),
                "mode": self.second_opinion_mode,
            },
            "source": self.source,
            "updated_by": self.updated_by,
            "updated_at": self.updated_at,
        }


# keys an admin may override at runtime; anything else in a stored override is ignored
OVERRIDE_KEYS = ("enabled", "failover", "max_failovers", "chains", "stations", "second_opinion")
SECOND_OPINION_KEYS = ("enabled", "stations", "models", "mode")


def effective(cfg: ModelRoutingConfig, override: Mapping[str, Any] | None) -> Routing:
    """The config's `model_routing`, with the admin's runtime override (if any) on top. A key the
    override doesn't set keeps the config's value, so an admin who only flips the switch keeps the
    reviewed chains."""
    so = cfg.second_opinion
    data: dict[str, Any] = {
        "enabled": cfg.enabled,
        "failover": cfg.failover,
        "max_failovers": cfg.max_failovers,
        "chains": {k: list(v) for k, v in cfg.chains.items()},
        "stations": dict(cfg.stations),
        "second_opinion": {"enabled": so.enabled, "stations": list(so.stations), "models": list(so.models)}
        | {"mode": so.mode},
    }
    source, by, at = "config", None, None
    if override:
        for k in OVERRIDE_KEYS:
            if k not in override or override[k] is None:
                continue
            if k == "second_opinion" and isinstance(override[k], Mapping):
                for sk in SECOND_OPINION_KEYS:
                    if override[k].get(sk) is not None:
                        data["second_opinion"][sk] = override[k][sk]
            else:
                data[k] = override[k]
        source, by, at = "admin", override.get("updated_by"), override.get("updated_at")
    so_data = data["second_opinion"]
    return Routing(
        enabled=bool(data["enabled"]),
        failover=bool(data["failover"]),
        max_failovers=int(data["max_failovers"]),
        chains={str(k): tuple(str(m) for m in v) for k, v in (data["chains"] or {}).items()},
        stations={str(k): str(v) for k, v in (data["stations"] or {}).items()},
        second_opinion=bool(so_data["enabled"]),
        second_opinion_stations=tuple(str(s) for s in so_data["stations"]),
        second_opinion_models=tuple(str(m) for m in so_data["models"]),
        second_opinion_mode=str(so_data["mode"]),
        source=source,
        updated_by=by,
        updated_at=at,
    )


# ------------------------------------------------------------------ chains --
def chain_for(routing: Routing, models: Models, station: str, spec_model: str) -> list[str]:
    """The models one agent call may use, in order: the first is the primary.

    Off: `[models.<tier>]` (unchanged behaviour). On: a station pin replaces the spec's tier or
    model; a tier then gives its chain (its configured model first when the chain doesn't name
    it); a model name stands alone unless it is also the head of a chain."""
    if not routing.enabled:
        return [resolve(models, spec_model)]
    wanted = routing.stations.get(station, spec_model)
    if wanted in TIERS:
        primary = resolve(models, wanted)
        chain = list(routing.chains.get(wanted, ()))
        out = [primary] if primary not in chain else []
        out += chain
    else:
        out = [wanted]
        for c in routing.chains.values():  # a pinned model that heads a chain keeps that chain's fallbacks
            if c and c[0] == wanted:
                out += list(c[1:])
                break
    return list(dict.fromkeys(m for m in out if m))[: routing.max_failovers + 1]


def fails_over(routing: Routing, rule: str, rate_limited: bool) -> bool:
    """Whether a failed call moves to the next model: only when the failure lies with the model."""
    return routing.enabled and routing.failover and (rate_limited or rule in FAILOVER_RULES)


def next_model(chain: Sequence[str], tried: Iterable[str]) -> str | None:
    done = set(tried)
    return next((m for m in chain if m not in done), None)


def second_opinions(routing: Routing, station: str, handler: str | None, primary: str) -> list[str]:
    """Extra models that review after the primary on this station (empty: no second opinion)."""
    if not (routing.enabled and routing.second_opinion):
        return []
    if station not in routing.second_opinion_stations and handler not in routing.second_opinion_stations:
        return []
    return [m for m in dict.fromkeys(routing.second_opinion_models) if m and m != primary]


# -------------------------------------------------------------- validation --
SECOND_OPINION_HANDLERS = frozenset({"code-review"})  # stations whose reports `merge_reviews` can merge


def errors(
    routing: Routing,
    models: Models,
    gateway_provider: str,
    allowed_models: Sequence[str] = (),
    judgment_stations: Iterable[str] = (),
) -> list[str]:
    """Why these settings can't run (empty: they can). Checked at start and on every admin change."""
    out: list[str] = []
    if routing.max_failovers < 0 or routing.max_failovers > 5:
        out.append("max_failovers must be between 0 and 5")
    if routing.second_opinion_mode not in ("strict", "advisory"):
        out.append("second_opinion.mode must be strict or advisory")
    for tier in routing.chains:
        if tier not in TIERS:
            out.append(f"chains: '{tier}' is not a tier ({', '.join(TIERS)})")
    named = [m for c in routing.chains.values() for m in c]
    named += [m for m in routing.stations.values() if m not in TIERS]
    named += list(routing.second_opinion_models)
    for m in dict.fromkeys(named):
        if not m.strip():
            out.append("a model name is empty")
        elif not is_claude(m) and gateway_provider != "litellm":
            out.append(
                f"model '{m}' is not a Claude model: it is reached only through the model gateway "
                "(model_gateway.provider: litellm, with the model in its model_list)"
            )
        elif allowed_models and m not in allowed_models and not _allowed_by_pattern(m, allowed_models):
            out.append(f"model '{m}' is not in model_gateway.allowed_models, so its virtual key would refuse it")
    fast = resolve(models, "fast")
    if fast in routing.chains.get("judgment", ()):
        out.append(f"the judgment chain must not fall back to the fast tier's model ('{fast}')")
    for sid in judgment_stations:
        if routing.stations.get(sid) == "fast" or routing.stations.get(sid) == fast:
            out.append(f"station '{sid}' judges: it can't be pinned to the fast tier")
    if routing.second_opinion and not routing.second_opinion_models:
        out.append("second_opinion is on but names no models")
    for s in routing.second_opinion_stations:
        if s not in SECOND_OPINION_HANDLERS:
            out.append(
                f"second_opinion.stations: '{s}' can't merge reports yet (only {sorted(SECOND_OPINION_HANDLERS)})"
            )
    return out


def _allowed_by_pattern(model: str, allowed: Sequence[str]) -> bool:
    for a in allowed:
        if a.endswith("*") and model.startswith(a[:-1]):
            return True
    return False


# --------------------------------------------------------- second opinion --
def merge_reviews(reports: Mapping[str, Mapping[str, Any]], primary: str, mode: str = "strict") -> dict[str, Any]:
    """One code-review report from several models' (ADR-0020's schema), decided by rules only.

    Requirements: the primary's list decides which are reviewed; each takes the strictest status
    any model gave it (missing > partial > implemented), and `where` says which model saw it so.
    Findings: every model's, deduplicated on (severity, message, file), each tagged with its
    models. In `advisory` mode only the primary's blockers block: the others' are kept as minor."""
    base = reports[primary]
    others = {m: r for m, r in reports.items() if m != primary}
    reqs: list[dict[str, Any]] = []
    for r in base.get("requirements", []):
        if not isinstance(r, dict):
            continue
        rid, merged = r.get("id"), dict(r)
        for m, rep in others.items():
            theirs = next((x for x in rep.get("requirements", []) if isinstance(x, dict) and x.get("id") == rid), None)
            if theirs is None or mode != "strict":
                continue
            if SEVERITY_ORDER.get(theirs.get("status", ""), 0) > SEVERITY_ORDER.get(merged.get("status", ""), 0):
                merged["status"] = theirs["status"]
                merged["where"] = f"{theirs.get('where', '').strip()} (second opinion: {m})".strip()
        reqs.append(merged)
    findings: dict[tuple[str, str, str], dict[str, Any]] = {}
    for m, rep in [(primary, base), *others.items()]:
        for f in rep.get("findings", []):
            if not isinstance(f, dict):
                continue
            f2 = dict(f)
            if m != primary and mode == "advisory" and f2.get("severity") in ("blocker", "major"):
                f2["severity"] = "minor"
                f2["message"] = f"[advisory, was {f.get('severity')}] {f.get('message', '')}"
            key = (str(f2.get("severity")), str(f2.get("message", "")).strip().lower(), str(f2.get("file", "")))
            if key in findings:
                findings[key]["models"].append(m)
            else:
                findings[key] = {**f2, "models": [m]}
    summary = base.get("summary", "")
    if others:
        summary = f"{summary} (merged with second opinions from {', '.join(others)}, {mode})".strip()
    return {"summary": summary, "requirements": reqs, "findings": list(findings.values())}


# ---------------------------------------------------------------- override --
def parse_override(text: str | None) -> dict[str, Any] | None:
    """The admin's stored override (state DB meta), or None. Unreadable text counts as none, so a
    damaged row falls back to the reviewed config rather than to anything it might have said."""
    import json

    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
