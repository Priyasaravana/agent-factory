"""Envelope encryption (ADR-0055): data at rest sealed to one factory, one owner and one purpose.

Every value is encrypted with its own data key (DEK, 256 random bits, AES-256-GCM, used once), and the DEK
is wrapped by a key-encryption key (KEK) that never sits next to the data. Only the wrapped DEK is stored.

    KEK (one per factory; on disk in <data>/keys/kek/<factory>/, or held by OpenBao/Vault transit)
      └─ DEK (fresh per value, never stored unwrapped)
           └─ ciphertext

Tenant separation is cryptographic, not only a check:
- a keyring belongs to one factory (`factory` is the tenant: one factory serves one customer, ADR-0051 §9)
  and refuses to wrap or unwrap for any other; another factory's KEK can't open the envelope at all;
- the scope (factory, owner kind, owner id, purpose) is bound into both AEAD tags as associated data, and
  the caller passes the scope it *expects*: an envelope copied onto another product, another purpose or
  another factory fails to open, even with its header edited to match;
- a scope without a factory is refused: there is never a default tenant.

Format (`afe1`, JSON, binary fields base64url without padding, RFC 4648 §5):

    {"v": "afe1", "alg": "A256GCM", "scope": {...}, "kid": "local:3", "wrap": "A256GCM",
     "wn": <wrap nonce>, "wdek": <wrapped DEK + tag>, "n": <data nonce>, "ct": <ciphertext + tag>}

The data's associated data leaves out `kid` and `wrap`, so rotating the KEK re-wraps the DEK (`rewrap`) without
touching the ciphertext. Nonces are 96 random bits (NIST SP 800-38D §8.2.2). A DEK encrypts exactly one value, so a
data nonce can't repeat under its key; a KEK wraps at most 2^32 DEKs before it must be rotated (`rotate`).

Nothing here logs, and no error carries a key, a DEK or plaintext.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FORMAT = "afe1"
ALG = "A256GCM"
KEY_BYTES = 32  # AES-256: 128-bit strength even against Grover's algorithm (NIST IR 8547 keeps AES-256)
NONCE_BYTES = 12
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class EnvelopeError(Exception):
    """An envelope could not be made or opened. Never carries a key, a DEK or plaintext."""


class ScopeError(EnvelopeError):
    """A scope is missing a part, or names a factory this keyring doesn't serve."""


