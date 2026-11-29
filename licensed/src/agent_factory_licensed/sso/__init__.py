# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Single sign-on (feature `sso`, ADR-0052): the licensed edition's entry point into the auth service.

Found by the auth service under the `factory_auth.extensions` entry point group (the auth image's enterprise
target installs this package). It registers each provider only when the licence key covers `sso` and that provider
is set up: OpenID Connect when `AUTH_OIDC_ISSUER` is set, SAML 2.0 when `AUTH_SAML_IDP_METADATA` is set (both may
be). Otherwise it records why not. Local sign-in is core and stays on either way.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from agent_factory_licensed import licence as _licence
from agent_factory_licensed.sso.oidc import OidcConfig, OidcProvider
from agent_factory_licensed.sso.saml import SamlConfig, SamlProvider

FEATURE = "sso"


class AuthEnterprise:
    name = "licensed"

    def __init__(
        self,
        check: Callable[[], _licence.Licence] = _licence.current,
        config: Callable[[], OidcConfig | None] = OidcConfig.from_env,
        provider: Callable[..., Any] = OidcProvider,
        ttl: float = 600.0,
        saml_config: Callable[[], SamlConfig | None] = SamlConfig.from_env,
        saml_provider: Callable[..., Any] = SamlProvider,
    ) -> None:
        self._check, self._ttl = check, ttl
        self._kinds = (
            ("oidc", config, provider, "AUTH_OIDC_ISSUER"),
            ("saml", saml_config, saml_provider, "AUTH_SAML_IDP_METADATA"),
        )

    def register(self, registry: Any) -> None:
        live = _licence.Live(self._check, self._ttl)
        lic = live.now()
        registry.set_edition("enterprise", lic.summary())
        for name, config, provider, setting in self._kinds:
            if not lic.valid:
                registry.refuse(name, FEATURE, f"licence: {lic.problem}")
                continue
            if not lic.grants(FEATURE):
                registry.refuse(name, FEATURE, "the licence does not include this feature")
                continue
            try:
                cfg = config()
            except ValueError as exc:
                registry.refuse(name, FEATURE, f"set up wrongly: {exc}")
                continue
            if cfg is None:
                registry.refuse(name, FEATURE, f"not set up: {setting} is empty")
                continue
            # checked again before every listing, start and callback (PR #220/#221 review: expiry while running)
            registry.provide(name, FEATURE, sign_in=provider(cfg, licensed=lambda: live.grants(FEATURE)))


auth_extension = AuthEnterprise()
