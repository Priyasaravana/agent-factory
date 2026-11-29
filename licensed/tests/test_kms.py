# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Evidence signed with a key in the customer's KMS (ADR-0054), against fake AWS KMS, Cloud KMS and Key Vault APIs
that hold real keys. What this proves: the signature is an ordinary SSHSIG the core and the standalone verifier
accept with the public key alone; only a digest leaves the factory; signing fails closed (no licence, the KMS
unreachable, a key that isn't the pinned or cached one, a reply that doesn't check); trust never needs the KMS."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_factory import extensions, signing
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import agent_factory_licensed as edition
from agent_factory_licensed import kms, licence
from agent_factory_licensed.kms import aws, azure, gcp, http, sshsig

ROOT = Path(__file__).resolve().parents[2]
AWS_KEY = "arn:aws:kms:eu-west-2:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"
GCP_KEY = "projects/p/locations/europe-west2/keyRings/factory/cryptoKeys/evidence/cryptoKeyVersions/1"
AZ_KEY = "https://factory-kv.vault.azure.net/keys/evidence/0123456789abcdef0123456789abcdef"
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _verifier():
    spec = importlib.util.spec_from_file_location("verify_evidence_kms", ROOT / "scripts" / "verify-evidence.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["verify_evidence_kms"] = mod
    spec.loader.exec_module(mod)
    return mod


V = _verifier()


class Lic:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    def grants(self, feature: str) -> bool:
        return self.ok and feature == "kms"

    def why_not(self, feature: str) -> str:
        return "the licence expired on 2026-11-01"


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


# ------------------------------------------------------------------ fake KMSs --
class FakeKms:
    """One fake cloud: answers the provider's real request shapes, signs digests with a real private key, records
    every request, and can be made to fail."""

    def __init__(self, provider: str, key_type: str = "ec") -> None:
        self.provider = provider
        self.private: ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey = (
            ec.generate_private_key(ec.SECP256R1()) if key_type == "ec" else rsa.generate_private_key(65537, 3072)
        )
        self.requests: list[tuple[str, str, dict[str, str], bytes | None]] = []
        self.fail: list[int | Exception] = []  # served before the real answer, one per request
        self.wrong_signature = False

    @property
    def is_rsa(self) -> bool:
        return isinstance(self.private, rsa.RSAPrivateKey)

    def public(self):
        return self.private.public_key()

    def _sign(self, digest: bytes, h: str = "sha256") -> bytes:
        key = ec.generate_private_key(ec.SECP256R1()) if self.wrong_signature and not self.is_rsa else self.private
        if isinstance(key, rsa.RSAPrivateKey):
            alg = hashes.SHA512() if h == "sha512" else hashes.SHA256()
            return key.sign(digest, padding.PKCS1v15(), utils.Prehashed(alg))
        return key.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        self.requests.append((method, url, dict(headers), body))
        if self.fail:
            f = self.fail.pop(0)
            if isinstance(f, Exception):
                raise f
            return f, json.dumps({"__type": "KMSInternalException", "message": "try later"}).encode()
        return getattr(self, f"_{self.provider}")(method, url, headers, body)

    # AWS KMS JSON API
    def _aws(self, method, url, headers, body):
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDTEST/20261128/eu-west-2/kms/")
        target, req = headers["X-Amz-Target"], json.loads(body)
        assert req["KeyId"] == AWS_KEY
        der = self.public().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        if target == "TrentService.GetPublicKey":
            return 200, json.dumps({"PublicKey": base64.b64encode(der).decode(), "KeyUsage": "SIGN_VERIFY"}).encode()
        assert target == "TrentService.Sign" and req["MessageType"] == "DIGEST"
        h = "sha512" if req["SigningAlgorithm"].endswith("512") else "sha256"
        sig = self._sign(base64.b64decode(req["Message"]), h)
        return 200, json.dumps({"Signature": base64.b64encode(sig).decode(), "KeyId": AWS_KEY}).encode()

    # Cloud KMS REST
    def _gcp(self, method, url, headers, body):
        if url.startswith("https://oauth2.googleapis.com/") or "metadata.google.internal" in url:
            return 200, json.dumps({"access_token": "ya29.test", "expires_in": 3600}).encode()
        assert headers["Authorization"] == "Bearer ya29.test"
        if url.endswith("/publicKey"):
            pem = self.public().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            alg = "RSA_SIGN_PKCS1_4096_SHA512" if self.is_rsa else "EC_SIGN_P256_SHA256"
            return 200, json.dumps({"pem": pem.decode(), "algorithm": alg, "pemCrc32c": str(gcp.crc32c(pem))}).encode()
        assert url.endswith(":asymmetricSign")
        req = json.loads(body)
        ((h, d),) = req["digest"].items()
        digest = base64.b64decode(d)
        assert int(req["digestCrc32c"]) == gcp.crc32c(digest)
        sig = self._sign(digest, h)
        out = {"signature": base64.b64encode(sig).decode(), "signatureCrc32c": str(gcp.crc32c(sig))}
        return 200, json.dumps({**out, "verifiedDigestCrc32c": True, "name": GCP_KEY}).encode()

    # Key Vault REST
    def _azure(self, method, url, headers, body):
        if "login.microsoftonline.com" in url or "169.254.169.254" in url:
            return 200, json.dumps({"access_token": "eyJ.test", "expires_in": 3600}).encode()
        assert headers["Authorization"] == "Bearer eyJ.test" and "api-version=7.4" in url
        if method == "GET":
            n = self.public().public_numbers()
            if self.is_rsa:
                jwk = {"kty": "RSA-HSM", "n": _b64url(n.n.to_bytes(384, "big")), "e": _b64url(n.e.to_bytes(3, "big"))}
            else:
                jwk = {
                    "kty": "EC",
                    "crv": "P-256",
                    "x": _b64url(n.x.to_bytes(32, "big")),
                    "y": _b64url(n.y.to_bytes(32, "big")),
                }
            return 200, json.dumps({"key": {**jwk, "kid": AZ_KEY, "key_ops": ["sign", "verify"]}}).encode()
        req = json.loads(body)
        digest = base64.urlsafe_b64decode(req["value"] + "==")
        sig = self._sign(digest, "sha512" if req["alg"] == "RS512" else "sha256")
        if not self.is_rsa:
            r, s = utils.decode_dss_signature(sig)
            sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return 200, json.dumps({"kid": AZ_KEY, "value": _b64url(sig)}).encode()


ENV = {
    "aws": {"AWS_ACCESS_KEY_ID": "AKIDTEST", "AWS_SECRET_ACCESS_KEY": "secret-test-value"},
    "gcp": {},
    "azure": {
        "AZURE_TENANT_ID": "contoso.onmicrosoft.com",
        "AZURE_CLIENT_ID": "app-id",
        "AZURE_CLIENT_SECRET": "s3cr3t",
    },
}
KEYS = {"aws": AWS_KEY, "gcp": GCP_KEY, "azure": AZ_KEY}


def _service(provider: str, fake: FakeKms, env: dict[str, str] | None = None, sleep=lambda s: None):
    e = {**ENV[provider], **(env or {})}
    clock = lambda: NOW  # noqa: E731
    if provider == "aws":
        return aws.AwsKms(AWS_KEY, fake, e, clock=clock, sleep=sleep)
    if provider == "gcp":
        return gcp.GcpKms(GCP_KEY, fake, e, clock=clock, sleep=sleep)
    return azure.AzureKeyVault(AZ_KEY, fake, e, clock=clock, sleep=sleep)


def _signer(tmp_path, provider="aws", key_type="ec", lic=None, **kw):
    fake = FakeKms(provider, key_type)
    return kms.KmsSigner(tmp_path, _service(provider, fake), lic or Lic(), **kw), fake


PROVIDERS = [(p, t) for p in ("aws", "gcp", "azure") for t in ("ec", "rsa")]


# --------------------------------------------------------------- the signature --
@pytest.mark.parametrize(("provider", "key_type"), PROVIDERS)
def test_a_kms_signature_is_an_sshsig_the_core_and_the_verifier_accept(tmp_path, provider, key_type):
    s, fake = _signer(tmp_path, provider, key_type)
    manifest = b'{"files": []}\n'
    text = s.sign(manifest)
    c = signing.check(manifest, text, s.trusted())
    assert c.ok, c.reason
    assert c.signer == signing.fingerprint(s.public_blob())
    assert signing.key_type(s.public_blob()) == ("ssh-rsa" if key_type == "rsa" else "ecdsa-sha2-nistp256")
    sig = V.parse_signature(text)
    assert V.signature_valid(manifest, text, sig, "cryptography") == (True, "cryptography")
    assert V.signature_valid(manifest + b" ", text, sig, "cryptography")[0] is False
    assert not signing.check(manifest + b" ", text, s.trusted()).ok  # tampering fails


@pytest.mark.parametrize(("provider", "key_type"), PROVIDERS)
def test_only_a_digest_leaves_the_factory(tmp_path, provider, key_type):
    s, fake = _signer(tmp_path, provider, key_type)
    manifest = b'{"run": "a-very-distinctive-manifest-body-1f3e"}\n'
    s.sign(manifest)
    sent = b"".join(b or b"" for *_, b in fake.requests) + "".join(u for _, u, _, _ in fake.requests).encode()
    assert b"distinctive" not in sent and base64.b64encode(manifest) not in sent
    assert hashlib.sha512(manifest).digest() not in sent  # not even SSHSIG's inner hash: only its own digest


def test_a_bundle_signed_in_the_kms_verifies_with_the_standalone_verifier(tmp_path):
    from agent_factory import evidence

    s, _ = _signer(tmp_path / "data", "aws", "ec")
    folder = tmp_path / "bundle" / "c1"
    folder.mkdir(parents=True)
    (folder / "events.jsonl").write_text('{"e": 1}\n')
    manifest = evidence.build_manifest(folder, {"run": {"id": "c1"}}, NOW)
    evidence.write_manifest(folder, manifest)
    (folder / evidence.SIGNATURE).write_text(s.sign((folder / evidence.MANIFEST).read_bytes()))
    fp = signing.fingerprint(s.public_blob())
    r = V.check(folder, fingerprints=[fp], tool="cryptography")
    assert r.code == V.OK, list(r.lines())
    r = V.check(folder, trusted=V.keys_from_text(signing.public_line(s.public_blob())), tool="cryptography")
    assert r.code == V.OK, list(r.lines())
    (folder / "events.jsonl").write_text('{"e": 2}\n')
    assert V.check(folder, fingerprints=[fp], tool="cryptography").code == V.FAILED


# ---------------------------------------------------------------- fail closed --
def test_a_lapsed_licence_signs_nothing(tmp_path):
    s, fake = _signer(tmp_path, lic=Lic(ok=False))
    with pytest.raises(kms.KmsError, match="licence expired"):
        s.sign(b"m")
    assert not [r for r in fake.requests if r[2].get("X-Amz-Target") == "TrentService.Sign"]


def test_an_unreachable_kms_is_retried_then_fails_closed(tmp_path):
    slept: list[float] = []
    fake = FakeKms("aws")
    s = kms.KmsSigner(tmp_path, _service("aws", fake, sleep=slept.append), Lic())
    s.public_blob()
    fake.fail = [http.Transient("connection refused"), 503, 500]
    with pytest.raises(kms.KmsError, match=r"after 3 tries"):
        s.sign(b"m")
    assert slept == list(http.BACKOFF)
    fake.fail = [429]  # throttled once: the next try signs
    assert signing.check(b"m", s.sign(b"m"), s.trusted()).ok


def test_a_refusal_is_not_retried_and_names_the_reason(tmp_path):
    fake = FakeKms("aws")
    s = kms.KmsSigner(tmp_path, _service("aws", fake), Lic())
    s.public_blob()
    n = len(fake.requests)
    fake.fail = [403]
    with pytest.raises(kms.KmsError, match=r"HTTP 403 \(KMSInternalException: try later\)"):
        s.sign(b"m")
    assert len(fake.requests) == n + 1


def test_a_reply_signed_by_another_key_is_refused_before_anything_is_written(tmp_path):
    s, fake = _signer(tmp_path)
    fake.wrong_signature = True
    with pytest.raises(kms.KmsError, match="doesn't check"):
        s.sign(b"m")


def test_the_pinned_fingerprint_must_be_the_kms_key(tmp_path):
    s, _ = _signer(tmp_path, pin="SHA256:not-this-key")
    with pytest.raises(kms.KmsError, match="not the pinned"):
        s.sign(b"m")
    good, fake = _signer(tmp_path / "b")
    pinned = kms.KmsSigner(tmp_path / "b", _service("aws", fake), Lic(), pin=signing.fingerprint(good.public_blob()))
    assert signing.check(b"m", pinned.sign(b"m"), pinned.trusted()).ok


def test_a_key_the_kms_swaps_under_the_same_name_stops_signing(tmp_path):
    first, _ = _signer(tmp_path)
    first.sign(b"m")
    swapped, _ = _signer(tmp_path)  # another key behind the same name (an alias re-pointed, a changed cache)
    with pytest.raises(kms.KmsError, match="signing stopped"):
        swapped.sign(b"m")


@pytest.mark.parametrize("key_type", ["p384", "rsa1024", "ed25519"])
def test_keys_the_format_does_not_accept_are_refused(tmp_path, key_type):
    private = {
        "p384": lambda: ec.generate_private_key(ec.SECP384R1()),
        "rsa1024": lambda: rsa.generate_private_key(65537, 1024),
        "ed25519": Ed25519PrivateKey.generate,
    }[key_type]()
    der = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    with pytest.raises(sshsig.KeyRefused):
        sshsig.from_der(der)


# --------------------------------------------------------------------- trust --
def test_trust_never_needs_the_kms_and_takes_earlier_keys_only_when_named(tmp_path):
    local = signing.LocalSigner(tmp_path)
    local.sign(b"before the switch")  # makes the local key
    s, fake = _signer(tmp_path)
    s.sign(b"m")
    kms_blob = s.public_blob()
    fake.fail = [http.Transient("down")] * 50
    cold = kms.KmsSigner(tmp_path, _service("aws", fake), Lic())  # a new process, the KMS unreachable
    assert cold.trusted() == {kms_blob}  # the local key is not trusted unless named
    assert cold.public_blob() == kms_blob  # from the cache
    named = kms.KmsSigner(
        tmp_path, _service("aws", fake), Lic(), also_trust=(signing.fingerprint(local.public_blob()),)
    )
    assert named.trusted() == {kms_blob, local.public_blob()}


def test_rotation_keeps_the_old_kms_key_trusted_when_named(tmp_path):
    old, _ = _signer(tmp_path)
    sig = old.sign(b"sealed last month")
    old_fp = signing.fingerprint(old.public_blob())
    fake = FakeKms("gcp")
    new = kms.KmsSigner(tmp_path, _service("gcp", fake), Lic(), also_trust=(old_fp,))
    assert signing.check(b"sealed last month", sig, new.trusted()).ok
    assert not signing.check(
        b"sealed last month", sig, kms.KmsSigner(tmp_path, _service("gcp", fake), Lic()).trusted()
    ).ok


# ----------------------------------------------------------- the providers --
def test_sigv4_matches_the_aws_documentation_example():
    h = aws.sigv4(
        "GET",
        "https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08",
        {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
        b"",
        region="us-east-1",
        service="iam",
        access_key="AKIDEXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        session_token=None,
        now=datetime(2015, 8, 30, 12, 36, tzinfo=UTC),
    )
    assert h["Authorization"].endswith("Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7")


def test_aws_web_identity_gets_short_lived_credentials_from_sts(tmp_path):
    token = tmp_path / "token"
    token.write_text("eyJ.web-identity")
    calls = []

    def sts(method, url, headers, body):
        calls.append((url, body))
        creds = {
            "AccessKeyId": "ASIATEMP",
            "SecretAccessKey": "temp-secret",
            "SessionToken": "tok",
            "Expiration": NOW.timestamp() + 3600,
        }
        result = {"AssumeRoleWithWebIdentityResult": {"Credentials": creds}}
        return 200, json.dumps({"AssumeRoleWithWebIdentityResponse": result}).encode()

    env = {"AWS_ROLE_ARN": "arn:aws:iam::111122223333:role/evidence", "AWS_WEB_IDENTITY_TOKEN_FILE": str(token)}
    src = aws.CredentialSource(sts, "eu-west-2", env, clock=lambda: NOW)
    c = src.get()
    assert (c.access_key, c.session_token) == ("ASIATEMP", "tok") and src.get() is c and len(calls) == 1
    url, body = calls[0]
    assert url == "https://sts.eu-west-2.amazonaws.com/" and "eyJ.web-identity" not in url
    assert urllib.parse.parse_qs(body.decode())["Action"] == ["AssumeRoleWithWebIdentity"]


def test_aws_secrets_come_from_files_never_the_url(tmp_path):
    secret = tmp_path / "aws_secret"
    secret.write_text("from-a-file\n")
    fake = FakeKms("aws")
    svc = aws.AwsKms(
        AWS_KEY, fake, {"AWS_ACCESS_KEY_ID": "AKIDTEST", "AWS_SECRET_ACCESS_KEY_FILE": str(secret)}, clock=lambda: NOW
    )
    kms.KmsSigner(tmp_path, svc, Lic()).sign(b"m")
    assert all("from-a-file" not in u and "from-a-file" not in json.dumps(h) for _, u, h, _ in fake.requests)


def test_gcp_uses_a_service_account_key_file_or_the_metadata_server(tmp_path):
    sa = rsa.generate_private_key(65537, 2048)
    pem = sa.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (tmp_path / "sa.json").write_text(
        json.dumps({"client_email": "f@p.iam.gserviceaccount.com", "private_key": pem.decode()})
    )
    fake = FakeKms("gcp")
    svc = gcp.GcpKms(GCP_KEY, fake, {"GOOGLE_APPLICATION_CREDENTIALS": str(tmp_path / "sa.json")}, clock=lambda: NOW)
    kms.KmsSigner(tmp_path, svc, Lic()).sign(b"m")
    token_calls = [r for r in fake.requests if r[1].startswith("https://oauth2.googleapis.com/")]
    assert len(token_calls) == 1  # cached for the rest
    assertion = urllib.parse.parse_qs(token_calls[0][3].decode())["assertion"][0]
    header, claims, sig = assertion.split(".")
    sa.public_key().verify(
        base64.urlsafe_b64decode(sig + "=="), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256()
    )
    assert json.loads(base64.urlsafe_b64decode(claims + "=="))["scope"] == gcp.SCOPE
    fake2 = FakeKms("gcp")
    kms.KmsSigner(tmp_path / "b", gcp.GcpKms(GCP_KEY, fake2, {}, clock=lambda: NOW), Lic()).sign(b"m")
    assert fake2.requests[0][1] == gcp.METADATA_IDENTITY_URL and fake2.requests[0][2]["Metadata-Flavor"] == "Google"


def test_gcp_names_one_key_version_and_checks_integrity(tmp_path):
    with pytest.raises(kms.KmsError, match="one key version"):
        gcp.GcpKms("projects/p/locations/l/keyRings/r/cryptoKeys/k", FakeKms("gcp"))
    assert gcp.crc32c(b"123456789") == 0xE3069283  # the standard check value


@pytest.mark.parametrize(
    ("env", "where"),
    [
        (
            {"AZURE_TENANT_ID": "t1", "AZURE_CLIENT_ID": "c", "AZURE_CLIENT_SECRET": "s"},
            "login.microsoftonline.com/t1/",
        ),
        ({}, "169.254.169.254"),
    ],
)
def test_azure_gets_a_token_by_client_secret_or_managed_identity(tmp_path, env, where):
    fake = FakeKms("azure")
    svc = azure.AzureKeyVault(AZ_KEY, fake, env, clock=lambda: NOW)
    kms.KmsSigner(tmp_path, svc, Lic()).sign(b"m")
    assert where in fake.requests[0][1]
    assert all("s3cr3t" not in u for _, u, _, _ in fake.requests)


def test_azure_workload_identity_sends_the_federated_token_as_an_assertion(tmp_path):
    (tmp_path / "fed").write_text("eyJ.federated")
    fake = FakeKms("azure")
    env = {"AZURE_TENANT_ID": "t1", "AZURE_CLIENT_ID": "c", "AZURE_FEDERATED_TOKEN_FILE": str(tmp_path / "fed")}
    kms.KmsSigner(tmp_path, azure.AzureKeyVault(AZ_KEY, fake, env, clock=lambda: NOW), Lic()).sign(b"m")
    form = urllib.parse.parse_qs(fake.requests[0][3].decode())
    assert form["client_assertion"] == ["eyJ.federated"] and form["scope"] == ["https://vault.azure.net/.default"]


def test_azure_names_one_key_version_on_a_vault(tmp_path):
    for bad in (
        "https://evil.example/keys/evidence/0123456789abcdef0123456789abcdef",
        "https://kv.vault.azure.net/keys/evidence",
    ):
        with pytest.raises(kms.KmsError, match="one key version"):
            azure.AzureKeyVault(bad, FakeKms("azure"))


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://kms.eu-west-2.amazonaws.com/", True),
        ("http://169.254.169.254/metadata/identity/oauth2/token", True),
        ("http://127.0.0.1:4566/", True),
        ("http://kms.example.com/", False),
        ("file:///etc/passwd", False),
    ],
)
def test_the_kms_is_reached_over_https_only(url, ok):
    if ok:
        assert http.check_url(url) == url
    else:
        with pytest.raises(kms.KmsError, match="https only"):
            http.check_url(url)


