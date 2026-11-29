# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Evidence signed with a key in the customer's KMS (ADR-0054, phase D; licence feature `kms`).

The factory never holds the private key: each seal sends the KMS a digest of SSHSIG's signed data and writes the
signature it gets back as `manifest.json.sig`. The result is an ordinary SSH signature (ECDSA P-256 or RSA), so
`scripts/verify-evidence.py`, `ssh-keygen -Y verify` and the factory's own check accept it with nothing but the
public key.

Set up (the core's switch, then this signer's settings; secrets as files, S-06):

    AGENT_FACTORY_EVIDENCE_SIGNER=kms
    AGENT_FACTORY_KMS_PROVIDER=aws | gcp | azure
    AGENT_FACTORY_KMS_KEY=<key id or ARN | key version name | key version URL>
    AGENT_FACTORY_KMS_FINGERPRINT=SHA256:…      # recommended: the key must be this one
    AGENT_FACTORY_KMS_ALSO_TRUST=SHA256:…,…     # earlier keys whose evidence still verifies here
    AGENT_FACTORY_KMS_ENDPOINT=…                # optional: a private endpoint, or an emulator on loopback

Fails closed, always: no licence, the KMS unreachable after retries, a key that isn't the pinned or cached one,
a signature that doesn't check against the key: `sign` raises and nothing is signed. It never signs with the
factory's local key instead (the core refuses that too, `signing.signer_for`).

Trust: the current key, and the keys named in `AGENT_FACTORY_KMS_ALSO_TRUST` (a rotated KMS key, or the factory's
local key for evidence sealed before the switch). A key's public half is kept in `<data>/keys/evidence/kms/` the
first time it is fetched, so checking evidence never needs the KMS; a cached key the KMS later contradicts for the
same name stops signing (a key named by alias that was re-pointed, or a changed cache file).

Rotation: make a new key (version) in the KMS, add the old fingerprint to `AGENT_FACTORY_KMS_ALSO_TRUST`, point
`AGENT_FACTORY_KMS_KEY` (and the pin) at the new one, restart. Publish the new fingerprint.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Protocol

from agent_factory_licensed.kms import env as _env
from agent_factory_licensed.kms import sshsig
from agent_factory_licensed.kms.http import Http, KmsError, Transient, urllib_http

FEATURE = "kms"
SIGNER_NAME = "kms"
PROVIDERS = ("aws", "gcp", "azure")
log = logging.getLogger(__name__)


class KeyService(Protocol):
    kind: str
    key_ref: str

    def public_key(self) -> tuple[sshsig.PublicKey, str]:
        """The key, and the hash RSA signs with (`sha512` or `sha256`; ignored for ECDSA)."""
        ...

    def sign(self, digest: bytes, public: sshsig.PublicKey, rsa_hash: str) -> bytes:
        """The KMS's signature of `digest`: DER for ECDSA, raw PKCS#1 v1.5 for RSA."""
        ...


class Licence(Protocol):
    def grants(self, feature: str) -> bool: ...

    def why_not(self, feature: str) -> str: ...


def service_from_env(env: Mapping[str, str] | None = None, http: Http = urllib_http) -> KeyService:
    provider = (_env.value("AGENT_FACTORY_KMS_PROVIDER", env) or "").lower()
    key = _env.value("AGENT_FACTORY_KMS_KEY", env)
    endpoint = _env.value("AGENT_FACTORY_KMS_ENDPOINT", env)
    if provider not in PROVIDERS:
        raise KmsError(f"AGENT_FACTORY_KMS_PROVIDER must be one of {', '.join(PROVIDERS)}")
    if not key:
        raise KmsError("AGENT_FACTORY_KMS_KEY names no key")
    if provider == "aws":
        from agent_factory_licensed.kms.aws import AwsKms

        return AwsKms(key, http, env, endpoint)
    if provider == "gcp":
        from agent_factory_licensed.kms.gcp import GcpKms

        return GcpKms(key, http, env, endpoint)
    from agent_factory_licensed.kms.azure import AzureKeyVault

    return AzureKeyVault(key, http, env, endpoint)


def _csv(v: str | None) -> tuple[str, ...]:
    return tuple(x.strip() for x in (v or "").split(",") if x.strip())


