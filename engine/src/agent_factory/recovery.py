"""Recovery key (ADR-0055 §4): an offline key that can bring back the factory's KEKs, safe against "harvest now,
decrypt later".

A recovery key pair is made once, at a key ceremony, away from the factory. The factory keeps only the public half
(`AGENT_FACTORY_RECOVERY_PUBLIC_KEY`, a file path); every new local KEK version is sealed to it (`v<n>.recovery`
beside the key, so it travels in the encrypted backups). The private half stays offline with its holders; with it,
`agent-factory keys recover` writes the KEK versions back.

The seal is a hybrid KEM, X25519 + ML-KEM-768 (FIPS 203), so an attacker must break both: classical ECDH today and
the post-quantum KEM tomorrow (NIST SP 800-227 describes combining KEMs for the transition; NIST IR 8547 deprecates
quantum-vulnerable key establishment after 2030). The two shared secrets (ML-KEM's first) are combined in an
SP 800-56C two-step KDF, HKDF-SHA256, whose context holds both ciphertexts and both public keys: a superset of what
the X-Wing combiner binds (draft-connolly-cfrg-xwing-kem). The result keys AES-256-GCM.

Encodings (text, so a key can be printed, read aloud or put in a QR code):

    public:   afr1-pub:<base64url(x25519 public 32 ‖ ML-KEM-768 encapsulation key 1184)>
    private:  afr1-key:<base64url(x25519 private 32 ‖ ML-KEM-768 seed 64)>
    sealed:   JSON {"v": "afr1", "kem": "X25519+ML-KEM-768", "ex": …, "cm": …, "n": …, "ct": …}

The private key is 96 bytes; split it between holders with the secret store's own Shamir unseal (OpenBao) or keep it
on paper in two places. Nothing here splits keys itself: we use no home-made secret sharing.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import mlkem, x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from agent_factory.envelope import EnvelopeError, b64d, b64e

FORMAT = "afr1"
KEM = "X25519+ML-KEM-768"
PUBLIC_PREFIX = "afr1-pub:"
PRIVATE_PREFIX = "afr1-key:"
PUBLIC_ENV = "AGENT_FACTORY_RECOVERY_PUBLIC_KEY"
_LABEL = b"agent-factory recovery afr1 X25519+ML-KEM-768"
_X = 32
_MLKEM_PUB = 1184
_MLKEM_SEED = 64


@dataclass(frozen=True)
class RecoveryPublic:
    x25519: x25519.X25519PublicKey
    mlkem: mlkem.MLKEM768PublicKey

    def raw(self) -> tuple[bytes, bytes]:
        return self.x25519.public_bytes_raw(), self.mlkem.public_bytes_raw()

    def text(self) -> str:
        x, m = self.raw()
        return PUBLIC_PREFIX + b64e(x + m)

    @classmethod
    def parse(cls, text: str) -> RecoveryPublic:
        text = text.strip()
        if not text.startswith(PUBLIC_PREFIX):
            raise EnvelopeError(f"not a recovery public key (expected {PUBLIC_PREFIX}…)")
        raw = b64d(text[len(PUBLIC_PREFIX) :])
        if len(raw) != _X + _MLKEM_PUB:
            raise EnvelopeError("recovery public key has the wrong length")
        return cls(
            x25519.X25519PublicKey.from_public_bytes(raw[:_X]),
            mlkem.MLKEM768PublicKey.from_public_bytes(raw[_X:]),
        )


@dataclass(frozen=True)
class RecoveryKey:
    x25519: x25519.X25519PrivateKey
    mlkem: mlkem.MLKEM768PrivateKey

    @classmethod
    def generate(cls) -> RecoveryKey:
        return cls(x25519.X25519PrivateKey.generate(), mlkem.MLKEM768PrivateKey.generate())

    def public(self) -> RecoveryPublic:
        return RecoveryPublic(self.x25519.public_key(), self.mlkem.public_key())

    def text(self) -> str:
        x = self.x25519.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
        )
        return PRIVATE_PREFIX + b64e(x + self.mlkem.private_bytes_raw())

    @classmethod
    def parse(cls, text: str) -> RecoveryKey:
        text = text.strip()
        if not text.startswith(PRIVATE_PREFIX):
            raise EnvelopeError(f"not a recovery key (expected {PRIVATE_PREFIX}…)")
        raw = b64d(text[len(PRIVATE_PREFIX) :])
        if len(raw) != _X + _MLKEM_SEED:
            raise EnvelopeError("recovery key has the wrong length")
        return cls(
            x25519.X25519PrivateKey.from_private_bytes(raw[:_X]),
            mlkem.MLKEM768PrivateKey.from_seed_bytes(raw[_X:]),
        )


def _combine(ss_m: bytes, ss_x: bytes, ct_m: bytes, ex: bytes, pk_x: bytes, pk_m: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_LABEL + ct_m + ex + pk_x + pk_m).derive(
        ss_m + ss_x
    )


def seal(public: RecoveryPublic, plaintext: bytes, aad: bytes) -> bytes:
    """Seal `plaintext` so only the recovery key opens it. `aad` binds what it is (factory, KEK version)."""
    pk_x, pk_m = public.raw()
    eph = x25519.X25519PrivateKey.generate()
    ex = eph.public_key().public_bytes_raw()
    ss_x = eph.exchange(public.x25519)
    ss_m, ct_m = public.mlkem.encapsulate()
    key = _combine(ss_m, ss_x, ct_m, ex, pk_x, pk_m)
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    doc = {"v": FORMAT, "kem": KEM, "ex": b64e(ex), "cm": b64e(ct_m), "n": b64e(nonce), "ct": b64e(ct)}
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii")


def open_sealed(key: RecoveryKey, sealed: bytes, aad: bytes) -> bytes:
    try:
        doc = json.loads(sealed)
    except ValueError as exc:
        raise EnvelopeError("not a sealed recovery blob") from exc
    if not isinstance(doc, dict) or doc.get("v") != FORMAT or doc.get("kem") != KEM:
        raise EnvelopeError(f"not an {FORMAT} {KEM} blob")
    try:
        ex, ct_m = b64d(doc["ex"]), b64d(doc["cm"])
        pk_x, pk_m = key.public().raw()
        ss_x = key.x25519.exchange(x25519.X25519PublicKey.from_public_bytes(ex))
        ss_m = key.mlkem.decapsulate(ct_m)
        nonce, ct = b64d(doc["n"]), b64d(doc["ct"])
    except (KeyError, TypeError, ValueError) as exc:  # wrong lengths, a low-order point, a missing field
        raise EnvelopeError("recovery blob is malformed") from exc
    sym = _combine(ss_m, ss_x, ct_m, ex, pk_x, pk_m)
    try:
        return AESGCM(sym).decrypt(nonce, ct, aad)
    except InvalidTag as exc:
        raise EnvelopeError("recovery blob failed authentication (another recovery key, or altered)") from exc


def escrow_from_env() -> RecoveryPublic | None:
    """The recovery public key this install escrows to, or None when none is set. A set but unreadable key fails
    (never silently skips escrow)."""
    path = os.environ.get(PUBLIC_ENV, "").strip()
    if not path:
        return None
    return RecoveryPublic.parse(Path(path).read_text())


def escrow_aad(factory: str, version: int) -> bytes:
    from agent_factory.envelope import canonical

    return canonical({"use": "kek-escrow", "factory": factory, "version": version})


def restore(keyring_dir: Path, factory: str, key: RecoveryKey) -> list[int]:
    """Write back every escrowed KEK version that is missing from `keyring_dir`. Versions already there are left
    alone (never overwritten). Returns the versions restored."""
    restored = []
    for blob in sorted(keyring_dir.glob("v*.recovery")):
        stem = blob.stem[1:]
        if not stem.isdigit():
            continue
        version = int(stem)
        target = keyring_dir / f"v{version}.key"
        if target.exists():
            continue
        kek = open_sealed(key, blob.read_bytes(), escrow_aad(factory, version))
        if len(kek) != 32:
            raise EnvelopeError(f"escrow v{version} does not hold a 32-byte key")
        from agent_factory.envelope import _publish

        _publish(keyring_dir, target.name, kek)
        restored.append(version)
    return restored