# --------------------------------------------------------------- the edition --
def _registry(issuer, features, env):
    key = licence.issue(issuer, "Acme Ltd", list(features), datetime.now(UTC).date().replace(year=2030))
    ext = edition.Enterprise(lambda: licence.check(key, [licence._raw_public(issuer)]))

    class EP:
        name = "licensed"

        def load(self):
            return ext

    return extensions.load([EP()])


def test_the_kms_feature_registers_the_signer_the_core_uses_only_when_named(tmp_path, monkeypatch):
    issuer = Ed25519PrivateKey.generate()
    for k, v in {"AGENT_FACTORY_KMS_PROVIDER": "aws", "AGENT_FACTORY_KMS_KEY": AWS_KEY, **ENV["aws"]}.items():
        monkeypatch.setenv(k, v)
    reg = _registry(issuer, ["kms"], {})
    assert ("kms", "loaded") in [(e.name, e.status) for e in reg.loaded]
    monkeypatch.setattr(extensions, "_active", reg)
    monkeypatch.delenv(signing.SIGNER_ENV, raising=False)
    assert isinstance(signing.signer_for(tmp_path), signing.LocalSigner)  # installed, not named: the local key
    monkeypatch.setenv(signing.SIGNER_ENV, "kms")
    s = signing.signer_for(tmp_path)
    assert isinstance(s, kms.KmsSigner) and s.kind == "aws-kms" and s.key_ref == AWS_KEY
    assert signing.signer_for(tmp_path) is s  # one per data folder: the key is fetched once


