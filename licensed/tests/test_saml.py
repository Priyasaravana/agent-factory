# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""SAML 2.0 sign-in (ADR-0052 amendment 2) against a fake identity provider that signs real assertions: the whole
flow through the auth service (post, bounce, account), and every way a Response is refused."""

from __future__ import annotations

import base64
import copy
import time
import zlib
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from factory_auth import extensions
from factory_auth.app import COOKIE, Settings, create_app
from factory_auth.extensions import SignInFailed
from factory_auth.store import Store
from fastapi.testclient import TestClient
from lxml import etree
from signxml import CanonicalizationMethod, DigestAlgorithm, SignatureMethod, XMLSigner

from agent_factory_licensed import licence
from agent_factory_licensed.sso import AuthEnterprise
from agent_factory_licensed.sso.saml import (
    NS,
    PERSISTENT,
    SAML,
    SAMLP,
    TRANSIENT,
    IdpMetadata,
    ResponseChecker,
    SamlConfig,
    SamlDenied,
    SamlInvalid,
    SamlProvider,
    read_metadata,
)

IDP = "https://idp.example/saml"
SSO_URL = "https://idp.example/sso"
PUBLIC = "http://localhost:8080"
SP = f"{PUBLIC}/auth/sso/saml/metadata"
ACS = f"{PUBLIC}/auth/sso/saml/callback"
NOW = 1_800_000_000.0


def _key_and_cert(cn: str = "idp"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    start = datetime.now(UTC) - timedelta(days=1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeIdP:
    def __init__(self):
        self.key, self.cert = _key_and_cert()
        self.n = 0

    def metadata(self, sso_url: str = SSO_URL, cert=None) -> bytes:
        der = (cert or self.cert).public_bytes(serialization.Encoding.DER)
        return f"""<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata"
  xmlns:ds="http://www.w3.org/2000/09/xmldsig#" entityID="{IDP}">
 <md:IDPSSODescriptor protocolSupportEnumeration="{SAMLP}">
  <md:KeyDescriptor use="signing"><ds:KeyInfo><ds:X509Data>
   <ds:X509Certificate>{base64.b64encode(der).decode()}</ds:X509Certificate>
  </ds:X509Data></ds:KeyInfo></md:KeyDescriptor>
  <md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="{sso_url}"/>
 </md:IDPSSODescriptor>
</md:EntityDescriptor>""".encode()

    def _signer(self):
        return XMLSigner(
            signature_algorithm=SignatureMethod.RSA_SHA256,
            digest_algorithm=DigestAlgorithm.SHA256,
            c14n_algorithm=CanonicalizationMethod.EXCLUSIVE_XML_CANONICALIZATION_1_0,
        )

    def sign(self, el, key=None, cert=None):
        return self._signer().sign(
            el, key=key or self.key, cert=[cert or self.cert], reference_uri=el.get("ID"), id_attribute="ID"
        )

    def assertion(self, request_id: str, *, name_id="00u-ana", fmt=PERSISTENT, email="ana@corp.example",
                  groups=("staff",), audience=SP, recipient=ACS, issuer=IDP, now=NOW, lifetime=300,
                  not_before=None, extra_attrs=""):  # fmt: skip
        self.n += 1
        nb = f' NotBefore="{_iso(not_before)}"' if not_before is not None else f' NotBefore="{_iso(now - 5)}"'
        g = "".join(f"<saml:AttributeValue>{x}</saml:AttributeValue>" for x in groups)
        xml = f"""<saml:Assertion xmlns:saml="{SAML}" ID="_a{self.n}x" Version="2.0" IssueInstant="{_iso(now)}">
 <saml:Issuer>{issuer}</saml:Issuer>
 <saml:Subject><saml:NameID Format="{fmt}">{name_id}</saml:NameID>
  <saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">
   <saml:SubjectConfirmationData InResponseTo="{request_id}" Recipient="{recipient}"
     NotOnOrAfter="{_iso(now + lifetime)}"/></saml:SubjectConfirmation></saml:Subject>
 <saml:Conditions{nb} NotOnOrAfter="{_iso(now + lifetime)}">
  <saml:AudienceRestriction><saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction></saml:Conditions>
 <saml:AuthnStatement AuthnInstant="{_iso(now)}"><saml:AuthnContext><saml:AuthnContextClassRef>
  urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport</saml:AuthnContextClassRef></saml:AuthnContext>
 </saml:AuthnStatement>
 <saml:AttributeStatement>
  <saml:Attribute Name="email"><saml:AttributeValue>{email}</saml:AttributeValue></saml:Attribute>
  <saml:Attribute Name="groups">{g}</saml:Attribute>{extra_attrs}
 </saml:AttributeStatement>
