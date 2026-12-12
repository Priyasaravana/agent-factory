"""Multi-model routing (ADR-0055): failover chains per tier, station pins, second opinions, and the
admin's runtime switch. Off by default: one model per tier, exactly as before."""

from __future__ import annotations

import json

import pytest
from conftest import PRODUCT, wait_run
from test_access import ADMIN, MEMBER
from test_api import _client

from agent_factory import model_routing as mr
from agent_factory.agents import FakeAgentRunner
from agent_factory.config import ModelRoutingConfig, Models, SecondOpinionConfig, load_config
from agent_factory.models import ChangeStatus, EventKind

M = Models()  # judgment opus, default sonnet, fast haiku


def _on(**kw) -> mr.Routing:
    return mr.effective(ModelRoutingConfig(enabled=True, **kw), None)


# ------------------------------------------------------------------- chains --
def test_off_is_one_model_per_tier_as_before():
    r = mr.effective(ModelRoutingConfig(chains={"judgment": ["opus", "sonnet"]}, stations={"design": "fast"}), None)
    assert not r.enabled
    assert mr.chain_for(r, M, "design", "judgment") == ["opus"], "chains and pins wait for the switch"
    assert mr.chain_for(r, M, "implement", "claude-sonnet-4-5") == ["claude-sonnet-4-5"]
    assert not mr.fails_over(r, "model_overloaded", False)
    assert mr.second_opinions(r, "code-review", "code-review", "opus") == []


def test_a_tier_gives_its_chain_with_its_own_model_first():
    r = _on(chains={"default": ["gpt-5", "sonnet"], "judgment": ["sonnet"]})
    assert mr.chain_for(r, M, "implement", "default") == ["gpt-5", "sonnet"], "the chain names sonnet: its order"
    assert mr.chain_for(r, M, "design", "judgment") == ["opus", "sonnet"], "the tier's model leads when unnamed"
    assert mr.chain_for(r, M, "x", "fast") == ["haiku"], "a tier without a chain keeps its one model"


def test_a_station_pin_replaces_the_specs_tier():
    r = _on(chains={"judgment": ["opus", "gemini-2.5-pro"]}, stations={"implement": "judgment", "design": "o3"})
    assert mr.chain_for(r, M, "implement", "default") == ["opus", "gemini-2.5-pro"]
    assert mr.chain_for(r, M, "design", "judgment") == ["o3"], "a pinned model alone"
    r2 = _on(chains={"default": ["gpt-5", "sonnet"]}, stations={"implement": "gpt-5"})
    assert mr.chain_for(r2, M, "implement", "judgment") == ["gpt-5", "sonnet"], "a chain's head keeps its fallbacks"


def test_max_failovers_bounds_the_chain():
    r = _on(chains={"default": ["a1", "a2", "a3", "a4"]}, max_failovers=1)
    assert mr.chain_for(r, M, "implement", "default") == ["sonnet", "a1"]


@pytest.mark.parametrize(
    ("rule", "limited", "expected"),
    [
        ("model_overloaded", False, True),
        ("rate_limited", False, True),
        ("auth_failed", False, True),
        ("unrecognised", True, True),  # a usage-limit refusal from the CLI
        ("unrecognised", False, False),  # the agent's own work: another model would hide it
        ("gateway_down", False, False),  # every model is behind the same gateway
        ("network", False, False),
        ("call_budget", False, False),  # a person's decision
        ("model_budget", False, False),
    ],
)
def test_only_a_failure_that_lies_with_the_model_fails_over(rule, limited, expected):
    assert mr.fails_over(_on(), rule, limited) is expected
    assert not mr.fails_over(_on(failover=False), rule, limited), "failover has its own switch"


def test_next_model_skips_what_was_tried():
    assert mr.next_model(["opus", "sonnet", "gpt-5"], ["opus"]) == "sonnet"
    assert mr.next_model(["opus", "sonnet"], ["opus", "sonnet"]) is None


