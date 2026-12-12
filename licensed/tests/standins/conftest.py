# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Acceptance against real, independent implementations run locally (stand-ins): Keycloak for OIDC and SAML,
Vector for the SIEM collectors (HTTPS NDJSON, Splunk HEC, syslog over TLS), and moto's AWS KMS for KMS signing.

The unit tests next door use fakes this repo wrote; a fake can share the code's misreading of a protocol. These run
the licensed features, unchanged and over TLS with certificates checked, against software that implements the other
side on its own terms. They need the stand-ins fetched (`scripts/standins.sh fetch`, pinned by checksum) and are
skipped otherwise; `scripts/check standins` and the CI job `standins` run them.

Everything listens on 127.0.0.1 with certificates from a CA made for the session; nothing leaves the machine.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

ROOT = Path(os.environ.get("AF_STANDINS_DIR", Path(__file__).resolve().parents[3] / ".cache" / "standins"))
KEYCLOAK = next(iter(sorted(ROOT.glob("keycloak-*/"))), ROOT / "keycloak")  # the version scripts/standins.sh pins
VECTOR = ROOT / "vector-x86_64-unknown-linux-musl" / "bin" / "vector"
PUBLIC = "http://localhost:8080"  # the factory's AUTH_PUBLIC_URL in these tests (loopback: plain http is allowed)
KC_PORT = 18443
REALM = "factory"
OIDC_SECRET = "standin-oidc-secret"
USERS = {  # username -> (password, groups, email)
    "ana": ("ana-standin-pass-1", ["factory-admins"], "ana@corp.example"),
    "bob": ("bob-standin-pass-1", ["engineering"], "bob@corp.example"),
    "eve": ("eve-standin-pass-1", [], "eve@other.example"),
}


def pytest_collection_modifyitems(config, items):
    if os.environ.get("AF_STANDINS") == "1":
        return
    skip = pytest.mark.skip(reason="stand-ins not requested (AF_STANDINS=1, after scripts/standins.sh fetch)")
    for item in items:
        if "standins" in item.nodeid:
            item.add_marker(skip)


def _free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def _wait(url: str, ctx_file: Path, seconds: float, proc: subprocess.Popen | None = None) -> None:
    import ssl

    ctx = ssl.create_default_context(cafile=str(ctx_file))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"{url}: the stand-in exited with {proc.returncode}")
        try:
            with opener.open(url, timeout=2) as r:
                if r.status < 500:
                    return
        except OSError:
            time.sleep(0.5)
    raise TimeoutError(f"{url} did not answer within {seconds:.0f}s")


# ---------------------------------------------------------------------------------------------------------- TLS --
@pytest.fixture(scope="session")
def tls(tmp_path_factory) -> dict[str, Path]:
    """A CA made for this session and one certificate for localhost / 127.0.0.1, signed by it. The CA file is what
    every client in these tests trusts (SSL_CERT_FILE), so certificate checks stay on, as in production."""
    d = tmp_path_factory.mktemp("tls")
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "agent-factory stand-in CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        # Python 3.13+ verifies strictly (VERIFY_X509_STRICT): the chain must carry key identifiers
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    out = {"ca": d / "ca.pem", "cert": d / "cert.pem", "key": d / "key.pem"}
    out["ca"].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    out["cert"].write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    out["key"].write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return out


@pytest.fixture(autouse=True)
def _trust_the_session_ca(tls, monkeypatch):
    """The production clients use the default trust store; point it at the session CA, and keep loopback calls off
    any proxy the machine has."""
    monkeypatch.setenv("SSL_CERT_FILE", str(tls["ca"]))
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)