</saml:Assertion>"""
        return etree.fromstring(xml.encode())

    def response(self, request_id: str, assertion=None, *, sign_assertion=True, sign_response=False,
                 status="urn:oasis:names:tc:SAML:2.0:status:Success", destination=ACS, in_response_to=None,
                 **kw) -> bytes:  # fmt: skip
        a = assertion if assertion is not None else self.assertion(request_id, **kw)
        if sign_assertion:
            a = self.sign(a)
        irt = request_id if in_response_to is None else in_response_to
        resp = etree.fromstring(
            f"""<samlp:Response xmlns:samlp="{SAMLP}" xmlns:saml="{SAML}" ID="_r{self.n}x" Version="2.0"
 IssueInstant="{_iso(NOW)}" Destination="{destination}" InResponseTo="{irt}">
 <saml:Issuer>{IDP}</saml:Issuer>
 <samlp:Status><samlp:StatusCode Value="{status}"/></samlp:Status></samlp:Response>""".encode()
        )
        resp.append(a)
        if sign_response:
            resp = self.sign(resp)
        return etree.tostring(resp)


def _checker(idp: FakeIdP, **kw) -> ResponseChecker:
    return ResponseChecker(read_metadata(idp.metadata()), SP, clock=lambda: NOW, **kw)


@pytest.fixture
def idp():
    return FakeIdP()


# ---------------------------------------------------------------- what a good response gives --
def test_a_signed_assertion_proves_the_subject(idp):
    a = _checker(idp).check(idp.response("_req1"), "_req1", ACS)
    assert (a.issuer, a.subject, a.name_id_format) == (IDP, "00u-ana", PERSISTENT)
    assert a.attributes["email"] == ("ana@corp.example",) and a.attributes["groups"] == ("staff",)


def test_a_signed_response_covering_the_assertion_is_accepted_too(idp):
    raw = idp.response("_req1", sign_assertion=False, sign_response=True)
    assert _checker(idp).check(raw, "_req1", ACS).subject == "00u-ana"


# ---------------------------------------------------------------- what is refused --
def test_an_unsigned_response_is_refused(idp):
    with pytest.raises(SamlInvalid, match="neither"):
        _checker(idp).check(idp.response("_req1", sign_assertion=False), "_req1", ACS)


def test_a_signature_by_another_key_is_refused(idp):
    other_key, other_cert = _key_and_cert("evil")
    a = idp.sign(idp.assertion("_req1"), key=other_key, cert=other_cert)
    raw = idp.response("_req1", assertion=a, sign_assertion=False)
    with pytest.raises(SamlInvalid, match="signature not valid"):
        _checker(idp).check(raw, "_req1", ACS)


def test_a_signed_assertion_edited_afterwards_is_refused(idp):
    raw = idp.response("_req1").replace(b"00u-ana", b"00u-admin")
    with pytest.raises(SamlInvalid, match="signature not valid"):
        _checker(idp).check(raw, "_req1", ACS)


def test_signature_wrapping_with_a_second_assertion_is_refused(idp):
    """XSW: the genuine signed assertion is kept (so the signature checks), an attacker's one is added."""
    raw = idp.response("_req1")
    root = etree.fromstring(raw)
    evil = copy.deepcopy(root.find("saml:Assertion", NS))
    evil.find("saml:Subject/saml:NameID", NS).text = "00u-admin"
    evil.remove(evil.find("{http://www.w3.org/2000/09/xmldsig#}Signature"))
    root.insert(2, evil)  # before the genuine one
    with pytest.raises(SamlInvalid, match="exactly one Assertion"):
        _checker(idp).check(etree.tostring(root), "_req1", ACS)
    # ...or the genuine one hidden in an extension, the attacker's in its place
    root = etree.fromstring(raw)
    genuine = root.find("saml:Assertion", NS)
    ext = etree.SubElement(root, f"{{{SAMLP}}}Extensions")
    root.remove(genuine)
    ext.append(genuine)
    root.append(evil)
    with pytest.raises(SamlInvalid, match="exactly one Assertion"):
        _checker(idp).check(etree.tostring(root), "_req1", ACS)


def test_a_signature_that_covers_another_element_is_refused(idp):
    """The assertion carries a signature whose reference points at an element elsewhere (the Response's ID)."""
    a = idp.assertion("_req1")
    resp = etree.fromstring(idp.response("_req1", assertion=a, sign_assertion=False))
    signed_resp = idp.sign(resp)  # a genuine signature over the whole Response...
    sig = signed_resp.find("{http://www.w3.org/2000/09/xmldsig#}Signature")
    signed_resp.remove(sig)
    signed_resp.find("saml:Assertion", NS).append(sig)  # ...moved under the assertion
    with pytest.raises(SamlInvalid):
        _checker(idp).check(etree.tostring(signed_resp), "_req1", ACS)


