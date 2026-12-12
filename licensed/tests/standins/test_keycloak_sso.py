# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Single sign-on (ADR-0052) against Keycloak: OIDC and SAML, each through Keycloak's own login page, its own
discovery, JWKS, metadata and signatures. The auth service and the licensed providers run unchanged."""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest
from factory_auth import extensions
from factory_auth.app import Settings, create_app
from factory_auth.store import Store
from fastapi.testclient import TestClient

from agent_factory_licensed.sso.oidc import OidcConfig, OidcProvider
from agent_factory_licensed.sso.saml import SamlConfig, SamlProvider

from .browser import sign_in
from .conftest import OIDC_SECRET, PUBLIC, USERS

ADMIN_PW = "correct-horse-battery"


def _factory(tmp_path, provider) -> tuple[TestClient, Store]:
    reg = extensions.Registry()
    assert reg.provide("licensed", "sso", sign_in=provider).status == "loaded"
    store = Store(tmp_path / "auth.db")
    app = create_app(store, Settings(data_dir=tmp_path, public_url=PUBLIC), reg)
    return TestClient(app, base_url=PUBLIC, follow_redirects=False), store


def _through(c: TestClient, pid: str, user: str, tls) -> str:
    """Sign `user` in through the identity provider; returns where the factory sent the browser in the end."""
    c.cookies.clear()
    start = c.get(f"/auth/sso/{pid}/start")
    assert start.status_code == 303, start.text
    answer = sign_in(start.headers["location"], user, USERS[user][0], str(tls["ca"]))
    path = urlsplit(answer.url)
    target = path.path + (f"?{path.query}" if path.query else "")
    r = c.get(target) if answer.method == "GET" else c.post(target, data=answer.form)
    while r.status_code == 303 and r.headers["location"].startswith("/auth/sso/"):  # SAML's same-site bounce
        r = c.get(r.headers["location"])
    assert r.status_code == 303, r.text
    return r.headers["location"]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("FACTORY_ADMIN_PASSWORD", ADMIN_PW)


# -------------------------------------------------------------------------------------------------------- OIDC --
@pytest.fixture
def oidc(keycloak, tmp_path, env):
    cfg = OidcConfig(
        issuer=keycloak,
        client_id="agent-factory",
        client_secret=OIDC_SECRET,
        admin_groups=("factory-admins",),
        member_groups=("engineering",),
    )
    return _factory(tmp_path, OidcProvider(cfg))


def test_oidc_an_admin_group_member_signs_in_as_admin(oidc, tls):
    c, store = oidc
    assert _through(c, "oidc", "ana", tls) == "/"
    check = c.get("/auth/check")
    assert (
        check.status_code == 200 and check.headers["X-Auth-User"] == "ana" and check.headers["X-Auth-Role"] == "admin"
    )
    (ident,) = store.sso_identities("ana")
    assert ident["issuer"].endswith("/realms/factory") and ident["subject"] and ident["email"] == "ana@corp.example"


def test_oidc_a_member_group_member_signs_in_as_member_and_again_to_the_same_account(oidc, tls):
    c, store = oidc
    assert _through(c, "oidc", "bob", tls) == "/"
    assert c.get("/auth/check").headers["X-Auth-Role"] == "member"
    uid = store.get_user("bob").uid
    assert _through(c, "oidc", "bob", tls) == "/"
    assert store.get_user("bob").uid == uid and len(store.sso_identities("bob")) == 1


def test_oidc_someone_in_neither_group_is_refused(oidc, tls):
    c, store = oidc
    assert _through(c, "oidc", "eve", tls) == "/login?sso_error=denied"
    assert store.get_user("eve") is None and c.get("/auth/check").status_code == 401


# -------------------------------------------------------------------------------------------------------- SAML --
@pytest.fixture
def saml(keycloak, tmp_path, env):
    cfg = SamlConfig(
        metadata=f"{keycloak}/protocol/saml/descriptor",  # fetched over https, certificate checked
        sp_entity_id=f"{PUBLIC}/auth/sso/saml/metadata",
        username_attribute="username",
        admin_groups=("factory-admins",),
        member_groups=("engineering",),
    )
    return _factory(tmp_path, SamlProvider(cfg))


def test_saml_an_admin_group_member_signs_in_as_admin(saml, tls):
    c, store = saml
    assert _through(c, "saml", "ana", tls) == "/"
    check = c.get("/auth/check")
    assert check.headers["X-Auth-User"] == "ana" and check.headers["X-Auth-Role"] == "admin"
    (ident,) = store.sso_identities("ana")
    assert ident["issuer"].endswith("/realms/factory") and ident["subject"]


def test_saml_a_member_signs_in_and_someone_in_neither_group_is_refused(saml, tls):
    c, store = saml
    assert _through(c, "saml", "bob", tls) == "/"
    assert c.get("/auth/check").headers["X-Auth-Role"] == "member"
    assert _through(c, "saml", "eve", tls) == "/login?sso_error=denied"
    assert store.get_user("eve") is None


def test_saml_metadata_the_factory_publishes_names_the_callback(saml):
    c, _ = saml
    r = c.get("/auth/sso/saml/metadata")
    assert r.status_code == 200 and f"{PUBLIC}/auth/sso/saml/callback" in r.text
