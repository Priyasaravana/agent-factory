"""Cost by model and vendor (ADR-0056): the price book (config over gateway over shipped list prices),
every agent call priced from it, and the estimate of a new product with the models in force."""

from __future__ import annotations

import json

import pytest
from conftest import PRODUCT, wait_run
from test_access import ADMIN, MEMBER
from test_api import _client

from agent_factory import model_routing as mr
from agent_factory import pricing
from agent_factory.agents import FakeAgentRunner
from agent_factory.config import ModelPrice, ModelRoutingConfig, Models
from agent_factory.models import ChangeStatus

M = Models()

# LiteLLM's `GET /model/info`, trimmed to the fields pricing reads (costs per token)
LITELLM_INFO = {
    "data": [
        {
            "model_name": "gemini-2.5-pro",
            "litellm_params": {"model": "gemini/gemini-2.5-pro"},
            "model_info": {
                "input_cost_per_token": 1.25e-06,
                "output_cost_per_token": 1e-05,
                "cache_read_input_token_cost": 3.1e-07,
                "litellm_provider": "gemini",
            },
        },
        {
            "model_name": "deepseek-chat",
            "litellm_params": {"model": "deepseek/deepseek-chat"},
            "model_info": {"input_cost_per_token": 2.7e-07, "output_cost_per_token": 1.1e-06},
        },
        {"model_name": "anthropic/*", "litellm_params": {"model": "anthropic/*"}, "model_info": {}},
        {"model_name": "no-price", "model_info": {"input_cost_per_token": None}},
    ]
}


# ------------------------------------------------------------------ the book --
def test_the_shipped_book_is_anthropics_list_prices():
    """Anthropic's pricing page as read on SHIPPED_AS_OF: update both together."""
    assert pricing.SHIPPED_AS_OF == "2026-12-02"
    opus, sonnet, haiku = (pricing.lookup(pricing.book(), a) for a in ("opus", "sonnet", "haiku"))
    assert (opus.input_usd, opus.output_usd, opus.cache_read_usd, opus.cache_write_usd) == (4, 20, 0.20, 5)
    assert (sonnet.input_usd, sonnet.output_usd, sonnet.cache_read_usd, sonnet.cache_write_usd) == (2, 10, 0.10, 2.50)
    assert (haiku.input_usd, haiku.output_usd, haiku.cache_read_usd) == (0.10, 0.50, 0.01)
    assert opus.source == "shipped" and opus.vendor == "anthropic"


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("opus", "claude-opus-5-5"),
        ("claude-opus-5-5-20260922", "claude-opus-5-5"),
        ("anthropic/claude-sonnet-5-5", "claude-sonnet-5-5"),
        ("Claude-Sonnet-5.5", "claude-sonnet-5-5"),
        ("sonnet[1m]", "claude-sonnet-5-5"),
        ("gemini-2.5-pro", "gemini-2.5-pro"),  # other vendors' names stay as the gateway serves them
    ],
)
def test_names_are_normalised(name, key):
    assert pricing.normalise(name) == key


def test_the_gateways_prices_come_per_million_with_their_vendor():
    got = pricing.from_litellm(LITELLM_INFO, "2026-12-02")
    assert set(got) == {"gemini-2.5-pro", "deepseek-chat"}, "wildcards and unpriced entries are skipped"
    g = got["gemini-2.5-pro"]
    assert (g.input_usd, g.output_usd, g.cache_read_usd, g.cache_write_usd) == (1.25, 10, 0.31, None)
    assert (g.vendor, g.source, g.as_of) == ("gemini", "gateway", "2026-12-02")
    assert got["deepseek-chat"].vendor == "deepseek", "from the model path when the info doesn't say"
    assert pricing.from_litellm("not json") == {} and pricing.gateway_prices("{broken") == {}


def test_config_wins_over_gateway_wins_over_shipped():
    gateway = pricing.from_litellm(LITELLM_INFO)
    config = pricing.from_config({"opus": {"input": 3, "output": 15}, "gemini-2.5-pro": {"input": 1, "output": 8}})
    b = pricing.book(config, gateway)
    assert pricing.lookup(b, "claude-opus-5-5").input_usd == 3, "a negotiated rate"
    assert pricing.lookup(b, "gemini-2.5-pro").source == "config"
    assert pricing.lookup(b, "deepseek-chat").source == "gateway"
    assert pricing.lookup(b, "haiku").source == "shipped"
    assert pricing.lookup(b, "some-new-model") is None