def test_a_dtd_or_entity_is_refused_before_parsing(idp):
    raw = idp.response("_req1")
    xxe = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>' + raw
    with pytest.raises(SamlInvalid, match="DTD"):
        _checker(idp).check(xxe, "_req1", ACS)


def test_a_comment_inside_the_assertion_is_refused(idp):
    """The NameID comment trick (`admin<!---->@corp`): refused, not read in part."""
    a = idp.assertion("_req1", name_id="00u-ana")
    nid = a.find("saml:Subject/saml:NameID", NS)
    nid.text = "00u-"
    nid.append(etree.Comment("x"))
    list(nid)[0].tail = "ana"
    raw = idp.response("_req1", assertion=a)
    with pytest.raises(SamlInvalid, match="comments"):
        _checker(idp).check(raw, "_req1", ACS)


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"audience": "https://other-sp.example"}, "Audience"),
        ({"recipient": "https://other-sp.example/acs"}, "SubjectConfirmation"),
        ({"issuer": "https://evil.example"}, "another issuer"),
        ({"now": NOW - 1000}, "expired"),
        ({"not_before": NOW + 600}, "not valid yet"),
    ],
)
def test_an_assertion_for_someone_else_or_out_of_time_is_refused(idp, kw, match):
    with pytest.raises(SamlInvalid, match=match):
        _checker(idp).check(idp.response("_req1", **kw), "_req1", ACS)


def test_clock_skew_is_tolerated_within_two_minutes(idp):
    raw = idp.response("_req1", not_before=NOW + 60)
    assert _checker(idp).check(raw, "_req1", ACS)


def test_a_response_to_another_request_or_unsolicited_is_refused(idp):
    with pytest.raises(SamlInvalid, match="InResponseTo"):
        _checker(idp).check(idp.response("_other"), "_req1", ACS)
    # a Response claiming our request, carrying an assertion confirmed for another one
    raw = idp.response("_other", in_response_to="_req1")
    with pytest.raises(SamlInvalid, match="SubjectConfirmation"):
        _checker(idp).check(raw, "_req1", ACS)
    with pytest.raises(SamlInvalid, match="Destination"):
        _checker(idp).check(idp.response("_req1", destination="https://x/acs"), "_req1", ACS)


def test_an_assertion_is_accepted_once(idp):
    checker = _checker(idp)
    raw = idp.response("_req1")
    checker.check(raw, "_req1", ACS)
    with pytest.raises(SamlInvalid, match="already used"):
        checker.check(raw, "_req1", ACS)


def test_a_failed_status_is_a_denial(idp):
    raw = idp.response("_req1", status="urn:oasis:names:tc:SAML:2.0:status:Responder")
    with pytest.raises(SamlDenied):
        _checker(idp).check(raw, "_req1", ACS)


def test_a_transient_name_id_needs_a_subject_attribute(idp):
    raw = idp.response("_req1", fmt=TRANSIENT, name_id="_t42")
    with pytest.raises(SamlInvalid, match="transient"):
        _checker(idp).check(raw, "_req1", ACS)
    extra = '<saml:Attribute Name="objectGUID"><saml:AttributeValue>g-123</saml:AttributeValue></saml:Attribute>'
    raw = idp.response("_req2", fmt=TRANSIENT, name_id="_t43", extra_attrs=extra)
    assert _checker(idp, subject_attribute="objectGUID").check(raw, "_req2", ACS).subject == "g-123"


def test_an_encrypted_assertion_is_refused(idp):
    raw = idp.response("_req1").replace(b"</samlp:Response>", f"<saml:EncryptedAssertion xmlns:saml='{SAML}'/>"
                                        "</samlp:Response>".encode())  # fmt: skip
    with pytest.raises(SamlInvalid, match="encrypted"):
        _checker(idp).check(raw, "_req1", ACS)


# ---------------------------------------------------------------- metadata --
def test_metadata_gives_the_entity_the_https_sign_on_address_and_the_certificate(idp):
    meta = read_metadata(idp.metadata())
    assert meta.entity_id == IDP and meta.sso_url == SSO_URL and len(meta.certs) == 1
    with pytest.raises(SamlInvalid, match="https"):
        read_metadata(idp.metadata(sso_url="http://idp.example/sso"))
    with pytest.raises(SamlInvalid, match="DTD"):
        read_metadata(b"<!DOCTYPE x>" + idp.metadata())