def test_second_opinions_never_repeat_the_primary():
    so = SecondOpinionConfig(enabled=True, models=["opus", "gpt-5", "gpt-5"])
    r = _on(second_opinion=so)
    assert mr.second_opinions(r, "code-review", "code-review", "opus") == ["gpt-5"]
    assert mr.second_opinions(r, "my-review", "code-review", "sonnet") == ["opus", "gpt-5"], "matched by handler"
    assert mr.second_opinions(r, "design", "design", "opus") == []


# --------------------------------------------------------------- validation --
def test_a_non_claude_model_needs_the_gateway():
    r = _on(chains={"default": ["sonnet", "gpt-5"]})
    assert any("gpt-5" in p and "litellm" in p for p in mr.errors(r, M, "direct"))
    assert mr.errors(r, M, "litellm") == []
    assert mr.is_claude("claude-opus-4-1") and mr.is_claude("Opus") and not mr.is_claude("gemini-2.5-pro")


def test_the_gateways_allowed_models_are_respected():
    r = _on(chains={"default": ["sonnet", "gpt-5"]})
    assert any("allowed_models" in p for p in mr.errors(r, M, "litellm", ["sonnet"]))
    assert mr.errors(r, M, "litellm", ["sonnet", "gpt-*"]) == []


def test_judging_never_falls_back_to_the_fast_tier():
    assert any("fast tier" in p for p in mr.errors(_on(chains={"judgment": ["opus", "haiku"]}), M, "direct"))
    pinned = _on(stations={"code-review": "fast"})
    assert any("code-review" in p for p in mr.errors(pinned, M, "direct", judgment_stations=["code-review"]))
    assert mr.errors(_on(stations={"implement": "fast"}), M, "direct", judgment_stations=["code-review"]) == []


def test_second_opinion_settings_are_checked():
    no_models = _on(second_opinion=SecondOpinionConfig(enabled=True))
    assert any("names no models" in p for p in mr.errors(no_models, M, "direct"))
    elsewhere = _on(second_opinion=SecondOpinionConfig(enabled=True, models=["sonnet"], stations=["design"]))
    assert any("can't merge" in p for p in mr.errors(elsewhere, M, "direct"))
    assert any("not a tier" in p for p in mr.errors(_on(chains={"smart": ["opus"]}), M, "direct"))


def test_an_unrunnable_config_is_refused_at_load(tmp_path):
    from conftest import REPO

    text = (REPO / ".agent-factory" / "config.yaml").read_text()
    text += "\nmodel_routing:\n  enabled: true\n  chains:\n    default: [sonnet, gpt-5]\n"
    p = tmp_path / "config.yaml"
    p.write_text(text)
    with pytest.raises(ValueError, match="gpt-5"):
        load_config(p)


def test_the_shipped_config_leaves_routing_off():
    from conftest import REPO

    assert not load_config(REPO / ".agent-factory" / "config.yaml").model_routing.enabled


# ----------------------------------------------------------------- override --
def test_the_admin_override_sits_on_the_config():
    cfg = ModelRoutingConfig(chains={"judgment": ["opus", "sonnet"]})
    r = mr.effective(cfg, {"enabled": True, "updated_by": "saravana", "second_opinion": {"enabled": True}})
    assert r.enabled and r.source == "admin" and r.updated_by == "saravana"
    assert r.chains == {"judgment": ("opus", "sonnet")}, "the reviewed chains stay"
    assert r.second_opinion and r.second_opinion_stations == ("code-review",)
    assert mr.effective(cfg, None).source == "config"


def test_a_damaged_override_counts_as_none():
    assert mr.parse_override("") is None
    assert mr.parse_override("{not json") is None
    assert mr.parse_override("[1]") is None
    assert mr.parse_override('{"enabled": true}') == {"enabled": True}


# ------------------------------------------------------------------- merge --
def _report(statuses, findings=()):
    return {
        "summary": "s",
        "requirements": [{"id": i, "status": s, "where": f"w{i}"} for i, s in statuses.items()],
        "findings": list(findings),
    }