def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64d(text: str) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise EnvelopeError("envelope field is not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def canonical(obj: Any) -> bytes:
    """One byte string per value: sorted keys, no spaces, UTF-8. Used only as associated data."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True)
class Scope:
    """Whose data this is and what for. Every part is required; none has a default."""

    factory: str  # the tenant: this factory's id (telemetry.factory_id)
    kind: str  # what owns it: product, change, factory, source, backup, ...
    id: str  # the owner's id
    purpose: str  # what the value is: holdout, secret, token, ...

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if not isinstance(value, str) or not _ID.match(value):
                raise ScopeError(f"scope.{name} is missing or not an id ([A-Za-z0-9._:-], up to 128)")

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


def _data_aad(scope: Scope) -> bytes:
    return canonical({"v": FORMAT, "alg": ALG, "use": "data", "scope": scope.as_dict()})


def _wrap_aad(scope: Scope, kid: str, wrap: str) -> bytes:
    return canonical({"v": FORMAT, "use": "dek", "kid": kid, "wrap": wrap, "scope": scope.as_dict()})


class Keyring(Protocol):
    """The KEK side. One keyring serves one factory and refuses every other."""

    kind: str
    factory: str
    wrap_alg: str

    def current(self) -> str:
        """The key id new envelopes are wrapped with."""
        ...

    def wrap(self, kid: str, dek: bytes, aad: bytes) -> tuple[bytes, bytes]:
        """Wrap a DEK with the KEK `kid` (from `current`): (nonce, wrapped)."""
        ...

    def unwrap(self, kid: str, nonce: bytes, wrapped: bytes, aad: bytes) -> bytes: ...


def _own(keyring: Keyring, scope: Scope) -> None:
    if scope.factory != keyring.factory:
        raise ScopeError("scope names another factory: a keyring serves only its own")


def encrypt(keyring: Keyring, scope: Scope, plaintext: bytes) -> str:
    """Seal `plaintext` to `scope` with a fresh DEK. Returns the envelope (ASCII JSON)."""
    _own(keyring, scope)
    dek = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(NONCE_BYTES)
    ct = AESGCM(dek).encrypt(nonce, plaintext, _data_aad(scope))
    kid = keyring.current()
    wn, wdek = keyring.wrap(kid, dek, _wrap_aad(scope, kid, keyring.wrap_alg))
    del dek
    env = {
        "v": FORMAT,
        "alg": ALG,
        "scope": scope.as_dict(),
        "kid": kid,
        "wrap": keyring.wrap_alg,
        "wn": b64e(wn),
        "wdek": b64e(wdek),
        "n": b64e(nonce),
        "ct": b64e(ct),
    }
    return json.dumps(env, sort_keys=True, separators=(",", ":"))


def _parse(envelope: str) -> dict[str, Any]:
    try:
        env = json.loads(envelope)
    except (TypeError, ValueError) as exc:
        raise EnvelopeError("not an envelope") from exc
    if not isinstance(env, dict) or env.get("v") != FORMAT or env.get("alg") != ALG:
        raise EnvelopeError(f"not an {FORMAT} envelope with {ALG}")
    for field in ("kid", "wrap", "wn", "wdek", "n", "ct"):
        if not isinstance(env.get(field), str):
            raise EnvelopeError(f"envelope field {field!r} is missing")
    return env


def _check_scope(env: dict[str, Any], expected: Scope) -> None:
    if env.get("scope") != expected.as_dict():
        # refused before any key is touched; the AEAD tags would refuse it anyway
        raise ScopeError("envelope belongs to another scope (factory, owner or purpose)")


def _dek(keyring: Keyring, env: dict[str, Any], scope: Scope) -> bytes:
    if env["wrap"] != keyring.wrap_alg:
        raise EnvelopeError(f"envelope is wrapped with {env['wrap']!r}, this keyring uses {keyring.wrap_alg!r}")
    dek = keyring.unwrap(env["kid"], b64d(env["wn"]), b64d(env["wdek"]), _wrap_aad(scope, env["kid"], env["wrap"]))
    if len(dek) != KEY_BYTES:
        raise EnvelopeError("unwrapped key has the wrong length")
    return dek


def decrypt(keyring: Keyring, scope: Scope, envelope: str) -> bytes:
    """Open an envelope the caller expects to belong to `scope`. Anything else fails, with no partial output."""
    _own(keyring, scope)
    env = _parse(envelope)
    _check_scope(env, scope)
    dek = _dek(keyring, env, scope)
    try:
        return AESGCM(dek).decrypt(b64d(env["n"]), b64d(env["ct"]), _data_aad(scope))
    except InvalidTag as exc:
        raise EnvelopeError("envelope failed authentication (altered, or not this scope's)") from exc
    finally:
        del dek


def rewrap(keyring: Keyring, scope: Scope, envelope: str) -> str:
    """Wrap the envelope's DEK again with the keyring's current KEK. The ciphertext is unchanged; the old KEK
    version can be retired once nothing is wrapped with it."""
    _own(keyring, scope)
    env = _parse(envelope)
    _check_scope(env, scope)
    dek = _dek(keyring, env, scope)
    try:
        AESGCM(dek).decrypt(b64d(env["n"]), b64d(env["ct"]), _data_aad(scope))  # prove it opens before re-wrapping
    except InvalidTag as exc:
        raise EnvelopeError("envelope failed authentication (altered, or not this scope's)") from exc
    kid = keyring.current()
    wn, wdek = keyring.wrap(kid, dek, _wrap_aad(scope, kid, keyring.wrap_alg))
    del dek
    env.update(kid=kid, wn=b64e(wn), wdek=b64e(wdek))
    return json.dumps(env, sort_keys=True, separators=(",", ":"))


def key_id(envelope: str) -> str:
    """The KEK an envelope is wrapped with (to find what still needs `rewrap` before a version is retired)."""
    return str(_parse(envelope)["kid"])


# -- local keyring: KEK versions on disk, one folder per factory


class LocalKeyring:
    """KEK versions in `<data>/keys/kek/<factory>/v<n>.key` (32 random bytes, 0600, folder 0700).

    Made on first use by the engine's own user; `rotate` adds a version, and earlier versions stay so their
    envelopes still open until they are re-wrapped. When a recovery public key is set (`recovery.py`), every new
    version is also escrowed to it as `v<n>.recovery`, which only the offline recovery key can open.

    Limit: the KEK lives on the same host as the data (in another folder, never in the database). Moving it off the
    host is `TransitKeyring` (OpenBao/Vault) or a customer KMS.
    """

    kind = "local"
    wrap_alg = "A256GCM"

    def __init__(self, data_dir: Path | str, factory: str, escrow: Callable[[bytes, bytes], bytes] | None = None):
        Scope(factory, "factory", factory, "kek")  # the factory id must be a valid id
        self.factory = factory
        self.dir = Path(data_dir) / "keys" / "kek" / factory
        self._escrow = escrow
        self._cache: dict[int, bytes] = {}

    def _ensure_dir(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.dir, 0o700)

    def versions(self) -> list[int]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in self.dir.glob("v*.key"):
            stem = p.stem[1:]
            if stem.isdigit():
                out.append(int(stem))
        return sorted(out)

    def _path(self, version: int) -> Path:
        return self.dir / f"v{version}.key"

    def _create(self, version: int) -> bytes:
        self._ensure_dir()
        key = os.urandom(KEY_BYTES)
        sealed = None
        if self._escrow is not None:  # sealed first: a key is never written without its escrow
            from agent_factory.recovery import escrow_aad  # late: recovery imports this module

            sealed = self._escrow(key, escrow_aad(self.factory, version))
        # Each file is written whole under a temporary name, synced, then linked into place: link() fails when the
        # name exists (so two writers never make two keys for one version) and a reader never sees a part-written
        # key. The escrow is linked before the key, so a crash between them leaves no key without its escrow.
        try:
            if sealed is not None:
                _publish(self.dir, f"v{version}.recovery", sealed, replace=True)
            _publish(self.dir, f"v{version}.key", key)
        except FileExistsError:
            return self._load(version)
        return key

    def _load(self, version: int) -> bytes:
        if version in self._cache:
            return self._cache[version]
        path = self._path(version)
        mode = path.stat().st_mode & 0o077
        if mode:
            raise EnvelopeError(f"{path.name} is readable by others (mode must be 0600)")
        key = path.read_bytes()
        if len(key) != KEY_BYTES:
            raise EnvelopeError(f"{path.name} is not a {KEY_BYTES}-byte key")
        self._cache[version] = key
        return key

    def _current_version(self) -> int:
        versions = self.versions()
        if not versions:
            self._create(1)
            return 1
        return versions[-1]

    def current(self) -> str:
        return f"local:{self._current_version()}"

    def _version_of(self, kid: str) -> int:
        kind, _, n = kid.partition(":")
        if kind != "local" or not n.isdigit():
            raise EnvelopeError(f"key id {kid!r} is not a local key")
        return int(n)

    def wrap(self, kid: str, dek: bytes, aad: bytes) -> tuple[bytes, bytes]:
        nonce = os.urandom(NONCE_BYTES)  # the kid named, even if a rotation landed meanwhile: aad names it too
        return nonce, AESGCM(self._load(self._version_of(kid))).encrypt(nonce, dek, aad)

    def unwrap(self, kid: str, nonce: bytes, wrapped: bytes, aad: bytes) -> bytes:
        version = self._version_of(kid)
        try:
            key = self._load(version)
        except FileNotFoundError as exc:
            raise EnvelopeError(f"key {kid} is not in this factory's keyring") from exc
        try:
            return AESGCM(key).decrypt(nonce, wrapped, aad)
        except InvalidTag as exc:
            raise EnvelopeError("data key failed authentication (another factory's key, or altered)") from exc

    def rotate(self) -> tuple[str | None, str]:
        """Add a new KEK version and make it current. Returns (old kid or None, new kid)."""
        versions = self.versions()
        old = f"local:{versions[-1]}" if versions else None
        new = (versions[-1] + 1) if versions else 1
        self._create(new)
        return old, f"local:{new}"

    def retire(self, version: int) -> None:
        """Delete a KEK version. Only once no envelope is wrapped with it (`key_id`); never the current one."""
        if version == self._current_version():
            raise EnvelopeError("the current key can't be retired; rotate first")
        self._path(version).unlink()
        (self.dir / f"v{version}.recovery").unlink(missing_ok=True)  # or `keys recover` would bring it back
        self._cache.pop(version, None)
        _sync_dir(self.dir)


def _sync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(folder: Path, name: str, data: bytes, replace: bool = False) -> None:
    """Write `data` to `folder/name` (0600) atomically. Without `replace`, an existing file wins (FileExistsError)."""
    tmp = folder / f".{name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if replace:
            os.replace(tmp, folder / name)
        else:
            os.link(tmp, folder / name)
    finally:
        tmp.unlink(missing_ok=True)
    _sync_dir(folder)


# -- transit keyring: the KEK never leaves OpenBao / HashiCorp Vault


def _loopback(host: str | None) -> bool:
    return host in {"localhost", "127.0.0.1", "::1"}


class TransitKeyring:
    """KEK held by OpenBao or Vault's transit engine; the factory only ever sees wrapped DEKs.

    The transit key must be created with `derived=true` (checked before first use): the factory id is sent as the
    key-derivation `context`, so each factory gets its own derived KEK inside the store even if two share a transit
    key. The scope goes along as `associated_data`, so the store's AEAD binds the DEK to the scope too. The token's
    policy should still allow only this factory's key: one transit key per factory is the hosted layout. Rotation
    is the store's (`transit/keys/<key>/rotate`, then `min_decryption_version`); the store's key version is inside
    each wrapped DEK (`vault:v<n>:`), not in `kid`, so re-wrapping after a rotation is the store's `rewrap`.

    Address `VAULT_ADDR` (https, or http only on loopback), token `VAULT_TOKEN` or `VAULT_TOKEN_FILE` (S-06: a
    mounted file). The token is sent as a header only, redirects are never followed.
    """

    kind = "transit"
    wrap_alg = "transit"

    def __init__(
        self,
        factory: str,
        key: str,
        mount: str = "transit",
        opener: Callable[[urllib.request.Request], Any] | None = None,
    ) -> None:
        Scope(factory, "factory", factory, "kek")
        for name, value in (("key", key), ("mount", mount)):
            if not _ID.match(value):
                raise EnvelopeError(f"transit {name} is not an id")
        self.factory, self.key, self.mount = factory, key, mount
        self._open = opener or _no_redirect_open
        self._checked = False

    def _endpoint(self, op: str) -> tuple[str, str]:
        addr = (os.environ.get("VAULT_ADDR") or "").rstrip("/")
        token = os.environ.get("VAULT_TOKEN") or ""
        token_file = os.environ.get("VAULT_TOKEN_FILE")
        if not token and token_file and Path(token_file).is_file():
            token = Path(token_file).read_text().strip()
        if not addr or not token:
            raise EnvelopeError("transit keyring needs VAULT_ADDR and VAULT_TOKEN (or VAULT_TOKEN_FILE)")
        url = urllib.parse.urlsplit(addr)
        if url.scheme != "https" and not (url.scheme == "http" and _loopback(url.hostname)):
            raise EnvelopeError("VAULT_ADDR must be https (http only on loopback)")
        return f"{addr}/v1/{self.mount}/{op}/{self.key}", token

    def _require_derived(self) -> None:
        """Refuse a transit key that isn't derived: without derivation every factory sharing it would share one KEK."""
        if self._checked:
            return
        data = self._call("keys", None)
        if data.get("derived") is not True:
            raise EnvelopeError(f"transit key {self.key!r} is not derived (create it with derived=true)")
        self._checked = True

    def _call(self, op: str, body: dict[str, str] | None) -> dict[str, Any]:
        if op != "keys":
            self._require_derived()
        url, token = self._endpoint(op)
        req = urllib.request.Request(  # noqa: S310 - scheme checked above
            url,
            data=None if body is None else json.dumps(body).encode(),
            headers={"X-Vault-Token": token, "Content-Type": "application/json"},
            method="GET" if body is None else "POST",
        )
        try:
            with self._open(req) as resp:
                data = json.loads(resp.read())["data"]
        except urllib.error.HTTPError as exc:
            raise EnvelopeError(f"transit {op} refused: HTTP {exc.code}") from exc
        except Exception as exc:  # noqa: BLE001 - never include a body: it may hold key material
            raise EnvelopeError(f"transit {op} failed: {type(exc).__name__}") from exc
        if not isinstance(data, dict):
            raise EnvelopeError(f"transit {op}: unexpected reply")
        return data

    def _body(self, aad: bytes) -> dict[str, str]:
        return {
            "context": base64.b64encode(self.factory.encode()).decode(),
            "associated_data": base64.b64encode(aad).decode(),
        }

    def current(self) -> str:
        return f"transit:{self.key}"

    def wrap(self, kid: str, dek: bytes, aad: bytes) -> tuple[bytes, bytes]:
        if kid != self.current():
            raise EnvelopeError(f"key id {kid!r} is not this transit key")
        data = self._call("encrypt", {"plaintext": base64.b64encode(dek).decode(), **self._body(aad)})
        ct = data.get("ciphertext")
        if not isinstance(ct, str) or not ct.startswith("vault:v"):
            raise EnvelopeError("transit encrypt: unexpected reply")
        return b"", ct.encode("ascii")

    def unwrap(self, kid: str, nonce: bytes, wrapped: bytes, aad: bytes) -> bytes:
        if kid != f"transit:{self.key}":
            raise EnvelopeError(f"key id {kid!r} is not this transit key")
        data = self._call("decrypt", {"ciphertext": wrapped.decode("ascii"), **self._body(aad)})
        try:
            return base64.b64decode(data["plaintext"], validate=True)
        except Exception as exc:  # noqa: BLE001
            raise EnvelopeError("transit decrypt: unexpected reply") from exc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        return None  # a token is never carried to another address


def _no_redirect_open(req: urllib.request.Request) -> Any:  # noqa: ANN401
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=10)


# -- which keyring this install uses

KEYRING_ENV = "AGENT_FACTORY_KEYRING"


def keyring_for(data_dir: Path | str, factory: str) -> Keyring:
    """`local` (default: KEK files in the data folder, escrowed to the recovery key when one is set) or
    `transit:<key>` (OpenBao/Vault transit). A named keyring that can't be set up raises: data is never sealed with
    another key than the one the install chose."""
    name = os.environ.get(KEYRING_ENV, "").strip() or "local"
    if name == "local":
        from agent_factory import recovery  # late: recovery imports this module

        public = recovery.escrow_from_env()
        escrow = (lambda key, aad: recovery.seal(public, key, aad)) if public is not None else None
        return LocalKeyring(data_dir, factory, escrow)
    kind, _, key = name.partition(":")
    if kind == "transit" and key:
        return TransitKeyring(factory, key, os.environ.get("AGENT_FACTORY_TRANSIT_MOUNT", "transit"))
    raise EnvelopeError(f"{KEYRING_ENV}={name!r}: expected 'local' or 'transit:<key>'")