def test_metadata_over_https_follows_no_redirect_and_keeps_the_last_good_copy(idp):
    calls = []

    def http(method, url, headers, body):
        calls.append(url)
        return (200, idp.metadata()) if len(calls) == 1 else (500, b"")

    clock = [NOW]
    p = SamlProvider(_config("https://idp.example/metadata"), http=http, clock=lambda: clock[0])
    assert p.idp().entity_id == IDP
    clock[0] += 7200
    assert p.idp().entity_id == IDP and len(calls) == 2, "a failed refresh keeps the certificates we have"


def test_metadata_refresh_preserves_a_valid_copy_only_until_its_expiry(idp):
    clock = [NOW]
    original = etree.fromstring(idp.metadata())
    original.set("validUntil", _iso(NOW + 7200))
    responses = iter([(200, etree.tostring(original)), (200, b"unavailable"), (503, b"")])
    provider = SamlProvider(
        _config("https://idp.example/metadata"),
        http=lambda *_: next(responses),
        clock=lambda: clock[0],
    )
    first = provider.idp()
    clock[0] += 3601
    assert provider.idp() == first
    assert provider.idp() == first  # refresh backoff reuses the still-valid metadata
    clock[0] = NOW + 7200
    with pytest.raises(SamlInvalid, match="HTTP 503"):
        provider.idp()


def test_signed_identity_carries_the_provider_session_deadline(idp):
    assertion = idp.assertion("_request")
    statement = assertion.find("saml:AuthnStatement", NS)
    statement.set("SessionNotOnOrAfter", _iso(NOW + 60))
    verified = _checker(idp).check(idp.response("_request", assertion=assertion), "_request", ACS)
    assert verified.session_expires_at == NOW + 60


def test_config_from_env(tmp_path):
    assert SamlConfig.from_env({}) is None
    with pytest.raises(ValueError, match="https"):
        SamlConfig.from_env({"AUTH_SAML_IDP_METADATA": "http://idp/meta"})
    with pytest.raises(ValueError, match="AUTH_PUBLIC_URL"):
        SamlConfig.from_env({"AUTH_SAML_IDP_METADATA": "/m.xml"})
    cfg = SamlConfig.from_env(
        {"AUTH_SAML_IDP_METADATA": "/m.xml", "AUTH_PUBLIC_URL": PUBLIC + "/", "AUTH_SAML_ADMIN_GROUPS": "ops, sec"}
    )
    assert cfg.sp_entity_id == SP and cfg.admin_groups == ("ops", "sec")


# ---------------------------------------------------------------- the whole flow --
def _config(metadata: str, **kw) -> SamlConfig:
    return SamlConfig(metadata=metadata, sp_entity_id=SP, **kw)


@pytest.fixture
def flow(tmp_path, monkeypatch, idp):
    monkeypatch.setenv("FACTORY_ADMIN_PASSWORD", "correct-horse-battery")
    meta = tmp_path / "idp.xml"
    meta.write_bytes(idp.metadata())
    provider = SamlProvider(_config(str(meta), admin_groups=("ops",)), clock=time.time)
    reg = extensions.Registry()
    reg.provide("licensed", "sso", sign_in=provider)
    store = Store(tmp_path / "auth.db")
    app = create_app(store, Settings(data_dir=tmp_path, public_url=PUBLIC), reg)
    browser = TestClient(app, base_url=PUBLIC, follow_redirects=False)
    idp_post = TestClient(app, base_url=PUBLIC, follow_redirects=False)  # cross-site: no cookies of ours
    return browser, idp_post, store, provider


def _begin(browser):
    r = browser.get("/auth/sso/saml/start")
    assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query)
    xml = zlib.decompress(base64.b64decode(q["SAMLRequest"][0]), -15)
    req = etree.fromstring(xml)
    return r.headers["location"], req, q["RelayState"][0]


def _post(idp_post, raw: bytes, relay: str):
    body = {"SAMLResponse": base64.b64encode(raw).decode(), "RelayState": relay}
    return idp_post.post("/auth/sso/saml/callback", data=body)


def test_the_whole_saml_sign_in(flow, idp):
    browser, idp_post, store, _ = flow
    url, req, relay = _begin(browser)
    assert url.startswith(SSO_URL + "?")
    assert req.get("AssertionConsumerServiceURL") == ACS and req.get("Destination") == SSO_URL
    assert req.find("saml:Issuer", NS).text == SP
    raw = idp.response(req.get("ID"), now=time.time(), groups=("ops",))
    bounce = _post(idp_post, raw, relay)
    assert bounce.status_code == 303
    done = browser.get(bounce.headers["location"])
    assert done.headers["location"] == "/" and COOKIE in done.cookies
    user = store.get_user("ana@corp.example")
    assert user and user.source == "sso:saml" and user.role == "admin"