def test_strict_merge_takes_the_strictest_status_and_every_finding():
    a = _report({"R1": "implemented", "R2": "implemented"}, [{"severity": "minor", "message": "x", "file": "a.py"}])
    b = _report(
        {"R1": "partial", "R2": "implemented", "R9": "missing"},
        [{"severity": "minor", "message": "X ", "file": "a.py"}, {"severity": "blocker", "message": "no auth"}],
    )
    m = mr.merge_reviews({"opus": a, "gpt-5": b}, "opus")
    assert [r["id"] for r in m["requirements"]] == ["R1", "R2"], "the primary's list decides"
    assert m["requirements"][0]["status"] == "partial" and "gpt-5" in m["requirements"][0]["where"]
    assert m["requirements"][1]["status"] == "implemented"
    dup = next(f for f in m["findings"] if f["severity"] == "minor")
    assert dup["models"] == ["opus", "gpt-5"], "the same finding once, with both models"
    assert any(f["severity"] == "blocker" and f["models"] == ["gpt-5"] for f in m["findings"])


def test_advisory_merge_keeps_the_primarys_verdict():
    a = _report({"R1": "implemented"})
    b = _report({"R1": "missing"}, [{"severity": "blocker", "message": "no auth"}])
    m = mr.merge_reviews({"opus": a, "gpt-5": b}, "opus", "advisory")
    assert m["requirements"][0]["status"] == "implemented"
    assert m["findings"][0]["severity"] == "minor" and "advisory, was blocker" in m["findings"][0]["message"]


# ---------------------------------------------------------------- pipeline --
def _route(f, **kw):
    f.manager.cfg.model_routing = ModelRoutingConfig(enabled=True, **kw)
    f.manager.cfg.budgets.infra_backoff_seconds = [0.0]
    return f


async def test_an_overloaded_model_fails_over_without_waiting(make_factory):
    agents = FakeAgentRunner(model_fail={"opus": ["API Error: 529 overloaded_error"] * 50})
    f = _route(make_factory(agents=agents), chains={"judgment": ["opus", "sonnet"]})
    change = f.manager.start_change(f.manager.create_product(PRODUCT))
    assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback

    events = f.store.list_events(change.id)
    overs = [e.data["model_failover"] for e in events if "model_failover" in (e.data or {})]
    assert overs and all(o["from"] == "opus" and o["to"] == "sonnet" for o in overs)
    assert overs[0]["rule"] == "model_overloaded"
    assert not [e for e in events if "retry" in (e.data or {})], "failover, not retry-and-wait"
    judged = [c for c in agents.calls if c.role in ("intake", "reviewer")]
    assert {c.model for c in judged} == {"opus", "sonnet"}
    assert f.store.get_change(change.id).loops == 0


async def test_a_usage_limit_fails_over_instead_of_pausing(make_factory):
    agents = FakeAgentRunner(model_fail={"sonnet": ["rate_limited"]})
    f = _route(make_factory(agents=agents), chains={"default": ["sonnet", "opus"]})
    change = f.manager.start_change(f.manager.create_product(PRODUCT))
    assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback
    overs = [e.data["model_failover"] for e in f.store.list_events(change.id) if "model_failover" in (e.data or {})]
    assert overs == [overs[0]] and overs[0]["to"] == "opus" and "usage limit" in overs[0]["cause"]


async def test_with_the_switch_off_nothing_fails_over(make_factory):
    agents = FakeAgentRunner(model_fail={"opus": ["API Error: 529 overloaded_error"]})
    f = make_factory(agents=agents)
    f.manager.cfg.model_routing = ModelRoutingConfig(enabled=False, chains={"judgment": ["opus", "sonnet"]})
    f.manager.cfg.budgets.infra_backoff_seconds = [0.0]
    change = f.manager.start_change(f.manager.create_product(PRODUCT))
    assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback
    events = f.store.list_events(change.id)
    assert not [e for e in events if "model_failover" in (e.data or {})]
    assert [e.data["retry"]["rule"] for e in events if "retry" in (e.data or {})] == ["model_overloaded"]
    assert {c.model for c in agents.calls} <= {"opus", "sonnet", "haiku"} and "sonnet" not in {
        c.model for c in agents.calls if c.role == "intake"
    }