# ----------------------------------------------------------------------------------------------------- Keycloak --
def realm() -> dict:
    groups_oidc = {
        "name": "groups",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-group-membership-mapper",
        "config": {
            "claim.name": "groups",
            "full.path": "false",
            "id.token.claim": "true",
            "access.token.claim": "true",
            "userinfo.token.claim": "true",
        },
    }
    saml_mappers = [
        {
            "name": "groups",
            "protocol": "saml",
            "protocolMapper": "saml-group-membership-mapper",
            "config": {
                "attribute.name": "groups",
                "full.path": "false",
                "single": "false",
                "attribute.nameformat": "Basic",
            },
        },
        {
            "name": "username",
            "protocol": "saml",
            "protocolMapper": "saml-user-property-mapper",
            "config": {"user.attribute": "username", "attribute.name": "username", "attribute.nameformat": "Basic"},
        },
        {
            "name": "email",
            "protocol": "saml",
            "protocolMapper": "saml-user-property-mapper",
            "config": {"user.attribute": "email", "attribute.name": "email", "attribute.nameformat": "Basic"},
        },
    ]
    return {
        "realm": REALM,
        "enabled": True,
        "sslRequired": "all",
        "groups": [{"name": "factory-admins"}, {"name": "engineering"}],
        "users": [
            {
                "username": name,
                "enabled": True,
                "email": email,
                "emailVerified": True,
                "firstName": name.title(),
                "lastName": "Standin",
                "credentials": [{"type": "password", "value": pw, "temporary": False}],
                "groups": [f"/{g}" for g in groups],
            }
            for name, (pw, groups, email) in USERS.items()
        ],
        "clients": [
            {
                "clientId": "agent-factory",
                "enabled": True,
                "protocol": "openid-connect",
                "publicClient": False,
                "secret": OIDC_SECRET,
                "standardFlowEnabled": True,
                "directAccessGrantsEnabled": False,
                "redirectUris": [f"{PUBLIC}/auth/sso/oidc/callback"],
                "attributes": {"pkce.code.challenge.method": "S256"},
                "protocolMappers": [groups_oidc],
            },
            {
                "clientId": f"{PUBLIC}/auth/sso/saml/metadata",
                "enabled": True,
                "protocol": "saml",
                "redirectUris": [f"{PUBLIC}/auth/sso/saml/callback"],
                "attributes": {
                    "saml.assertion.signature": "true",
                    "saml.server.signature": "true",
                    "saml.client.signature": "false",
                    "saml.signature.algorithm": "RSA_SHA256",
                    "saml_force_name_id_format": "true",
                    "saml_name_id_format": "persistent",
                    "saml.authnstatement": "true",
                    "saml_assertion_consumer_url_post": f"{PUBLIC}/auth/sso/saml/callback",
                },
                "protocolMappers": saml_mappers,
            },
        ],
    }


@pytest.fixture(scope="session")
def keycloak(tls, tmp_path_factory) -> str:
    """Keycloak in dev mode on https://localhost:18443 with the session's certificate and the realm above. Its
    issuer is https://localhost:18443/realms/factory."""
    if not (KEYCLOAK / "bin" / "kc.sh").exists():
        pytest.skip(f"Keycloak not fetched ({KEYCLOAK}); run scripts/standins.sh fetch")
    if not shutil.which("java"):
        pytest.skip("Keycloak needs Java 21")
    if not _free(KC_PORT):
        raise RuntimeError(f"port {KC_PORT} is taken")
    work = tmp_path_factory.mktemp("keycloak")
    home = work / "kc"
    shutil.copytree(KEYCLOAK, home, symlinks=True)
    (home / "data" / "import").mkdir(parents=True, exist_ok=True)
    (home / "data" / "import" / "factory-realm.json").write_text(json.dumps(realm()))
    env = {k: v for k, v in os.environ.items() if k != "JAVA_TOOL_OPTIONS"}  # no proxy settings in the JVM
    env |= {"KC_BOOTSTRAP_ADMIN_USERNAME": "kcadmin", "KC_BOOTSTRAP_ADMIN_PASSWORD": "kcadmin-standin"}
    log = (work / "keycloak.log").open("w")
    proc = subprocess.Popen(  # noqa: S603 — a fixed, fetched binary
        [
            str(home / "bin" / "kc.sh"),
            "start-dev",
            "--import-realm",
            f"--https-port={KC_PORT}",
            "--http-enabled=false",
            f"--http-port={KC_PORT + 1}",
            f"--https-certificate-file={tls['cert']}",
            f"--https-certificate-key-file={tls['key']}",
            f"--hostname=https://localhost:{KC_PORT}",
            "--health-enabled=false",
            "--cache=local",
            "--log-level=warn",
        ],
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        cwd=home,
    )
    try:
        _wait(f"https://localhost:{KC_PORT}/realms/{REALM}/.well-known/openid-configuration", tls["ca"], 180, proc)
        yield f"https://localhost:{KC_PORT}/realms/{REALM}"
    except BaseException:
        log.flush()
        print((work / "keycloak.log").read_text()[-4000:])
        raise
    finally:
        proc.terminate()
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()


# ------------------------------------------------------------------------------------------------------- Vector --
VECTOR_PORTS = {"ndjson": 18601, "hec": 18602, "syslog": 18603}
HEC_TOKEN = "standin-hec-token"


