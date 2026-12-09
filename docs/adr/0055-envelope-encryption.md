# ADR-0055: Envelope encryption, per-factory keys and the cryptography standard

**Status:** proposed · 2026-12-07. Asked for by Saravana 2026-12-07 ("make sure the factory is safe for tenant
separation, with current key generation and encryption, and OWASP applied, for the factory and the products it
makes"). Number taken after ADR-0054; ADR-0038 stays reserved for the secret store.

## Context
The factory signs evidence (ADR-0050, ADR-0054) and encrypts backups (S-17), but nothing encrypts sensitive values
*inside* the running factory, and there was no written cryptography standard or inventory, which OWASP ASVS 5.0
V11.1 asks for. NIST IR 8547 (final 2026-10-27) now deprecates every quantum-vulnerable public-key algorithm after
2030, including Ed25519 and P-256, so the inventory needs a dated post-quantum plan. Tenancy is the core's
(ADR-0051 §9: one factory per customer); keys should follow the same boundary, so isolation doesn't rest on access
checks alone.

## Decision
1. **Envelope encryption** (`envelope.py`): AES-256-GCM with a fresh 256-bit DEK and a 96-bit random nonce per
   value; the DEK is wrapped by a KEK; only the wrapped DEK is stored. Format `afe1` (JSON, base64url fields), with
   the key id in every envelope.
2. **The scope is bound, and required.** Every envelope belongs to a `Scope(factory, kind, id, purpose)`; all four
   parts are required (no default tenant), the scope is the associated data of both AEAD tags, and the caller passes
   the scope it expects. The data's associated data leaves out the key id, so rotation re-wraps DEKs without
   re-encrypting data (`rewrap`).
3. **One KEK per factory, held outside the data.** `LocalKeyring` keeps versioned KEKs in
   `<data>/keys/kek/<factory>/v<n>.key` (0600, `O_EXCL`, refused if readable by others); a keyring refuses any other
   factory. `TransitKeyring` keeps the KEK in OpenBao or Vault transit with the factory id as the key-derivation
   context (a derived key per factory; a key that isn't derived is refused) and the scope as associated data; https only off loopback, the token as a
   header, no redirects. `AGENT_FACTORY_KEYRING` picks one; an unknown or broken choice fails closed.
4. **Recovery key, post-quantum.** An offline key pair made at a key ceremony (`agent-factory keys recovery-init`);
   when its public half is set (`AGENT_FACTORY_RECOVERY_PUBLIC_KEY`), every new KEK version is sealed to it before the
   key is written, with a hybrid X25519 + ML-KEM-768 KEM (FIPS 203; combined through
   HKDF-SHA256 as an SP 800-56C two-step KDF over both ciphertexts and public keys) and AES-256-GCM, bound to factory and version; retiring a version deletes its escrow too. `agent-factory keys recover` restores missing versions.
   Splitting the private half between holders uses OpenBao's Shamir unseal or two offline copies; we write no secret
   sharing of our own.
5. **Passwords at OWASP cost** (S-14): scrypt N=2^16, r=8, p=2 with the cost stored in each hash; older hashes still
   verify and are re-hashed at the next successful sign-in; a stored cost outside the accepted range is refused.
6. **A written standard** (`docs/security/cryptography-standard.md`): approved and forbidden algorithms and encodings,
   key lifecycle, tenant separation, the factory's cryptographic inventory with each item's quantum status and plan.
   The same rules reach generated products through the `security-pillar` skill.

## Consequences
- Values can be sealed per factory and per owner now; the first consumers (holdout scenarios, admin-made repository
  sources, secrets with ADR-0038) are the next slice, each with a one-time re-seal of old plaintext.
- A local KEK still lives on the factory host (in another folder from the database, in encrypted backups). Moving it
  off the host is transit today and a customer KMS (a `key_encryption` point in core, then licensed) later.
- Losing every KEK version and the recovery key loses the data sealed with them, by design.
- Evidence and licence signatures, SAML/OIDC and age backups stay classical for now; the standard dates their moves.

## Best practices
Mapped to [practices.md](../practices.md) and the [threat model](../security/threat-model.md).

| Practice | How this decision meets it |
|---|---|
| §7 Security: secrets | KEKs never in the database, image, `.env` or logs; DEKs stored only wrapped; no error carries key material |
| §7 Security: least privilege / tenancy | one KEK per factory; scope required and bound into the tags; a keyring serves one factory (ADR-0051 §9) |
| §7 Security: fail closed | unknown keyring, unreadable recovery key, loose key permissions, altered envelopes: refused, never a fallback |
| §7 Security: integrity | AEAD on data and on wrapped keys; rewrap proves the data opens before re-wrapping |
| §7 Security: OWASP ASVS 5.0 V11, Top 10:2025 A04 | vetted library, AES-256-GCM, CSPRNG keys, OWASP password cost, crypto inventory and post-quantum plan |
| §7 Reliability | versioned keys, rotation without re-encryption, offline recovery of every version |
| Compliance & evidence | NIST SP 800-57 lifecycle written down; FIPS 203 hybrid for long-lived recovery secrets |
