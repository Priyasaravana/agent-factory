# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""SAML 2.0 sign-in (feature `sso`, ADR-0052 amendment 2): a service provider for one identity provider.

SP-initiated only: `start` sends the browser to the identity provider with an AuthnRequest (HTTP-Redirect binding,
RelayState carrying the core's one-time state); the identity provider posts the Response back to the assertion
consumer service, the core's `/auth/sso/saml/callback` (HTTP-POST binding, bounced to a same-site GET there so the
state stays bound to the browser); `finish` proves the identity. An unsolicited (IdP-initiated) Response is refused.

Configured by the auth container's environment:

    AUTH_SAML_IDP_METADATA        the identity provider's metadata: a file path, or an https URL (no redirects)
    AUTH_SAML_IDP_ENTITY_ID       which entity to use when the metadata lists several (otherwise the only one)
    AUTH_SAML_SP_ENTITY_ID        this factory's entity id (default <AUTH_PUBLIC_URL>/auth/sso/saml/metadata)
    AUTH_SAML_LABEL               the button (default "Sign in with single sign-on (SAML)")
    AUTH_SAML_USERNAME_ATTRIBUTE  the account name (default: an email attribute, else an email NameID)
    AUTH_SAML_SUBJECT_ATTRIBUTE   a stable id attribute to bind accounts to instead of the NameID; needed (and
                                  then allowed) when the identity provider sends transient NameIDs
    AUTH_SAML_GROUPS_ATTRIBUTE    default "groups"
    AUTH_SAML_ADMIN_GROUPS / AUTH_SAML_MEMBER_GROUPS / AUTH_SAML_ALLOWED_DOMAINS   as for OpenID Connect

Every signature is checked by signxml (a maintained XML-DSig library; never by hand), with the signature's place
fixed (a direct child of the Response or of the Assertion), the identity provider's own certificates from its
metadata, SHA-256 or stronger, and every value read from the element that signature covers. A document with a DTD,
more than one assertion, an encrypted assertion, or comments inside the assertion is refused before that.
"""

from __future__ import annotations

import base64
import os
import secrets
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlencode, urlsplit
from xml.sax.saxutils import escape, quoteattr

from cryptography import x509
from lxml import etree
from signxml import DigestAlgorithm, SignatureConfiguration, SignatureMethod, XMLVerifier
from signxml.exceptions import InvalidInput, InvalidSignature

from agent_factory_licensed.sso.oidc import Http, _csv, _http

SAMLP = "urn:oasis:names:tc:SAML:2.0:protocol"
SAML = "urn:oasis:names:tc:SAML:2.0:assertion"
MD = "urn:oasis:names:tc:SAML:2.0:metadata"
DS = "http://www.w3.org/2000/09/xmldsig#"
NS = {"samlp": SAMLP, "saml": SAML, "md": MD, "ds": DS}
REDIRECT = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
POST = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
SUCCESS = "urn:oasis:names:tc:SAML:2.0:status:Success"
BEARER = "urn:oasis:names:tc:SAML:2.0:cm:bearer"
PERSISTENT = "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent"
TRANSIENT = "urn:oasis:names:tc:SAML:2.0:nameid-format:transient"
EMAIL_FORMAT = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"
EMAIL_ATTRIBUTES = (
    "email",
    "mail",
    "emailaddress",
    "urn:oid:0.9.2342.19200300.100.1.3",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
)
SKEW = 120  # seconds of clock difference accepted either way
MAX_RESPONSE = 256 * 1024  # bytes of decoded SAMLResponse
REPLAY_MAX = 50_000
CACHE_SECONDS = 3600
CACHE_RETRY_SECONDS = 60
CACHE_MAX_STALE_SECONDS = 24 * 3600
MAX_METADATA = 999_999
# SHA-1 and HMAC are never accepted; RSA (PKCS#1 v1.5 and PSS) and ECDSA with SHA-256 or stronger
SIGNATURE_METHODS = frozenset(
    {
        SignatureMethod.RSA_SHA256,
        SignatureMethod.RSA_SHA384,
        SignatureMethod.RSA_SHA512,
        SignatureMethod.SHA256_RSA_MGF1,
        SignatureMethod.SHA384_RSA_MGF1,
        SignatureMethod.SHA512_RSA_MGF1,
        SignatureMethod.ECDSA_SHA256,
        SignatureMethod.ECDSA_SHA384,
        SignatureMethod.ECDSA_SHA512,
    }
)
DIGESTS = frozenset({DigestAlgorithm.SHA256, DigestAlgorithm.SHA384, DigestAlgorithm.SHA512})


class SamlInvalid(Exception):
    """The response (or metadata) can't be trusted; the text is for the log, never the browser."""