# ---------------------------------------------------------------- per call --
def test_a_gemini_call_is_priced_as_gemini_not_as_claude():
    b = pricing.book(gateway=pricing.from_litellm(LITELLM_INFO))
    usage = {"gemini-2.5-pro": {"input": 1_000_000, "output": 100_000, "cache_read": 2_000_000, "cost_usd": 4.2}}
    p = pricing.price_call(usage, 4.2, b)
    assert p.usd == pytest.approx(1.25 + 1.0 + 0.62)
    assert p.cli_usd == 4.2 and not p.unpriced


def test_an_unknown_model_keeps_the_clis_figure_and_says_so():
    usage = {"mystery-1": {"input": 10, "output": 10, "cost_usd": 0.5}, "haiku": {"output": 1_000_000}}
    p = pricing.price_call(usage, 0.9, pricing.book())
    assert p.unpriced == ["mystery-1"]
    assert p.usd == pytest.approx(0.5 + 0.5)
    assert pricing.price_call({}, 0.7, pricing.book()).usd == 0.7, "no usage reported: the CLI's total stands"


def test_cache_prices_default_to_input_when_unknown():
    p = pricing.Price(input_usd=2, output_usd=8)
    assert p.cost({"cache_read": 1_000_000, "cache_write": 1_000_000}) == 4


# ---------------------------------------------------------------- estimate --
def _calls():
    tokens = {"input": 1_000_000, "output": 100_000, "cache_read": 0, "cache_write": 0}
    return [
        pricing.CallRecord("c1", "implement", "default", {"sonnet": tokens}),
        pricing.CallRecord("c1", "code-review", "judgment", {"opus": tokens}),
        pricing.CallRecord("c2", "implement", "default", {"sonnet": tokens}),
        pricing.CallRecord("c2", "code-review", "judgment", {"opus": tokens}),
    ]


def test_the_estimate_reprices_each_stations_tokens_on_its_model_now():
    b = pricing.book(gateway=pricing.from_litellm(LITELLM_INFO))
    off = pricing.estimate(_calls(), mr.effective(ModelRoutingConfig(), None), M, b, deliveries=2)
    assert off["usd"] == pytest.approx((2 + 1) + (4 + 2)), "sonnet 1M in + 100k out, then opus"
    gemini = mr.effective(ModelRoutingConfig(enabled=True, stations={"implement": "gemini-2.5-pro"}), None)
    on = pricing.estimate(_calls(), gemini, M, b, deliveries=2)
    rows = {r["station"]: r for r in on["stations"]}
    assert rows["implement"]["model"] == "gemini-2.5-pro" and rows["implement"]["vendor"] == "gemini"
    assert rows["implement"]["usd"] == pytest.approx(1.25 + 1.0)
    assert on["usd"] == pytest.approx(2.25 + 6) and on["complete"]


def test_second_opinions_add_the_reviews_tokens_per_model():
    so = {"enabled": True, "models": ["deepseek-chat"]}
    r = mr.effective(ModelRoutingConfig(enabled=True), {"second_opinion": so})
    est = pricing.estimate(_calls(), r, M, pricing.book(gateway=pricing.from_litellm(LITELLM_INFO)), 2)
    extra = [x for x in est["stations"] if x["role"] == "second opinion"]
    assert [(x["station"], x["model"]) for x in extra] == [("code-review", "deepseek-chat")]
    assert extra[0]["usd"] == pytest.approx(0.27 + 0.11)


def test_a_model_without_a_price_makes_the_estimate_incomplete():
    r = mr.effective(ModelRoutingConfig(enabled=True, stations={"implement": "brand-new-model"}), None)
    est = pricing.estimate(_calls(), r, M, pricing.book(), 2)
    assert not est["complete"] and est["unpriced"] == ["brand-new-model"]
    assert next(x for x in est["stations"] if x["station"] == "implement")["usd"] is None


def test_calls_recorded_without_a_tier_get_one_from_their_model():
    assert pricing.tier_of("opus", M) == "judgment" and pricing.tier_of("gpt-5", M) == "gpt-5"