async def test_a_second_opinions_blocker_sends_the_change_back(make_factory):
    blocker = [{"severity": "blocker", "message": "the tag filter ignores case", "file": "app/main.py"}]
    agents = FakeAgentRunner(review_findings={"gpt-5": [blocker]})
    f = _route(
        make_factory(agents=agents),
        second_opinion=SecondOpinionConfig(enabled=True, models=["gpt-5"]),
    )
    f.manager.cfg.model_gateway.provider = "litellm"  # gpt-5 is reached through the gateway (not called here)
    change = f.manager.start_change(f.manager.create_product(PRODUCT))
    assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback

    reviews = [c for c in agents.calls if c.role == "reviewer"]
    assert [c.model for c in reviews] == ["opus", "gpt-5", "opus", "gpt-5"], "each review gets its second opinion"
    decisions = [e.message for e in f.store.list_events(change.id) if e.kind == EventKind.decision]
    assert any("second opinion from gpt-5: changed the verdict" in m for m in decisions)
    assert f.store.get_change(change.id).loops == 1, "the developer fixed what the second model found"
    review = json.loads((f.manager.ws.data_dir / "artifacts" / change.id / "review.json").read_text())
    assert review["second_opinions"]["models"]["gpt-5"]["used"] is True


async def test_an_unavailable_second_opinion_leaves_the_primarys_review(make_factory):
    agents = FakeAgentRunner(model_fail={"gpt-5": ["API Error: 529 overloaded_error"] * 10})
    f = _route(make_factory(agents=agents), second_opinion=SecondOpinionConfig(enabled=True, models=["gpt-5"]))
    f.manager.cfg.model_gateway.provider = "litellm"
    change = f.manager.start_change(f.manager.create_product(PRODUCT))
    assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback
    review = json.loads((f.manager.ws.data_dir / "artifacts" / change.id / "review.json").read_text())
    assert review["second_opinions"]["models"]["gpt-5"]["used"] is False
    assert review["judgement"]["passed"] is True


# --------------------------------------------------------------------- API --
async def test_an_admin_flips_the_switch_at_runtime(make_factory):
    f = make_factory()
    f.settings.auth_mode = "gateway"
    app, ctx, c = await _client(f)
    async with c:
        view = (await c.get("/api/model-routing", headers=MEMBER)).json()
        assert view["enabled"] is False and view["source"] == "config" and view["editable"] is False
        assert view["effective"]["judgment"] == ["opus"]

        r = await c.put("/api/model-routing", json={"enabled": True}, headers=MEMBER)
        assert r.status_code == 403, "changing which models everyone uses is admin work"

        body = {"enabled": True, "chains": {"judgment": ["opus", "sonnet"]}, "stations": {"implement": "judgment"}}
        r = await c.put("/api/model-routing", json=body, headers=ADMIN)
        assert r.status_code == 200, r.text
        view = r.json()
        assert view["enabled"] and view["source"] == "admin" and view["updated_by"] == "saravana"
        assert view["effective"]["judgment"] == ["opus", "sonnet"]
        assert view["pinned"]["implement"] == ["opus", "sonnet"]

        r = await c.put("/api/model-routing", json={"chains": {"default": ["gpt-5"]}}, headers=ADMIN)
        assert r.status_code == 422 and "litellm" in r.text, "refused: it could not run"
        assert (await c.get("/api/model-routing", headers=ADMIN)).json()["chains"] == {"judgment": ["opus", "sonnet"]}

        r = await c.put("/api/model-routing", json={"enabled": False}, headers=ADMIN)
        assert r.json()["enabled"] is False and r.json()["chains"] == {"judgment": ["opus", "sonnet"]}

        r = await c.put("/api/model-routing", json={"reset": True}, headers=ADMIN)
        assert r.json()["source"] == "config" and r.json()["chains"] == {}
    await ctx.__aexit__(None, None, None)


async def test_the_switch_applies_from_the_next_agent_call(make_factory):
    agents = FakeAgentRunner()
    f = make_factory(agents=agents)
    f.store.set_meta(mr.META_KEY, json.dumps({"enabled": True, "stations": {"implement": "judgment"}}))
    change = f.manager.start_change(f.manager.create_product(PRODUCT))
    assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback
    assert {c.model for c in agents.calls if c.role == "developer"} == {"opus"}, "the pin, read from the store"