class SamlDenied(SamlInvalid):
    """The identity provider answered with a non-success status (the person was refused or cancelled)."""


METADATA_ACCEPT = "application/samlmetadata+xml, application/xml;q=0.9, text/xml;q=0.8"


def _parser() -> etree.XMLParser:
    # XXE and billion laughs: no DTD, no entities, no network; documents with a DOCTYPE are refused before this
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)


def parse(raw: bytes) -> etree._Element:
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise SamlInvalid("a DTD is not allowed")
    try:
        root = etree.fromstring(raw, _parser())
    except etree.XMLSyntaxError as exc:
        raise SamlInvalid("not well-formed XML") from exc
    if root.getroottree().docinfo.internalDTD is not None:
        raise SamlInvalid("a DTD is not allowed")
    return root


def _time(value: str | None, what: str) -> float:
    if not value:
        raise SamlInvalid(f"{what} is missing")
    try:
        t = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise SamlInvalid(f"{what} is not a dateTime") from exc
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t.timestamp()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------------------------------------ metadata --
@dataclass(frozen=True)
class IdpMetadata:
    entity_id: str
    sso_url: str  # HTTP-Redirect SingleSignOnService
    certs: tuple[x509.Certificate, ...]
    valid_until: float | None = None


def read_metadata(raw: bytes, entity_id: str | None = None) -> IdpMetadata:
    """Pure: the identity provider's entity id, its HTTP-Redirect sign-on address (https) and signing certificates."""
    root = parse(raw)
    if root.tag == f"{{{MD}}}EntityDescriptor":
        entities = [root]
    elif root.tag == f"{{{MD}}}EntitiesDescriptor":
        entities = root.findall(".//md:EntityDescriptor", NS)
    else:
        raise SamlInvalid("not SAML metadata")
    entities = [e for e in entities if e.find("md:IDPSSODescriptor", NS) is not None]
    if entity_id:
        entities = [e for e in entities if e.get("entityID") == entity_id]
    if len(entities) != 1:
        raise SamlInvalid(
            f"the metadata has {len(entities)} matching identity providers; set AUTH_SAML_IDP_ENTITY_ID"
            if not entity_id
            else f"the metadata has no identity provider {entity_id!r}"
        )
    ent = entities[0]
    idp = ent.find("md:IDPSSODescriptor", NS)
    assert idp is not None
    if SAMLP not in (idp.get("protocolSupportEnumeration") or "").split():
        raise SamlInvalid("the identity provider doesn't support SAML 2.0")
    urls = [s.get("Location", "") for s in idp.findall("md:SingleSignOnService", NS) if s.get("Binding") == REDIRECT]
    endpoint = urlsplit(urls[0] if urls else "")
    if (
        endpoint.scheme != "https"
        or not endpoint.hostname
        or endpoint.username
        or endpoint.password
        or endpoint.fragment
    ):
        raise SamlInvalid("no https SingleSignOnService with the HTTP-Redirect binding")
    certs = []
    for kd in idp.findall("md:KeyDescriptor", NS):
        if kd.get("use") not in (None, "signing"):
            continue
        for c in kd.findall("ds:KeyInfo/ds:X509Data/ds:X509Certificate", NS):
            der = base64.b64decode("".join((c.text or "").split()))
            certs.append(x509.load_der_x509_certificate(der))
    if not certs:
        raise SamlInvalid("no signing certificate in the metadata")
    eid = ent.get("entityID") or ""
    if not eid:
        raise SamlInvalid("the identity provider has no entityID")
    deadlines = [
        _time(node.get("validUntil"), "metadata validUntil")
        for node in (idp, ent, *ent.iterancestors())
        if node.get("validUntil") is not None
    ]
    return IdpMetadata(eid, urls[0], tuple(certs), min(deadlines, default=None))


