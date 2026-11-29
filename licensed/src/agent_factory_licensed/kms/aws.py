# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""AWS KMS (ADR-0054): `GetPublicKey` and `Sign` over the JSON API, signed with SigV4.

Keys: ECC_NIST_P256 (signed with ECDSA_SHA_256) or RSA_2048/3072/4096 (RSASSA_PKCS1_V1_5_SHA_512). Only a digest
is sent (`MessageType: DIGEST`). The key is named by key id or ARN (`AGENT_FACTORY_KMS_KEY`); an alias works but
can be re-pointed, so pin its fingerprint (`AGENT_FACTORY_KMS_FINGERPRINT`).

Credentials, first found wins:
1. web identity (EKS IRSA, or any OIDC token): `AWS_ROLE_ARN` and `AWS_WEB_IDENTITY_TOKEN_FILE` → STS
   `AssumeRoleWithWebIdentity`, short-lived, renewed five minutes before they expire;
2. an access key: `AWS_ACCESS_KEY_ID` with `AWS_SECRET_ACCESS_KEY_FILE` (or `AWS_SECRET_ACCESS_KEY`), and
   `AWS_SESSION_TOKEN[_FILE]` for temporary ones.
The role or user needs only `kms:GetPublicKey` and `kms:Sign` on this one key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives.asymmetric import rsa

from agent_factory_licensed.kms import env as _env
from agent_factory_licensed.kms import sshsig
from agent_factory_licensed.kms.http import Http, KmsError, call

ALGORITHM = "AWS4-HMAC-SHA256"


# ------------------------------------------------------------------------ SigV4 --
def _sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _quote(s: str) -> str:
    return urllib.parse.quote(s, safe="-_.~")