@pytest.fixture(scope="session")
def vector(tls, tmp_path_factory) -> dict[str, object]:
    """Vector as three collectors over TLS (HTTPS NDJSON, Splunk HEC, syslog RFC 5425), each writing what it
    received, one message per line, to its own file. Acknowledgements are end to end: HTTPS answers only once the
    line is written."""
    if not VECTOR.exists():
        pytest.skip(f"Vector not fetched ({VECTOR}); run scripts/standins.sh fetch")
    for port in VECTOR_PORTS.values():
        if not _free(port):
            raise RuntimeError(f"port {port} is taken")
    work = tmp_path_factory.mktemp("vector")
    out = {name: work / f"{name}.log" for name in VECTOR_PORTS}
    t = f'tls.enabled = true\ntls.crt_file = "{tls["cert"]}"\ntls.key_file = "{tls["key"]}"\n'
    sink = (
        '[sinks.{n}_out]\ntype = "file"\ninputs = ["{n}"]\npath = "{p}"\nencoding.codec = "text"\n'
        "acknowledgements.enabled = true\n"
    )
    cfg = (
        f'data_dir = "{work}"\n'
        f'[sources.ndjson]\ntype = "http_server"\naddress = "127.0.0.1:{VECTOR_PORTS["ndjson"]}"\n'
        'framing.method = "newline_delimited"\ndecoding.codec = "bytes"\n'
        + t
        + f'[sources.hec]\ntype = "splunk_hec"\naddress = "127.0.0.1:{VECTOR_PORTS["hec"]}"\n'
        f'valid_tokens = ["{HEC_TOKEN}"]\n'
        + t
        + f'[sources.syslog]\ntype = "syslog"\nmode = "tcp"\naddress = "127.0.0.1:{VECTOR_PORTS["syslog"]}"\n'
        + t
        + "".join(sink.format(n=n, p=p) for n, p in out.items())
    )
    (work / "vector.toml").write_text(cfg)
    log = (work / "vector.log").open("w")
    proc = subprocess.Popen(  # noqa: S603 — a fixed, fetched binary
        [str(VECTOR), "--config", str(work / "vector.toml"), "--quiet"], stdout=log, stderr=subprocess.STDOUT
    )
    try:
        deadline = time.monotonic() + 30
        while any(_free(p) is not False for p in VECTOR_PORTS.values()):
            if proc.poll() is not None or time.monotonic() > deadline:
                log.flush()
                raise RuntimeError("Vector did not start: " + (work / "vector.log").read_text()[-2000:])
            time.sleep(0.2)
        yield {"out": out, "ports": VECTOR_PORTS, "token": HEC_TOKEN}
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


# ------------------------------------------------------------------------------------------------------ AWS KMS --
KMS_PORT = 18701


@pytest.fixture(scope="session")
def aws_kms(tls):
    """moto's AWS KMS behind TLS on https://localhost:18701, in this process. moto implements KMS on its own
    terms: SigV4 parsing, CreateKey, GetPublicKey and Sign with real keys; the factory's client is unchanged."""
    moto_server = pytest.importorskip("moto.server", reason="pip extra `standins` (moto[server]) not installed")
    import ssl
    import threading

    from werkzeug.serving import make_server

    _moto_signs_digests()
    app = moto_server.DomainDispatcherApplication(moto_server.create_backend_app)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(tls["cert"]), str(tls["key"]))
    if not _free(KMS_PORT):
        raise RuntimeError(f"port {KMS_PORT} is taken")
    srv = make_server("127.0.0.1", KMS_PORT, app, threaded=True, ssl_context=ctx)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://localhost:{KMS_PORT}/"
    finally:
        srv.shutdown()


def _moto_signs_digests() -> None:
    """moto 5 signs `Message` as raw bytes even with `MessageType: DIGEST` (its docs say DIGEST "is not yet
    implemented"); AWS KMS signs the digest as given. The factory sends only a digest, so teach moto what AWS does:
    the same key and validation, the digest signed prehashed. Without this, the factory's signer rightly refuses
    every signature (they don't check against the key), which is what this stand-in first showed."""
    import base64
    import json as _json

    from cryptography.hazmat.primitives.asymmetric import padding as _padding
    from cryptography.hazmat.primitives.asymmetric import utils as _utils
    from moto.kms import responses

    if getattr(responses.KmsResponse, "_af_digest", False):
        return
    raw_sign = responses.KmsResponse.sign
    hashes_by = {"256": hashes.SHA256, "384": hashes.SHA384, "512": hashes.SHA512}

    def sign(self):  # type: ignore[no-untyped-def]
        if self._get_param("MessageType") != "DIGEST":
            return raw_sign(self)
        key_id, alg = self._get_param("KeyId"), self._get_param("SigningAlgorithm")
        body = self.body.decode() if isinstance(self.body, bytes) else self.body
        digest = base64.b64decode(_json.loads(body)["Message"])  # the blob as sent, not moto's text decoding
        backend = self.kms_backend
        key = backend.describe_key(key_id)
        backend._KmsBackend__ensure_valid_sign_and_verify_key(key)  # noqa: SLF001 — moto's own checks
        backend._KmsBackend__ensure_valid_signing_algorithm(key, alg)  # noqa: SLF001
        h = hashes_by[alg[-3:]]()
        priv = key.private_key.private_key
        if alg.startswith("ECDSA"):
            sig = priv.sign(digest, ec.ECDSA(_utils.Prehashed(h)))
        elif "PSS" in alg:
            sig = priv.sign(digest, _padding.PSS(_padding.MGF1(h), h.digest_size), _utils.Prehashed(h))
        else:
            sig = priv.sign(digest, _padding.PKCS1v15(), _utils.Prehashed(h))
        return _json.dumps({"KeyId": key.arn, "Signature": base64.b64encode(sig).decode(), "SigningAlgorithm": alg})

    responses.KmsResponse.sign = sign
    responses.KmsResponse._af_digest = True