# ------------------------------------------------------------------------------------------------- config --
@dataclass
class SamlConfig:
    metadata: str  # path or https URL
    sp_entity_id: str
    idp_entity_id: str | None = None
    label: str = "Sign in with single sign-on (SAML)"
    username_attribute: str | None = None
    subject_attribute: str | None = None
    groups_attribute: str = "groups"
    admin_groups: tuple[str, ...] = ()
    member_groups: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> SamlConfig | None:
        """None when no metadata is set (SAML not set up); raises ValueError when it is set up wrongly."""
        env = dict(os.environ) if env is None else env
        meta = env.get("AUTH_SAML_IDP_METADATA", "").strip()
        if not meta:
            return None
        if meta.startswith("http://"):
            raise ValueError("AUTH_SAML_IDP_METADATA must be a file or an https URL")
        public = env.get("AUTH_PUBLIC_URL", "").strip().rstrip("/")
        sp = env.get("AUTH_SAML_SP_ENTITY_ID", "").strip() or (f"{public}/auth/sso/saml/metadata" if public else "")
        if not sp:
            raise ValueError("set AUTH_SAML_SP_ENTITY_ID or AUTH_PUBLIC_URL")
        return cls(
            metadata=meta,
            sp_entity_id=sp,
            idp_entity_id=env.get("AUTH_SAML_IDP_ENTITY_ID", "").strip() or None,
            label=env.get("AUTH_SAML_LABEL", "").strip() or cls.label,
            username_attribute=env.get("AUTH_SAML_USERNAME_ATTRIBUTE", "").strip() or None,
            subject_attribute=env.get("AUTH_SAML_SUBJECT_ATTRIBUTE", "").strip() or None,
            groups_attribute=env.get("AUTH_SAML_GROUPS_ATTRIBUTE", "").strip() or cls.groups_attribute,
            admin_groups=_csv(env.get("AUTH_SAML_ADMIN_GROUPS")),
            member_groups=_csv(env.get("AUTH_SAML_MEMBER_GROUPS")),
            allowed_domains=tuple(d.lower() for d in _csv(env.get("AUTH_SAML_ALLOWED_DOMAINS"))),
        )


# -------------------------------------------------------------------------------------- what an assertion says --
@dataclass(frozen=True)
class Assertion:
    issuer: str
    subject: str  # the NameID (or the configured subject attribute)
    name_id: str
    name_id_format: str
    attributes: dict[str, tuple[str, ...]]
    assertion_id: str
    not_on_or_after: float
    session_expires_at: float | None = None


def _text(el: etree._Element | None) -> str:
    return "".join(el.itertext()).strip() if el is not None else ""


def _attributes(assertion: etree._Element) -> dict[str, tuple[str, ...]]:
    out: dict[str, list[str]] = {}
    for a in assertion.findall("saml:AttributeStatement/saml:Attribute", NS):
        values = [_text(v) for v in a.findall("saml:AttributeValue", NS)]
        for key in {a.get("Name") or "", a.get("FriendlyName") or ""} - {""}:
            out.setdefault(key.lower(), []).extend(values)
    return {k: tuple(v) for k, v in out.items()}