# ---------------------------------------------------------------- pipeline --
async def test_each_call_is_charged_at_its_own_vendors_price(make_factory):
    """A product built with the developer on Gemini: the change's cost is Gemini's price, not the
    CLI's (which prices every model as Claude, here 0)."""
    agents = FakeAgentRunner(usage={"gemini-2.5-pro": {"input": 1_000_000, "output": 100_000, "cost_usd": 0.0}})
    f = make_factory(agents=agents)
    f.manager.cfg.model_prices = {"gemini-2.5-pro": ModelPrice(input=1.25, output=10, vendor="google")}
    f.store.set_meta(mr.META_KEY, json.dumps({"enabled": True, "stations": {"implement": "gemini-2.5-pro"}}))
    change = f.manager.start_change(f.manager.create_product(PRODUCT))
    assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback
    assert f.store.get_change(change.id).cost_usd == pytest.approx(2.25)
    summaries = [
        e.data["agent_call"]
        for e in f.store.list_events(change.id)
        if "agent_call" in (e.data or {}) and e.data["agent_call"]["role"] == "developer"
    ]
    assert summaries[0]["pricing"]["cli_usd"] == 0.0 and summaries[0]["pricing"]["usd"] == pytest.approx(2.25)
    assert summaries[0]["tier"] == "default"


async def test_the_gateways_prices_are_kept_at_its_check(make_factory):
    from agent_factory.config import ModelGatewayConfig
    from agent_factory.gateway import LiteLLMGateway
    from agent_factory.secret_refs import SecretResolver

    async def http(method, url, headers, body):
        if url.endswith("/health/readiness"):
            return 200, {"db": "connected"}
        if url.endswith("/model/info"):
            return 200, LITELLM_INFO
        return 404, None

    gw = LiteLLMGateway(
        ModelGatewayConfig(provider="litellm", admin_key_ref="env://LITELLM_TEST_KEY"), SecretResolver(), http
    )
    import os

    os.environ["LITELLM_TEST_KEY"] = "sk-test"
    try:
        assert (await gw.check()).state == "ready"
    finally:
        del os.environ["LITELLM_TEST_KEY"]
    assert gw.model_info == LITELLM_INFO


# --------------------------------------------------------------------- API --
async def test_what_if_gemini_before_switching(make_factory):
    agents = FakeAgentRunner(
        usage={
            "opus": {"input": 1_000_000, "output": 100_000, "cost_usd": 6.0},
            "sonnet": {"input": 1_000_000, "output": 100_000, "cost_usd": 3.0},
        }
    )
    f = make_factory(agents=agents)
    f.settings.auth_mode = "gateway"
    f.manager.cfg.model_gateway.provider = "litellm"
    f.store.set_meta(pricing.GATEWAY_META, json.dumps({"as_of": "2026-12-02", "body": LITELLM_INFO}))
    change = f.manager.start_change(f.manager.create_product(PRODUCT))
    assert await wait_run(f, change.id) == ChangeStatus.awaiting_feedback
    app, ctx, c = await _client(f)
    async with c:
        now = (await c.get("/api/cost-estimate", headers=MEMBER)).json()
        prices = {p["model"]: p for p in now["prices"]}
        assert prices["opus"]["input"] == 4 and prices["opus"]["source"] == "shipped"

        body = {"enabled": True, "chains": {"default": ["gemini-2.5-pro", "sonnet"]}}
        r = await c.post("/api/cost-estimate", json=body, headers=MEMBER)
        assert r.status_code == 200, r.text
        what_if = r.json()
        gem = {p["model"]: p for p in what_if["prices"]}["gemini-2.5-pro"]
        assert (gem["vendor"], gem["input"], gem["output"], gem["source"]) == ("gemini", 1.25, 10, "gateway")
        assert (await c.get("/api/model-routing", headers=ADMIN)).json()["enabled"] is False, "nothing saved"
        assert what_if["deliveries"] == 1 and now["deliveries"] == 1
        assert now["recorded_usd"] == now["usd"], "the same models: re-pricing agrees with what was charged"
        dev = [s for s in what_if["stations"] if s["model"] == "gemini-2.5-pro"]
        assert dev and all(s["usd"] == 1.25 + 1.0 for s in dev), "1M in, 100k out on Gemini, per station"
        assert what_if["usd"] < now["usd"] and "per new product" in what_if["text"]

        r = await c.post("/api/cost-estimate", json={"enabled": True, "stations": {"x": "nope-1"}}, headers=MEMBER)
        assert {p["model"]: p for p in r.json()["prices"]}["nope-1"]["priced"] is False
    await ctx.__aexit__(None, None, None)
