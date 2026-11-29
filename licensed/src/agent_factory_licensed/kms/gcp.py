# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Google Cloud KMS (ADR-0054): `cryptoKeyVersions.getPublicKey` and `asymmetricSign` over REST.

The key is one key *version* (`projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>/cryptoKeyVersions/<n>`): a
version never changes, so its public key never does. Algorithms: EC_SIGN_P256_SHA256 and
RSA_SIGN_PKCS1_{2048,3072,4096}_SHA256 / _SHA512. Only a digest is sent, with its CRC32C checked both ways where
the API reports it.

Access token, first found wins:
1. a service account key: `GOOGLE_APPLICATION_CREDENTIALS` names its JSON file (a mounted secret); a signed JWT
   is exchanged for an access token scoped to Cloud KMS;
2. the workload's own identity (GKE Workload Identity, a VM's service account) from the metadata server.
The identity needs only `cloudkms.cryptoKeyVersions.viewPublicKey` and `…useToSign` on this key.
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

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from agent_factory_licensed.kms import env as _env
from agent_factory_licensed.kms import sshsig
from agent_factory_licensed.kms.http import Http, KmsError, call

API = "https://cloudkms.googleapis.com/v1/"
SCOPE = "https://www.googleapis.com/auth/cloudkms"
METADATA_IDENTITY_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
VERSION = re.compile(r"^projects/[^/]+/locations/[^/]+/keyRings/[^/]+/cryptoKeys/[^/]+/cryptoKeyVersions/\d+$")
ALGORITHMS = {
    "EC_SIGN_P256_SHA256": None,
    "RSA_SIGN_PKCS1_2048_SHA256": "sha256",
    "RSA_SIGN_PKCS1_3072_SHA256": "sha256",
    "RSA_SIGN_PKCS1_4096_SHA256": "sha256",
    "RSA_SIGN_PKCS1_4096_SHA512": "sha512",
}


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def crc32c(data: bytes) -> int:
    """CRC-32C (Castagnoli), as Cloud KMS checks a request's and a response's integrity."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 & -(crc & 1))
    return crc ^ 0xFFFFFFFF


class Token:
    """An OAuth access token for Cloud KMS, cached until five minutes before it expires."""

    def __init__(
        self,
        http: Http,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.http, self.env, self.clock, self.sleep = http, env, clock, sleep
        self._token: tuple[str, datetime] | None = None

    def get(self) -> str:
        if self._token and self._token[1] - self.clock() > timedelta(minutes=5):
            return self._token[0]
        token, ttl = self._fetch()
        self._token = (token, self.clock() + timedelta(seconds=ttl))
        return token

    def _fetch(self) -> tuple[str, int]:
        path = _env.value("GOOGLE_APPLICATION_CREDENTIALS", self.env)
        if path:
            return self._service_account(path)
        out = call(
            self.http,
            "GET",
            METADATA_IDENTITY_URL,
            {"Metadata-Flavor": "Google"},
            None,
            what="Google metadata server token",
            sleep=self.sleep,
        )
        return _token_of(out, "the metadata server")

    def _service_account(self, path: str) -> tuple[str, int]:
        try:
            info = json.loads(Path(path).read_text())
            email, key_pem = info["client_email"], info["private_key"]
            token_uri = info.get("token_uri") or "https://oauth2.googleapis.com/token"
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise KmsError("GOOGLE_APPLICATION_CREDENTIALS doesn't name a readable service account key") from exc
        if not str(token_uri).startswith("https://"):
            raise KmsError("the service account key's token_uri is not https")
        try:
            key = serialization.load_pem_private_key(key_pem.encode(), password=None)
        except (ValueError, TypeError) as exc:
            raise KmsError("the service account key's private key can't be read") from exc
        if not isinstance(key, rsa.RSAPrivateKey):
            raise KmsError("the service account key is not an RSA key")
        now = int(self.clock().timestamp())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = _b64url(
            json.dumps({"iss": email, "scope": SCOPE, "aud": token_uri, "iat": now, "exp": now + 3600}).encode()
        )
        sig = key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        form = urllib.parse.urlencode(
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": f"{header}.{claims}.{_b64url(sig)}",
            }
        ).encode()
        out = call(
            self.http,
            "POST",
            str(token_uri),
            {"Content-Type": "application/x-www-form-urlencoded"},
            form,
            what="Google OAuth token",
            sleep=self.sleep,
        )
        return _token_of(out, "Google OAuth")


def _token_of(body: bytes, where: str) -> tuple[str, int]:
    try:
        data = json.loads(body)
        return str(data["access_token"]), int(data.get("expires_in", 3600))
    except (ValueError, KeyError, TypeError) as exc:
        raise KmsError(f"{where} returned no access token") from exc


class GcpKms:
    kind = "gcp-kms"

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
        if not VERSION.match(key):
            raise KmsError(
                "Cloud KMS: name one key version, projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>/"
                "cryptoKeyVersions/<n>"
            )
        self.key_ref = key
        self.api = endpoint.rstrip("/") + "/" if endpoint else API
        self.http, self.sleep = http, sleep
        self.token = token or Token(http, env, clock, sleep)

    def _call(self, method: str, suffix: str, payload: dict[str, object] | None) -> dict[str, object]:
        url = self.api + self.key_ref + suffix
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"}
        out = call(
            self.http,
            method,
            url,
            headers,
            body,
            what=f"Cloud KMS {suffix.lstrip('/:')}",
            sleep=self.sleep,
            sign=lambda: {"Authorization": f"Bearer {self.token.get()}"},
        )
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise KmsError("Cloud KMS answered in a form that can't be read") from exc
        if not isinstance(data, dict):
            raise KmsError("Cloud KMS answered in a form that can't be read")
        return data

    def public_key(self) -> tuple[sshsig.PublicKey, str]:
        data = self._call("GET", "/publicKey", None)
        alg = str(data.get("algorithm", ""))
        if alg not in ALGORITHMS:
            raise KmsError(f"Cloud KMS key algorithm {alg or 'unknown'} can't sign evidence (use EC_SIGN_P256_SHA256)")
        pem = str(data.get("pem", "")).encode()
        if "pemCrc32c" in data and int(str(data["pemCrc32c"])) != crc32c(pem):
            raise KmsError("Cloud KMS public key failed its integrity check")
        try:
            key = serialization.load_pem_public_key(pem)
        except ValueError as exc:
            raise KmsError("Cloud KMS returned a public key that can't be read") from exc
        return sshsig.accepted(key), ALGORITHMS[alg] or "sha512"

    def sign(self, digest: bytes, public: sshsig.PublicKey, rsa_hash: str) -> bytes:
        field = "sha256" if not isinstance(public, rsa.RSAPublicKey) else rsa_hash
        data = self._call(
            "POST",
            ":asymmetricSign",
            {"digest": {field: base64.b64encode(digest).decode()}, "digestCrc32c": str(crc32c(digest))},
        )
        if data.get("verifiedDigestCrc32c") is False:
            raise KmsError("Cloud KMS didn't receive the digest intact")
        try:
            sig = base64.b64decode(str(data["signature"]), validate=True)
        except (KeyError, ValueError) as exc:
            raise KmsError("Cloud KMS asymmetricSign returned no signature") from exc
        if "signatureCrc32c" in data and int(str(data["signatureCrc32c"])) != crc32c(sig):
            raise KmsError("Cloud KMS signature failed its integrity check")
        if data.get("name") not in (None, self.key_ref):
            raise KmsError("Cloud KMS signed with another key version than the one named")
        return sig