@dataclass
class ResponseChecker:
    """Pure apart from the clock and the replay cache: everything a Response must be before anyone is signed in."""

    idp: IdpMetadata
    sp_entity_id: str
    subject_attribute: str | None = None
    clock: Callable[[], float] = time.time
    seen: dict[tuple[str, str], float] = field(default_factory=dict)
    replay_lock: Any = field(default_factory=Lock, repr=False)

    def check(self, raw: bytes, request_id: str, acs_url: str) -> Assertion:
        root = parse(raw)
        if root.tag != f"{{{SAMLP}}}Response":
            raise SamlInvalid("not a SAML Response")
        if root.findall(".//saml:EncryptedAssertion", NS):
            raise SamlInvalid("encrypted assertions are not supported")
        # signature wrapping: exactly one assertion in the whole document, and it is the one read below
        if len(root.findall(".//saml:Assertion", NS)) != 1 or root.find("saml:Assertion", NS) is None:
            raise SamlInvalid("the Response must hold exactly one Assertion, as a direct child")
        if root.get("Version") != "2.0":
            raise SamlInvalid("not SAML 2.0")
        code = root.find("samlp:Status/samlp:StatusCode", NS)
        if code is None or code.get("Value") != SUCCESS:
            raise SamlDenied("the provider did not return a successful status")
        if root.get("InResponseTo") != request_id:
            raise SamlInvalid("InResponseTo is not this sign-in's request (or the Response was unsolicited)")
        dest = root.get("Destination")
        if dest is not None and dest != acs_url:
            raise SamlInvalid("Destination is not this factory's assertion consumer service")
        issuer = root.find("saml:Issuer", NS)
        if issuer is not None and _text(issuer) != self.idp.entity_id:
            raise SamlInvalid("the Response is from another issuer")

        assertion = self._verified_assertion(raw, root)
        return self._assertion(assertion, request_id, acs_url)

    def _verified_assertion(self, raw: bytes, root: etree._Element) -> etree._Element:
        original = root.find("saml:Assertion", NS)
        assert original is not None
        if original.xpath(".//comment()|.//processing-instruction()"):
            raise SamlInvalid("comments or processing instructions inside the assertion")
        if root.find("ds:Signature", NS) is not None:
            location, signed_tag = "./", f"{{{SAMLP}}}Response"
        elif original.find("ds:Signature", NS) is not None:
            location, signed_tag = f"./{{{SAML}}}Assertion/", f"{{{SAML}}}Assertion"
        else:
            raise SamlInvalid("neither the Response nor the Assertion is signed")
        config = SignatureConfiguration(
            location=location, expect_references=1, signature_methods=SIGNATURE_METHODS, digest_algorithms=DIGESTS
        )
        for cert in self.idp.certs:
            try:
                result = XMLVerifier().verify(
                    raw, x509_cert=cert, expect_config=config, parser=_parser(), id_attribute="ID"
                )
                break
            except (InvalidSignature, InvalidInput):
                continue
        else:
            raise SamlInvalid("signature not valid with the identity provider's certificates")
        signed = result.signed_xml
        if signed is None or signed.tag != signed_tag:
            raise SamlInvalid("the signature covers something other than the Response or the Assertion it sits in")
        if signed_tag.endswith("Response"):
            inner = signed.findall(f"{{{SAML}}}Assertion")
            if len(inner) != 1:
                raise SamlInvalid("the signed Response must hold exactly one Assertion")
            signed = inner[0]
        # the signature covers this very element, not another one with an ID elsewhere in the document
        if signed.get("ID") != original.get("ID"):
            raise SamlInvalid("the signed assertion is not the one in the Response")
        return signed

    def _assertion(self, a: etree._Element, request_id: str, acs_url: str) -> Assertion:
        now = self.clock()
        issuer = _text(a.find("saml:Issuer", NS))
        if issuer != self.idp.entity_id:
            raise SamlInvalid("the assertion is from another issuer")
        aid = a.get("ID") or ""
        if not aid:
            raise SamlInvalid("the assertion has no ID")
        cond = a.find("saml:Conditions", NS)
        if cond is None:
            raise SamlInvalid("the assertion has no Conditions")
        if cond.get("NotBefore") and now + SKEW < _time(cond.get("NotBefore"), "NotBefore"):
            raise SamlInvalid("the assertion is not valid yet")
        until = _time(cond.get("NotOnOrAfter"), "Conditions NotOnOrAfter")
        if now - SKEW >= until:
            raise SamlInvalid("the assertion has expired")
        restrictions = cond.findall("saml:AudienceRestriction", NS)
        if not restrictions or any(
            self.sp_entity_id not in {_text(audience) for audience in restriction.findall("saml:Audience", NS)}
            for restriction in restrictions
        ):
            raise SamlInvalid("the assertion is not for this factory (Audience)")
        # This service does not proxy assertions. OneTimeUse is enforced by the replay cache below.
        understood = {f"{{{SAML}}}{name}" for name in ("AudienceRestriction", "OneTimeUse", "ProxyRestriction")}
        if any(isinstance(child.tag, str) and child.tag not in understood for child in cond):
            raise SamlInvalid("the assertion includes an unsupported condition")
        confirmation_deadlines = []
        for sc in a.findall("saml:Subject/saml:SubjectConfirmation", NS):
            data = sc.find("saml:SubjectConfirmationData", NS)
            if sc.get("Method") != BEARER or data is None or data.get("NotBefore") is not None:
                continue
            if data.get("Recipient") != acs_url or data.get("InResponseTo") != request_id:
                continue
            try:
                deadline = _time(data.get("NotOnOrAfter"), "SubjectConfirmationData NotOnOrAfter")
            except SamlInvalid:
                continue
            if now - SKEW < deadline:
                confirmation_deadlines.append(deadline)
        if not confirmation_deadlines:
            raise SamlInvalid("no bearer SubjectConfirmation for this request, recipient and time")
        until = min(until, max(confirmation_deadlines))
        statements = a.findall("saml:AuthnStatement", NS)
        if not statements:
            raise SamlInvalid("the assertion has no AuthnStatement")
        session_deadlines = [
            _time(statement.get("SessionNotOnOrAfter"), "SessionNotOnOrAfter")
            for statement in statements
            if statement.get("SessionNotOnOrAfter") is not None
        ]
        session_expires_at = min(session_deadlines, default=None)
        if session_expires_at is not None and session_expires_at <= now:
            raise SamlInvalid("the provider session has expired")
        name_id = a.find("saml:Subject/saml:NameID", NS)
        if name_id is None or not _text(name_id):
            raise SamlInvalid("the assertion has no NameID")
        fmt = name_id.get("Format") or "urn:oasis:names:tc:SAML:1.1:nameid-format:unspecified"
        attrs = _attributes(a)
        if self.subject_attribute:
            values = attrs.get(self.subject_attribute.lower(), ())
            if len(values) != 1 or not values[0]:
                raise SamlInvalid(f"the subject attribute {self.subject_attribute!r} must have exactly one value")
            subject = values[0]
        elif fmt == TRANSIENT:
            raise SamlInvalid("a transient NameID changes every sign-in; set AUTH_SAML_SUBJECT_ATTRIBUTE")
        else:
            subject = _text(name_id)
        # Retain the assertion until no valid confirmation can still use it, including clock skew.
        replay_key = (issuer, aid)
        with self.replay_lock:
            for key in [key for key, expires in self.seen.items() if expires <= now]:
                self.seen.pop(key)
            if replay_key in self.seen:
                raise SamlInvalid("this assertion was already used")
            if len(self.seen) >= REPLAY_MAX:
                raise SamlInvalid("too many recent sign-ins to track; try again shortly")
            self.seen[replay_key] = until + SKEW
        return Assertion(issuer, subject, _text(name_id), fmt, attrs, aid, until, session_expires_at)


