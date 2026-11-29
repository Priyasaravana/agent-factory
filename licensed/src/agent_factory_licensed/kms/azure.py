# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Azure Key Vault and Managed HSM (ADR-0054): get the key and `sign` over REST (api-version 7.4).

The key is one key *version*: `https://<vault>.vault.azure.net/keys/<name>/<version>` (or a Managed HSM,
`…managedhsm.azure.net`). Keys: EC P-256 (signed ES256) or RSA 2048+ (signed RS512). Only a digest is sent.

Access token for `https://vault.azure.net` (Managed HSM: `https://managedhsm.azure.net`), first found wins:
1. workload identity: `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_FEDERATED_TOKEN_FILE` (AKS);
2. a client secret: `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET_FILE` (or `AZURE_CLIENT_SECRET`);
3. the managed identity from the instance metadata service (`AZURE_CLIENT_ID` picks a user-assigned one).
The identity needs only the `sign` and `get` key permissions (Key Vault Crypto User) on this key.
"""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import ec, rsa

from agent_factory_licensed.kms import env as _env
from agent_factory_licensed.kms import sshsig
from agent_factory_licensed.kms.http import Http, KmsError, call

API_VERSION = "7.4"
IMDS = "http://169.254.169.254/metadata/identity/oauth2/token"
KEY_URL = re.compile(
    r"^https://(?P<host>[a-z0-9-]+\.(?:vault\.azure\.net|managedhsm\.azure\.net))/keys/[A-Za-z0-9-]+/[0-9a-f]{32}$"
)


def _unb64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


class Token:
    def __init__(
        self,
        http: Http,
        resource: str,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.http, self.resource, self.env, self.clock, self.sleep = http, resource, env, clock, sleep
        self._token: tuple[str, datetime] | None = None

    def get(self) -> str:
        if self._token and self._token[1] - self.clock() > timedelta(minutes=5):
            return self._token[0]
        token, ttl = self._fetch()
        self._token = (token, self.clock() + timedelta(seconds=ttl))
        return token

    def _fetch(self) -> tuple[str, int]:
        tenant, client = _env.value("AZURE_TENANT_ID", self.env), _env.value("AZURE_CLIENT_ID", self.env)
        federated = _env.value("AZURE_FEDERATED_TOKEN_FILE", self.env)
        if tenant and client and federated:
            try:
                assertion = Path(federated).read_text().strip()
            except OSError as exc:
                raise KmsError(f"AZURE_FEDERATED_TOKEN_FILE can't be read ({type(exc).__name__})") from exc
            return self._entra(
                tenant,
                {
                    "client_id": client,
                    "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                    "client_assertion": assertion,
                },
            )
        secret = _env.secret("AZURE_CLIENT_SECRET", self.env)
        if tenant and client and secret:
            return self._entra(tenant, {"client_id": client, "client_secret": secret})
        query = {"api-version": "2018-02-01", "resource": self.resource}
        if client:
            query["client_id"] = client
        out = call(
            self.http,
            "GET",
            f"{IMDS}?{urllib.parse.urlencode(query)}",
            {"Metadata": "true"},
            None,
            what="Azure managed identity token",
            sleep=self.sleep,
        )
        return _token_of(out, "the Azure instance metadata service")

    def _entra(self, tenant: str, fields: dict[str, str]) -> tuple[str, int]:
        if not re.fullmatch(r"[A-Za-z0-9.-]+", tenant):
            raise KmsError("AZURE_TENANT_ID is not a tenant id or domain")
        authority = (_env.value("AZURE_AUTHORITY_HOST", self.env) or "https://login.microsoftonline.com").rstrip("/")
        if not authority.startswith("https://"):
            raise KmsError("AZURE_AUTHORITY_HOST must be https")
        form = urllib.parse.urlencode(
            {**fields, "grant_type": "client_credentials", "scope": f"{self.resource}/.default"}
        ).encode()
        out = call(
            self.http,
            "POST",
            f"{authority}/{tenant}/oauth2/v2.0/token",
            {"Content-Type": "application/x-www-form-urlencoded"},
            form,
            what="Microsoft Entra token",
            sleep=self.sleep,
        )
        return _token_of(out, "Microsoft Entra")


def _token_of(body: bytes, where: str) -> tuple[str, int]:
    try:
        data = json.loads(body)
        return str(data["access_token"]), int(data.get("expires_in", 3600))
    except (ValueError, KeyError, TypeError) as exc:
        raise KmsError(f"{where} returned no access token") from exc


class AzureKeyVault:
    kind = "azure-key-vault"

    def __init__(
        self,
        key: str,
        http: Http,
        env: Mapping[str, str] | None = None,
        endpoint: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        token: Token | None = None,
    ) -> None:
        m = KEY_URL.match(key.rstrip("/"))
        if not m:
            raise KmsError(
                "Azure Key Vault: name one key version, https://<vault>.vault.azure.net/keys/<name>/<version>"
            )
        self.key_ref = key.rstrip("/")
        # `endpoint` (tests, an emulator) replaces the vault's address; the key's path stays as named
        self.base = endpoint.rstrip("/") + self.key_ref[len(f"https://{m['host']}") :] if endpoint else self.key_ref
        hsm = m["host"].endswith(".managedhsm.azure.net")  # KEY_URL already pins the whole host
        resource = "https://managedhsm.azure.net" if hsm else "https://vault.azure.net"
        self.http, self.sleep = http, sleep
        self.token = token or Token(http, resource, env, clock, sleep)

    def _call(self, method: str, suffix: str, payload: dict[str, object] | None) -> dict[str, object]:
        url = f"{self.base}{suffix}?api-version={API_VERSION}"
        body = json.dumps(payload).encode() if payload is not None else None
        out = call(
            self.http,
            method,
            url,
            {"Content-Type": "application/json"},
            body,
            what=f"Azure Key Vault {suffix.lstrip('/') or 'get key'}",
            sleep=self.sleep,
            sign=lambda: {"Authorization": f"Bearer {self.token.get()}"},
        )
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise KmsError("Azure Key Vault answered in a form that can't be read") from exc
        if not isinstance(data, dict):
            raise KmsError("Azure Key Vault answered in a form that can't be read")
        return data

    def public_key(self) -> tuple[sshsig.PublicKey, str]:
        data = self._call("GET", "", None)
        jwk = data.get("key")
        if not isinstance(jwk, dict):
            raise KmsError("Azure Key Vault returned no key")
        ops = jwk.get("key_ops")
        if isinstance(ops, list) and "sign" not in ops:
            raise KmsError("the Azure Key Vault key doesn't allow sign")
        kty = str(jwk.get("kty", ""))
        try:
            if kty in ("EC", "EC-HSM"):
                if jwk.get("crv") != "P-256":
                    raise sshsig.KeyRefused(f"only P-256 keys sign evidence, not {jwk.get('crv')}")
                x, y = (int.from_bytes(_unb64url(str(jwk[k])), "big") for k in ("x", "y"))
                key: object = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
            elif kty in ("RSA", "RSA-HSM"):
                n, e = (int.from_bytes(_unb64url(str(jwk[k])), "big") for k in ("n", "e"))
                key = rsa.RSAPublicNumbers(e, n).public_key()
            else:
                raise sshsig.KeyRefused(f"Azure key type {kty or 'unknown'} can't sign evidence")
        except (KeyError, ValueError) as exc:
            if isinstance(exc, sshsig.KeyRefused):
                raise
            raise KmsError("Azure Key Vault returned a key that can't be read") from exc
        return sshsig.accepted(key), "sha512"

    def sign(self, digest: bytes, public: sshsig.PublicKey, rsa_hash: str) -> bytes:
        rsa_key = isinstance(public, rsa.RSAPublicKey)
        alg = f"RS{rsa_hash[3:]}" if rsa_key else "ES256"
        data = self._call("POST", "/sign", {"alg": alg, "value": _b64url(digest)})
        if data.get("kid") not in (None, self.key_ref):
            raise KmsError("Azure Key Vault signed with another key version than the one named")
        try:
            raw = _unb64url(str(data["value"]))
        except (KeyError, ValueError) as exc:
            raise KmsError("Azure Key Vault sign returned no signature") from exc
        return raw if rsa_key else sshsig.ecdsa_der_from_raw(raw)