def test_a_replayed_response_signs_no_one_in(flow, idp):
    browser, idp_post, _, _ = flow
    _, req, relay = _begin(browser)
    raw = idp.response(req.get("ID"), now=time.time())
    browser.get(_post(idp_post, raw, relay).headers["location"])
    browser.cookies.clear()
    _, _, relay2 = _begin(browser)  # a new sign-in, the old Response
    done = browser.get(_post(idp_post, raw, relay2).headers["location"])
    assert done.headers["location"] == "/login?sso_error=invalid"


def test_the_response_in_another_browser_signs_no_one_in(flow, idp):
    browser, idp_post, _, _ = flow
    _, req, relay = _begin(browser)
    victim = TestClient(browser.app, base_url=PUBLIC, follow_redirects=False)
    bounce = _post(idp_post, idp.response(req.get("ID"), now=time.time()), relay)
    assert victim.get(bounce.headers["location"]).headers["location"] == "/login?sso_error=state"


def test_service_provider_metadata(flow):
    browser, *_ = flow
    r = browser.get("/auth/sso/saml/metadata")
    md = etree.fromstring(r.content)
    assert md.get("entityID") == SP
    acs = md.find(".//{urn:oasis:names:tc:SAML:2.0:metadata}AssertionConsumerService")
    assert acs.get("Location") == ACS and acs.get("Binding").endswith("HTTP-POST")


def test_roles_and_domains_follow_the_assertion(idp):
    p = SamlProvider(_config("/x", admin_groups=("ops",), member_groups=("staff",), allowed_domains=("corp.example",)))
    a = _checker(idp).check(idp.response("_r"), "_r", ACS)
    assert p.decide(a)[:2] == ("ana@corp.example", "member")
    b = _checker(idp).check(idp.response("_s", groups=("guests",)), "_s", ACS)
    with pytest.raises(SignInFailed, match="group"):
        p.decide(b)
    c = _checker(idp).check(idp.response("_t", email="ana@evil.example"), "_t", ACS)
    with pytest.raises(SignInFailed, match="domain"):
        p.decide(c)


# ---------------------------------------------------------------- licence --
def _lic(features: str, valid: bool = True):
    return licence.Licence(
        valid=valid,
        problem="" if valid else "bad key",
        licensee="t",
        features=features.split(","),
        expires="2099-01-01",
    )


def test_registered_only_with_the_licence_and_set_up(tmp_path, idp):
    meta = tmp_path / "m.xml"
    meta.write_bytes(idp.metadata())
    cfg = _config(str(meta))
    reg = extensions.Registry()
    AuthEnterprise(check=lambda: _lic("sso"), config=lambda: None, saml_config=lambda: cfg).register(reg)
    assert list(reg.providers) == ["saml"]
    assert {e.name: e.status for e in reg.loaded} == {"oidc": "refused", "saml": "loaded"}
    reg = extensions.Registry()
    AuthEnterprise(check=lambda: _lic("siem"), config=lambda: None, saml_config=lambda: cfg).register(reg)
    assert not reg.providers


def test_a_lapsed_licence_stops_saml_while_running(tmp_path, idp):
    state = {"lic": _lic("sso")}
    meta = tmp_path / "m.xml"
    meta.write_bytes(idp.metadata())
    reg = extensions.Registry()
    AuthEnterprise(
        check=lambda: state["lic"], config=lambda: None, saml_config=lambda: _config(str(meta)), ttl=0
    ).register(reg)
    p = reg.providers["saml"]
    assert p.available()
    state["lic"] = _lic("sso", valid=False)
    assert not p.available()


def test_idp_metadata_type_is_frozen():
    assert IdpMetadata.__dataclass_params__.frozen


def test_metadata_is_asked_for_with_plain_xml_as_a_fallback(idp):
    """Found by the Keycloak stand-in: Keycloak answers 406 when only application/samlmetadata+xml is acceptable,
    and many providers serve metadata as application/xml or text/xml."""
    seen = {}

    def http(method, url, headers, body):
        seen.update(headers)
        accept = headers.get("Accept", "")
        return (200, idp.metadata()) if "application/xml" in accept or "text/xml" in accept else (406, b"")

    assert SamlProvider(_config("https://idp.example/metadata"), http=http).idp().entity_id == IDP
    assert seen["Accept"].startswith("application/samlmetadata+xml")