# ----------------------------------------------------------------------------------------------- provider --
def authn_request(request_id: str, issue_instant: float, destination: str, acs_url: str, sp_entity_id: str) -> str:
    return (
        f'<samlp:AuthnRequest xmlns:samlp="{SAMLP}" xmlns:saml="{SAML}" ID={quoteattr(request_id)} Version="2.0"'
        f" IssueInstant={quoteattr(_iso(issue_instant))} Destination={quoteattr(destination)}"
        f" AssertionConsumerServiceURL={quoteattr(acs_url)} ProtocolBinding={quoteattr(POST)}>"
        f"<saml:Issuer>{escape(sp_entity_id)}</saml:Issuer>"
        f'<samlp:NameIDPolicy Format="{PERSISTENT}" AllowCreate="true"/>'
        "</samlp:AuthnRequest>"
    )


def _deflate(xml: str) -> str:
    c = zlib.compressobj(9, zlib.DEFLATED, -15)  # raw DEFLATE (SAML bindings §3.4.4.1)
    return base64.b64encode(c.compress(xml.encode()) + c.flush()).decode()


@dataclass
class SamlProvider:
    """A `factory_auth.extensions.SignInProvider` for one SAML 2.0 identity provider."""

    config: SamlConfig
    http: Http = _http
    id: str = "saml"
    callback_binding = "form"
    clock: Callable[[], float] = time.time
    licensed: Callable[[], bool] = lambda: True
    _idp: IdpMetadata | None = field(default=None, repr=False)
    _fetched: float = 0.0
    _seen: dict[tuple[str, str], float] = field(default_factory=dict, repr=False)
    _refresh_at: float = 0.0
    _metadata_lock: Any = field(default_factory=Lock, repr=False)
    _replay_lock: Any = field(default_factory=Lock, repr=False)

    @property
    def label(self) -> str:
        return self.config.label

    def available(self) -> bool:
        return self.licensed()

    def _metadata_usable(self, now: float) -> bool:
        return self._idp is not None and (self._idp.valid_until is None or now < self._idp.valid_until)

    def _load_idp(self) -> IdpMetadata:
        with self._metadata_lock:
            now = self.clock()
            src = self.config.metadata
            remote = src.startswith("https://")
            if self._metadata_usable(now) and (not remote or now < self._refresh_at):
                assert self._idp is not None
                return self._idp
            try:
                if remote:
                    # the media type first, then plain XML: Keycloak answers 406 to the metadata type alone, and
                    # many providers serve metadata as application/xml or text/xml (found by the stand-in tests)
                    status, body = self.http("GET", src, {"Accept": METADATA_ACCEPT}, None)
                    if status != 200:
                        raise SamlInvalid(f"identity provider metadata returned HTTP {status}")
                else:
                    with Path(src).open("rb") as file:
                        body = file.read(MAX_METADATA + 1)
                if len(body) > MAX_METADATA:
                    raise SamlInvalid("identity provider metadata is too large")
                loaded = read_metadata(body, self.config.idp_entity_id)
                if loaded.valid_until is not None and loaded.valid_until <= self.clock():
                    raise SamlInvalid("identity provider metadata has expired")
            except (SamlInvalid, ValueError, OSError):
                now = self.clock()
                if remote and self._metadata_usable(now) and now - self._fetched < CACHE_MAX_STALE_SECONDS:
                    self._refresh_at = min(now + CACHE_RETRY_SECONDS, self._fetched + CACHE_MAX_STALE_SECONDS)
                    assert self._idp is not None
                    return self._idp
                raise
            self._idp = loaded
            self._fetched = self.clock()
            self._refresh_at = self._fetched + CACHE_SECONDS
            return loaded

    def idp(self) -> IdpMetadata:
        return self._load_idp()

    def start(self, redirect_uri: str, state: str) -> tuple[str, dict[str, Any]]:
        idp = self.idp()
        request_id = "_" + secrets.token_hex(20)  # an xs:ID must not start with a digit
        xml = authn_request(request_id, self.clock(), idp.sso_url, redirect_uri, self.config.sp_entity_id)
        q = urlencode({"SAMLRequest": _deflate(xml), "RelayState": state})
        sep = "&" if "?" in idp.sso_url else "?"
        return f"{idp.sso_url}{sep}{q}", {"request_id": request_id}

    def finish(self, params: dict[str, str], pending: dict[str, Any], redirect_uri: str) -> Any:
        from factory_auth.extensions import Identity, SignInFailed

        encoded = params.get("SAMLResponse", "")
        if not encoded:
            raise SignInFailed("invalid", "no SAMLResponse in the callback")
        if len(encoded) > MAX_RESPONSE * 4 // 3 + 4:
            raise SignInFailed("invalid", "the SAMLResponse is too large")
        try:
            raw = base64.b64decode(encoded, validate=True)
            checker = ResponseChecker(
                self.idp(),
                self.config.sp_entity_id,
                self.config.subject_attribute,
                self.clock,
                self._seen,
                self._replay_lock,
            )
            a = checker.check(raw, pending["request_id"], redirect_uri)
        except SamlDenied as exc:
            raise SignInFailed("denied", f"the identity provider answered {exc}") from exc
        except (SamlInvalid, ValueError, KeyError, OSError) as exc:
            raise SignInFailed("invalid", str(exc)) from exc
        username, role, email, groups = self.decide(a)
        return Identity(
            issuer=a.issuer,
            subject=a.subject,
            username=username,
            role=role,
            email=email,
            groups=groups,
            session_expires_at=a.session_expires_at,
        )

    def decide(self, a: Assertion) -> tuple[str, Any, str | None, tuple[str, ...]]:
        """Pure: the account name, role, email and groups from a verified assertion, or SignInFailed with why."""
        from factory_auth.extensions import SignInFailed

        cfg = self.config
        attrs = a.attributes
        email = next((attrs[k][0] for k in EMAIL_ATTRIBUTES if attrs.get(k)), "")
        if not email and a.name_id_format == EMAIL_FORMAT:
            email = a.name_id
        if cfg.allowed_domains:
            domain = email.rsplit("@", 1)[-1].lower() if "@" in email else ""
            if domain not in cfg.allowed_domains:
                raise SignInFailed("denied", "email domain is not allowed")
        if cfg.username_attribute:
            values = attrs.get(cfg.username_attribute.lower(), ())
            username = values[0] if values else ""
        else:
            username = email
        username = username.strip().lower()
        if not username:
            raise SignInFailed("invalid", "no account name in the assertion (set AUTH_SAML_USERNAME_ATTRIBUTE)")
        groups = tuple(attrs.get(cfg.groups_attribute.lower(), ()))
        if cfg.admin_groups and set(groups) & set(cfg.admin_groups):
            role: Any = "admin"
        elif cfg.member_groups and not set(groups) & set(cfg.member_groups):
            raise SignInFailed("denied", "not in a group allowed to use the factory")
        else:
            role = "member" if cfg.admin_groups or cfg.member_groups else None
        return username, role, email or None, groups

    def sp_metadata(self, acs_url: str) -> str:
        """This factory as a SAML service provider, for the identity provider's administrator."""
        return (
            f'<md:EntityDescriptor xmlns:md="{MD}" entityID={quoteattr(self.config.sp_entity_id)}>'
            f'<md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true"'
            f' protocolSupportEnumeration="{SAMLP}">'
            f"<md:NameIDFormat>{PERSISTENT}</md:NameIDFormat>"
            f'<md:AssertionConsumerService Binding="{POST}" Location={quoteattr(acs_url)} index="0" isDefault="true"/>'
            "</md:SPSSODescriptor></md:EntityDescriptor>"
        )
