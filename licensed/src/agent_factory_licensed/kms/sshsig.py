# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""SSHSIG for keys held in a KMS (ADR-0054): ECDSA P-256 and RSA (PKCS#1 v1.5, SHA-512 or SHA-256).

The core checks these (`agent_factory.signing.check`) and so does `scripts/verify-evidence.py` and OpenSSH's
`ssh-keygen -Y verify`. This module only encodes: it never imports the core (ADR-0051). What a KMS is asked to sign
is a digest of SSHSIG's signed data, never the manifest itself.
"""

from __future__ import annotations

import base64
import hashlib
import struct

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

NAMESPACE = "agent-factory-evidence"
IDENTITY = "agent-factory-evidence"
ECDSA_P256 = "ecdsa-sha2-nistp256"
SSH_RSA = "ssh-rsa"
ED25519 = "ssh-ed25519"
RSA_MIN_BITS = 2048
_MAGIC = b"SSHSIG"
_BEGIN, _END = "-----BEGIN SSH SIGNATURE-----", "-----END SSH SIGNATURE-----"

PublicKey = ec.EllipticCurvePublicKey | rsa.RSAPublicKey


class KeyRefused(ValueError):
    """A key the evidence format doesn't accept (another curve, a short RSA key, ed25519 in a KMS we can't use)."""


def _string(b: bytes) -> bytes:
    return struct.pack(">I", len(b)) + b


def _mpint(n: int) -> bytes:
    return _string(b"" if n == 0 else n.to_bytes((n.bit_length() + 8) // 8, "big"))


def _read_string(buf: bytes, at: int) -> tuple[bytes, int]:
    if at + 4 > len(buf):
        raise ValueError("truncated")
    (n,) = struct.unpack(">I", buf[at : at + 4])
    if at + 4 + n > len(buf):
        raise ValueError("truncated")
    return buf[at + 4 : at + 4 + n], at + 4 + n


def accepted(public: object) -> PublicKey:
    """The key, if evidence may be signed with it; raises KeyRefused otherwise."""
    if isinstance(public, ec.EllipticCurvePublicKey):
        if not isinstance(public.curve, ec.SECP256R1):
            raise KeyRefused(f"only P-256 ECDSA keys sign evidence, not {public.curve.name}")
        return public
    if isinstance(public, rsa.RSAPublicKey):
        if public.key_size < RSA_MIN_BITS:
            raise KeyRefused(f"RSA keys need at least {RSA_MIN_BITS} bits, this one has {public.key_size}")
        return public
    raise KeyRefused("the KMS key must be ECDSA P-256 or RSA (2048 bits or more) for signing")


def from_der(der: bytes) -> PublicKey:
    """A SubjectPublicKeyInfo (DER) as the KMS returns it."""
    try:
        key = serialization.load_der_public_key(der)
    except ValueError as exc:
        raise KeyRefused("the KMS returned a public key that can't be read") from exc
    return accepted(key)


def blob(public: PublicKey) -> bytes:
    if isinstance(public, ec.EllipticCurvePublicKey):
        point = public.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return _string(ECDSA_P256.encode()) + _string(b"nistp256") + _string(point)
    n = public.public_numbers()
    return _string(SSH_RSA.encode()) + _mpint(n.e) + _mpint(n.n)


def fingerprint(key_blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(key_blob).digest()).decode().rstrip("=")


def public_line(key_blob: bytes) -> str:
    kt, _ = _read_string(key_blob, 0)
    return f"{kt.decode()} {base64.b64encode(key_blob).decode()}"


def blob_from_line(line: str) -> bytes | None:
    """The wire blob in a `<type> AAAA… [comment]` line, for the three accepted types; None otherwise."""
    parts = line.split()
    for i, p in enumerate(parts[:-1]):
        if p in (ED25519, ECDSA_P256, SSH_RSA):
            try:
                b = base64.b64decode(parts[i + 1], validate=True)
                kt, _ = _read_string(b, 0)
            except ValueError:
                return None
            return b if kt.decode(errors="replace") == p else None
    return None


def signed_data(message: bytes) -> bytes:
    """What SSHSIG signs: the preamble, namespace and the message's SHA-512."""
    return (
        _MAGIC
        + _string(NAMESPACE.encode())
        + _string(b"")
        + _string(b"sha512")
        + _string(hashlib.sha512(message).digest())
    )


def scheme(public: PublicKey, rsa_hash: str = "sha512") -> tuple[str, str]:
    """(SSH signature algorithm, the hash the KMS signs a digest of) for this key."""
    if isinstance(public, ec.EllipticCurvePublicKey):
        return ECDSA_P256, "sha256"
    if rsa_hash not in ("sha512", "sha256"):
        raise KeyRefused(f"RSA signing with {rsa_hash} is not accepted")
    return f"rsa-sha2-{rsa_hash[3:]}", rsa_hash


def digest(public: PublicKey, data: bytes, rsa_hash: str = "sha512") -> bytes:
    _, h = scheme(public, rsa_hash)
    return hashlib.new(h, data).digest()


def ecdsa_der_from_raw(raw: bytes) -> bytes:
    """r||s (JOSE, as Azure Key Vault returns ES256) to DER."""
    if len(raw) != 64:  # noqa: PLR2004 — two 32-byte P-256 numbers
        raise ValueError("an ES256 signature is 64 bytes")
    return encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))


def verify(public: PublicKey, kms_signature: bytes, data: bytes, rsa_hash: str = "sha512") -> None:
    """Check what the KMS returned (DER for ECDSA, raw for RSA) over the signed data; raises InvalidSignature."""
    if isinstance(public, ec.EllipticCurvePublicKey):
        public.verify(kms_signature, data, ec.ECDSA(hashes.SHA256()))
    else:
        h: hashes.HashAlgorithm = hashes.SHA512() if rsa_hash == "sha512" else hashes.SHA256()
        public.verify(kms_signature, data, padding.PKCS1v15(), h)


def armor(public: PublicKey, kms_signature: bytes, rsa_hash: str = "sha512") -> str:
    """The armored SSHSIG over `signed_data`, from the KMS's signature (DER for ECDSA, raw for RSA)."""
    sig_type, _ = scheme(public, rsa_hash)
    if isinstance(public, ec.EllipticCurvePublicKey):
        r, s = decode_dss_signature(kms_signature)
        raw = _mpint(r) + _mpint(s)
    else:
        raw = kms_signature
    body = (
        _MAGIC
        + struct.pack(">I", 1)
        + _string(blob(public))
        + _string(NAMESPACE.encode())
        + _string(b"")
        + _string(b"sha512")
        + _string(_string(sig_type.encode()) + _string(raw))
    )
    b64 = base64.b64encode(body).decode()
    return "\n".join([_BEGIN, *(b64[i : i + 70] for i in range(0, len(b64), 70)), _END]) + "\n"


__all__ = [
    "InvalidSignature",
    "KeyRefused",
    "PublicKey",
    "accepted",
    "armor",
    "blob",
    "blob_from_line",
    "digest",
    "ecdsa_der_from_raw",
    "fingerprint",
    "from_der",
    "public_line",
    "scheme",
    "signed_data",
    "verify",
]
