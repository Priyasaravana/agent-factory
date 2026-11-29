# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Just enough of a browser to sign in at Keycloak's own login page: follow its redirects, fill in its form, and
hand the identity provider's answer back to the factory (a redirect for OIDC, an auto-posting form for SAML)."""

from __future__ import annotations

import html
import re
import ssl
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

_FORM = re.compile(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', re.S)
_ANY_FORM = re.compile(r'<form[^>]*action="([^"]+)"[^>]*>(.*?)</form>', re.S | re.I)
_INPUT = re.compile(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', re.S | re.I)


@dataclass
class Answer:
    method: str  # GET (OIDC redirect) or POST (SAML form post)
    url: str
    form: dict[str, str]


def sign_in(start_location: str, username: str, password: str, ca: str) -> Answer:
    """From the factory's redirect to the identity provider, through its login form, to what it sends back."""
    ctx = ssl.create_default_context(cafile=ca)
    with httpx.Client(verify=ctx, trust_env=False, follow_redirects=False, timeout=30) as kc:
        r = kc.get(start_location)
        for _ in range(5):  # Keycloak may redirect within itself (relative locations) before showing the form
            if r.status_code not in (302, 303):
                break
            r = kc.get(urljoin(str(r.url), r.headers["location"]))
        m = _FORM.search(r.text)
        if not m:
            raise AssertionError(f"no Keycloak login form (status {r.status_code}): {r.text[:300]}")
        r = kc.post(
            urljoin(str(r.url), html.unescape(m.group(1))),
            data={"username": username, "password": password, "credentialId": ""},
        )
        if r.status_code in (302, 303):
            loc = r.headers["location"]
            if urlsplit(loc).hostname != "localhost" or "/auth/sso/" not in loc:
                raise AssertionError(f"Keycloak sent the browser elsewhere: {loc}")
            return Answer("GET", loc, {})
        forms = _ANY_FORM.findall(r.text)
        for action, body in forms:
            fields = {k: html.unescape(v) for k, v in _INPUT.findall(body)}
            if "SAMLResponse" in fields:
                return Answer("POST", html.unescape(action), fields)
        raise AssertionError(f"no answer from Keycloak after sign-in (status {r.status_code}): {r.text[:300]}")