def test_a_kms_signer_that_is_not_set_up_is_unavailable_with_its_reason(tmp_path, monkeypatch):
    issuer = Ed25519PrivateKey.generate()
    monkeypatch.delenv("AGENT_FACTORY_KMS_PROVIDER", raising=False)
    reg = _registry(issuer, ["kms"], {})
    monkeypatch.setattr(extensions, "_active", reg)
    monkeypatch.setenv(signing.SIGNER_ENV, "kms")
    with pytest.raises(signing.SignerUnavailable, match="AGENT_FACTORY_KMS_PROVIDER"):
        signing.signer_for(tmp_path)
    assert signing.trusted_keys(tmp_path) == set()


def test_without_the_feature_the_signer_is_refused_and_never_falls_back(tmp_path, monkeypatch):
    issuer = Ed25519PrivateKey.generate()
    reg = _registry(issuer, ["siem"], {})
    assert ("kms", "refused") in [(e.name, e.status) for e in reg.loaded]
    monkeypatch.setattr(extensions, "_active", reg)
    monkeypatch.setenv(signing.SIGNER_ENV, "kms")
    with pytest.raises(signing.SignerUnavailable):
        signing.signer_for(tmp_path)
    assert not (tmp_path / "keys" / "evidence" / "signing_key").exists()  # no local key made instead
