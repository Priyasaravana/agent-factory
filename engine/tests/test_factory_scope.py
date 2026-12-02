"""Factory scope (plans/ui-redesign.md "Factory scope") and the admin-only Factory settings API (UI-44).

Two factories, each with an admin: A's admin follows direct links into B (product, change, evidence, signed bundle,
Factory settings) and every one answers 404, never 403, so a link doesn't confirm that anything exists. Roles are per
factory. A member gets 403 on settings; the response holds no secret value and no reference."""

from __future__ import annotations

import json

from conftest import PRODUCT, wait_run
from test_access import ADMIN, MEMBER
from test_api import _client

from agent_factory import identity
from agent_factory.models import ChangeStatus
from agent_factory.telemetry import factory_id


def test_scope_is_decided_by_the_server():
    a, b = "a" * 32, "b" * 32
    assert not identity.out_of_scope(None, a), "a standalone install: no assertion, its own factory"
    assert not identity.out_of_scope(a, a)
    assert identity.out_of_scope(b, a)
    assert identity.out_of_scope("../../a", a) and identity.out_of_scope(a.upper(), a)
    assert identity.requires_admin("GET", "/api/factory-settings")
    assert not identity.requires_admin("GET", "/api/products")


async def test_links_into_another_factory_answer_404(make_factory):
    fa, fb = make_factory(), make_factory()
    for f in (fa, fb):
        f.settings.auth_mode = "gateway"
    _, _, ca = await _client(fa)
    _, _, cb = await _client(fb)
    async with ca, cb:
        a_id, b_id = factory_id(fa.store), factory_id(fb.store)
        assert a_id != b_id
        product = (await cb.post("/api/products", json=PRODUCT.model_dump(), headers=ADMIN)).json()["product"]
        change_id = product["latest_change_id"]
        assert await wait_run(fb, change_id) == ChangeStatus.awaiting_feedback
        a_admin = {**ADMIN, "X-Auth-Factory": a_id}
        for path in (
            f"/api/products/{product['id']}",
            f"/api/changes/{change_id}",
            f"/api/changes/{change_id}/evidence",
            f"/api/changes/{change_id}/evidence/bundle",
            "/api/factory-settings",
            "/api/products",
            "/api/attention",
            "/api/outcomes",
        ):
            r = await cb.get(path, headers=a_admin)
            assert r.status_code == 404, (path, r.status_code)
            assert product["title"] not in r.text
        # mutating too: A's admin can't steer B's product
        r = await cb.post(f"/api/changes/{change_id}/cancel", headers=a_admin)
        assert r.status_code == 404
        # B's own admin, scoped to B, reaches everything; and the standalone install sends no scope at all
        scoped = {**ADMIN, "X-Auth-Factory": b_id}
        assert (await cb.get(f"/api/products/{product['id']}", headers=scoped)).status_code == 200
        assert (await cb.get(f"/api/products/{product['id']}", headers=ADMIN)).status_code == 200
        # A's Home never counts B's items
        assert (await ca.get("/api/products", headers=a_admin)).json() == []


async def test_factory_settings_are_admin_only_and_never_hold_a_secret(make_factory, monkeypatch):
    planted = "sk-planted-value-0123456789"
    monkeypatch.setenv("SNYK_TOKEN", planted)
    f = make_factory()
    f.cfg.checks.snyk_token_ref = "env://SNYK_TOKEN"
    f.cfg.checks.github_token_ref = "env://NOT_SET_ANYWHERE"
    f.cfg.model_gateway.admin_key_ref = "github-app://1/2"
    f.cfg._local_overrides = ["budgets.max_loops_per_change"]
    f.settings.auth_mode = "gateway"
    _, _, c = await _client(f)
    async with c:
        assert (await c.get("/api/factory-settings", headers=MEMBER)).status_code == 403
        r = await c.get("/api/factory-settings", headers=ADMIN)
        assert r.status_code == 200
        text = r.text
        for leak in (planted, "env://", "github-app://", "SNYK_TOKEN"):
            assert leak not in text, leak
        body = r.json()
        fields = {x["path"]: x for s in body["sections"] for x in s["fields"]}
        assert fields["checks.snyk_token_ref"]["credential"] == "configured"
        assert fields["checks.github_token_ref"]["credential"] == "missing"
        assert fields["budgets.max_loops_per_change"]["source"] == "local"
        assert fields["budgets.max_attempts_per_station"]["source"] == "default"
        assert "sandbox.model_endpoint" not in fields and "change_risk.acceptable_use" not in fields, "allowlist only"
        assert body["local_override"] is True
        json.dumps(body)