class KmsSigner:
    """The core's `Signer` (public_blob, sign, trusted), with the key in a KMS."""

    def __init__(
        self,
        data_dir: Path | str,
        service: KeyService,
        licence: Licence,
        pin: str | None = None,
        also_trust: tuple[str, ...] = (),
    ) -> None:
        self.service, self.licence = service, licence
        self.kind, self.key_ref = service.kind, service.key_ref
        self.pin, self.also_trust = pin, also_trust
        self.dir = Path(data_dir) / "keys" / "evidence"
        self.cache_dir = self.dir / "kms"
        ref_id = hashlib.sha256(f"{service.kind}\n{service.key_ref}".encode()).hexdigest()[:24]
        self.cache_file = self.cache_dir / f"{service.kind}-{ref_id}.pub"
        self._live: tuple[sshsig.PublicKey, str] | None = None  # what the KMS said in this process
        self._lock = threading.RLock()

    # -- the key
    def _cached(self) -> bytes | None:
        try:
            cached = sshsig.blob_from_line(self.cache_file.read_text())
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError) as exc:
            raise KmsError("the cached KMS public key cannot be read") from exc
        if cached is None:
            raise KmsError("the cached KMS public key is invalid")
        return cached

    def _check_pin(self, blob: bytes) -> None:
        if self.pin and sshsig.fingerprint(blob) != self.pin:
            raise KmsError(
                f"the KMS key {self.key_ref} is {sshsig.fingerprint(blob)}, not the pinned {self.pin} "
                "(AGENT_FACTORY_KMS_FINGERPRINT)"
            )

    def _fetch(self) -> tuple[sshsig.PublicKey, str]:
        with self._lock:
            if self._live is not None:
                return self._live
            try:
                public, rsa_hash = self.service.public_key()
            except sshsig.KeyRefused as exc:
                raise KmsError(str(exc)) from exc
            blob = sshsig.blob(public)
            self._check_pin(blob)
            cached = self._cached()
            if cached is not None and cached != blob:
                raise KmsError(
                    f"the KMS now gives {sshsig.fingerprint(blob)} for {self.key_ref}, but this factory signed with "
                    f"{sshsig.fingerprint(cached)} under that name: signing stopped (name a key version, and pin it)"
                )
            if cached is None:
                self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                with NamedTemporaryFile(mode="w", dir=self.cache_dir, delete=False) as saved:
                    path = Path(saved.name)
                    try:
                        saved.write(f"{sshsig.public_line(blob)} {sshsig.IDENTITY}\n# {self.kind} {self.key_ref}\n")
                        saved.close()
                        os.replace(path, self.cache_file)
                    finally:
                        path.unlink(missing_ok=True)
                log.info("evidence signing key from %s: %s", self.kind, sshsig.fingerprint(blob))
            self._live = (public, rsa_hash)
            return self._live

    def public_blob(self) -> bytes:
        """The current key: as the KMS gives it, or (KMS unreachable) as it was cached when first fetched."""
        try:
            return sshsig.blob(self._fetch()[0])
        except Transient:
            cached = self._cached()
            if cached is None:
                raise
            self._check_pin(cached)
            return cached

    def sign(self, message: bytes) -> str:
        if not self.licence.grants(FEATURE):
            raise KmsError(f"evidence not signed: {self.licence.why_not(FEATURE)}")
        with self._lock:
            public, rsa_hash = self._fetch()
            data = sshsig.signed_data(message)
            signature = self.service.sign(sshsig.digest(public, data, rsa_hash), public, rsa_hash)
        try:  # a KMS answer is checked before it is written: a wrong key or a corrupted reply fails here
            sshsig.verify(public, signature, data, rsa_hash)
        except (sshsig.InvalidSignature, ValueError) as exc:
            raise KmsError(f"the KMS's signature doesn't check against {self.key_ref}'s public key") from exc
        return sshsig.armor(public, signature, rsa_hash)

    # -- trust
    def _known(self) -> dict[str, bytes]:
        """Every public key this install has on file (KMS cache, the local key and its retired ones), by fingerprint."""
        files = [
            *sorted(self.cache_dir.glob("*.pub")),
            self.dir / "signing_key.pub",
            *sorted(self.dir.glob("retired/*.pub")),
        ]
        out: dict[str, bytes] = {}
        for f in files:
            try:
                b = sshsig.blob_from_line(f.read_text())
            except (OSError, UnicodeError):
                continue
            if b is not None:
                out[sshsig.fingerprint(b)] = b
        return out

    def trusted(self) -> set[bytes]:
        """The current key and the earlier ones named in AGENT_FACTORY_KMS_ALSO_TRUST. Never needs the KMS."""
        keys: set[bytes] = set()
        try:
            current = self._cached()
        except KmsError:
            log.warning("the cached KMS public key cannot be trusted")
            current = None
        if current is not None and not (self.pin and sshsig.fingerprint(current) != self.pin):
            keys.add(current)
        known = self._known()
        for fp in self.also_trust:
            if fp in known:
                keys.add(known[fp])
            else:
                log.warning("AGENT_FACTORY_KMS_ALSO_TRUST names %s, but no such key is on file here", fp)
        return keys

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key_ref": self.key_ref,
            "pinned": bool(self.pin),
            "also_trust": list(self.also_trust),
        }


def factory(
    licence: Licence,
    env: Mapping[str, str] | None = None,
    http: Http = urllib_http,
) -> Callable[[Path], KmsSigner]:
    """What the extension registers at `evidence_signer`: a signer per data folder, from this install's settings.
    A setting that's wrong raises here, so the core reports the signer as unavailable, with the reason."""

    made: dict[Path, KmsSigner] = {}  # one per data folder: the key is fetched once per process, not per seal
    lock = threading.Lock()

    def make(data_dir: Path) -> KmsSigner:
        with lock:
            key = Path(data_dir).resolve()
            if key not in made:
                made[key] = KmsSigner(
                    data_dir,
                    service_from_env(env, http),
                    licence,
                    pin=_env.value("AGENT_FACTORY_KMS_FINGERPRINT", env),
                    also_trust=_csv(_env.value("AGENT_FACTORY_KMS_ALSO_TRUST", env)),
                )
            return made[key]

    return make


__all__ = ["FEATURE", "KeyService", "KmsError", "KmsSigner", "SIGNER_NAME", "factory", "service_from_env"]