def sigv4(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    region: str,
    service: str,
    access_key: str,
    secret_key: str,
    session_token: str | None,
    now: datetime,
) -> dict[str, str]:
    """The headers to add (`X-Amz-Date`, `Authorization`, and the session token) for an AWS SigV4 request.
    Pure: the time comes in. Every header passed is signed."""
    u = urllib.parse.urlsplit(url)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = amz_date[:8]
    add = {"X-Amz-Date": amz_date}
    if session_token:
        add["X-Amz-Security-Token"] = session_token
    signed = {k.lower(): " ".join(v.split()) for k, v in {**headers, **add, "Host": u.netloc}.items()}
    names = sorted(signed)
    query = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    canonical_query = "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(query))
    path = "/".join(_quote(seg) for seg in (u.path or "/").split("/")) or "/"
    canonical = "\n".join(
        [
            method,
            path,
            canonical_query,
            "".join(f"{n}:{signed[n]}\n" for n in names),
            ";".join(names),
            _sha256(body),
        ]
    )
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join([ALGORITHM, amz_date, scope, _sha256(canonical.encode())])
    key = _hmac(_hmac(_hmac(_hmac(f"AWS4{secret_key}".encode(), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    add["Authorization"] = (
        f"{ALGORITHM} Credential={access_key}/{scope}, SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return add


# ------------------------------------------------------------------ credentials --
@dataclass
class Credentials:
    access_key: str
    secret_key: str
    session_token: str | None = None
    expires: datetime | None = None


class CredentialSource:
    """Where AWS credentials come from; cached until five minutes before they expire."""

    def __init__(
        self,
        http: Http,
        region: str,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        sts_endpoint: str | None = None,
    ) -> None:
        self.http, self.region, self.env, self.clock, self.sleep = http, region, env, clock, sleep
        self.sts_endpoint = sts_endpoint or f"https://sts.{region}.amazonaws.com/"
        self._cached: Credentials | None = None

    def get(self) -> Credentials:
        c = self._cached
        if c is not None and (c.expires is None or c.expires - self.clock() > timedelta(minutes=5)):
            return c
        self._cached = self._fetch()
        return self._cached

    def _fetch(self) -> Credentials:
        role, token_file = _env.value("AWS_ROLE_ARN", self.env), _env.value("AWS_WEB_IDENTITY_TOKEN_FILE", self.env)
        if role and token_file:
            return self._web_identity(role, token_file)
        key = _env.value("AWS_ACCESS_KEY_ID", self.env)
        secret = _env.secret("AWS_SECRET_ACCESS_KEY", self.env)
        if key and secret:
            return Credentials(key, secret, _env.secret("AWS_SESSION_TOKEN", self.env))
        raise KmsError(
            "no AWS credentials: set AWS_ROLE_ARN and AWS_WEB_IDENTITY_TOKEN_FILE (workload identity), or "
            "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY_FILE"
        )

    def _web_identity(self, role: str, token_file: str) -> Credentials:
        from pathlib import Path

        try:
            token = Path(token_file).read_text().strip()
        except OSError as exc:
            raise KmsError(f"AWS_WEB_IDENTITY_TOKEN_FILE can't be read ({type(exc).__name__})") from exc
        form = urllib.parse.urlencode(
            {
                "Action": "AssumeRoleWithWebIdentity",
                "Version": "2011-06-15",
                "RoleArn": role,
                "RoleSessionName": "agent-factory-evidence",
                "WebIdentityToken": token,
                "DurationSeconds": "3600",
            }
        ).encode()
        out = call(
            self.http,
            "POST",
            self.sts_endpoint,
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            form,
            what="AWS STS AssumeRoleWithWebIdentity",
            sleep=self.sleep,
        )
        try:
            c = json.loads(out)["AssumeRoleWithWebIdentityResponse"]["AssumeRoleWithWebIdentityResult"]["Credentials"]
            exp = c["Expiration"]
            expires = (
                datetime.fromtimestamp(exp, UTC)
                if isinstance(exp, int | float)
                else datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
            )
            return Credentials(c["AccessKeyId"], c["SecretAccessKey"], c["SessionToken"], expires)
        except (ValueError, KeyError, TypeError) as exc:
            raise KmsError("AWS STS answered in a form that can't be read") from exc


# ------------------------------------------------------------------------- KMS --
def region_of(key: str, env: Mapping[str, str] | None = None) -> str:
    if key.startswith("arn:"):
        parts = key.split(":")
        if len(parts) > 3 and parts[3]:  # noqa: PLR2004 — arn:partition:service:region:…
            return parts[3]
    region = _env.value("AGENT_FACTORY_KMS_REGION", env) or _env.value("AWS_REGION", env)
    region = region or _env.value("AWS_DEFAULT_REGION", env)
    if not region:
        raise KmsError("AWS KMS: say which region (AGENT_FACTORY_KMS_REGION), or name the key by its ARN")
    return region


class AwsKms:
    kind = "aws-kms"

    def __init__(
        self,
        key: str,
        http: Http,
        env: Mapping[str, str] | None = None,
        endpoint: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        credentials: CredentialSource | None = None,
    ) -> None:
        self.key_ref = key
        self.region = region_of(key, env)
        self.endpoint = endpoint or f"https://kms.{self.region}.amazonaws.com/"
        self.http, self.clock, self.sleep = http, clock, sleep
        self.creds = credentials or CredentialSource(http, self.region, env, clock, sleep)

    def _call(self, target: str, payload: dict[str, object]) -> dict[str, object]:
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": f"TrentService.{target}"}

        def sign() -> dict[str, str]:
            c = self.creds.get()
            return sigv4(
                "POST",
                self.endpoint,
                headers,
                body,
                region=self.region,
                service="kms",
                access_key=c.access_key,
                secret_key=c.secret_key,
                session_token=c.session_token,
                now=self.clock(),
            )

        out = call(
            self.http, "POST", self.endpoint, headers, body, what=f"AWS KMS {target}", sleep=self.sleep, sign=sign
        )
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise KmsError(f"AWS KMS {target} answered in a form that can't be read") from exc
        if not isinstance(data, dict):
            raise KmsError(f"AWS KMS {target} answered in a form that can't be read")
        return data

    def public_key(self) -> tuple[sshsig.PublicKey, str]:
        data = self._call("GetPublicKey", {"KeyId": self.key_ref})
        if data.get("KeyUsage") not in (None, "SIGN_VERIFY"):
            raise KmsError(f"AWS KMS key {self.key_ref} is not a signing key (KeyUsage {data.get('KeyUsage')})")
        try:
            der = base64.b64decode(str(data["PublicKey"]), validate=True)
        except (KeyError, ValueError) as exc:
            raise KmsError("AWS KMS GetPublicKey returned no public key") from exc
        return sshsig.from_der(der), "sha512"

    def sign(self, digest: bytes, public: sshsig.PublicKey, rsa_hash: str) -> bytes:
        rsa_key = isinstance(public, rsa.RSAPublicKey)
        alg = f"RSASSA_PKCS1_V1_5_SHA_{rsa_hash[3:]}" if rsa_key else "ECDSA_SHA_256"
        data = self._call(
            "Sign",
            {
                "KeyId": self.key_ref,
                "Message": base64.b64encode(digest).decode(),
                "MessageType": "DIGEST",
                "SigningAlgorithm": alg,
            },
        )
        try:
            return base64.b64decode(str(data["Signature"]), validate=True)
        except (KeyError, ValueError) as exc:
            raise KmsError("AWS KMS Sign returned no signature") from exc
