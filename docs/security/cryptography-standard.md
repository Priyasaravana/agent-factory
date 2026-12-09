# Cryptography and encoding standard

Status: adopted with [ADR-0055](../adr/0055-envelope-encryption.md) (proposed 2026-12-07). Applies to the factory and,
through the `security-pillar` skill, to every product it builds. Reviewed against the sources at the end on
2026-12-07; review again when one of them changes, and at least yearly (OWASP ASVS 5.0 V11.1: the inventory and
its post-quantum migration plan are kept current).

## 1. Rules in one page

1. **Use a vetted library, never our own crypto.** Python `cryptography` (OpenSSL), the platform's KMS, OpenBao/Vault
   transit. No home-made ciphers, padding, key mixing or secret sharing (ASVS V11.2).
2. **Keys are random, made by the machine, at least 128-bit strength.** OS CSPRNG only (`os.urandom`, `secrets`,
   `crypto/rand`, `crypto.randomBytes`). A key is never chosen or typed by a person, and never built from images,
   words or symbols: those only *carry* a key (QR, word list, base64url), they don't make it stronger.
3. **Encrypt data at rest with envelope encryption**: a fresh AES-256-GCM data key (DEK) per value, wrapped by a
   key-encryption key (KEK) kept away from the data (a KMS, OpenBao/Vault transit, or at least another folder than
   the database). Only wrapped DEKs are stored (OWASP Cryptographic Storage and Key Management cheat sheets).
4. **Bind context into every AEAD tag**: tenant, owner and purpose go in as associated data, so a ciphertext copied
   to another tenant, row or use fails to decrypt.
5. **One key per tenant.** A shared app-wide key gives no cryptographic isolation between tenants.
6. **Keys have versions, dates and an owner**; rotation re-wraps DEKs, and an old key is destroyed only after nothing
   is wrapped with it (NIST SP 800-57 Part 1).
7. **Plan for quantum computers now.** Symmetric AES-256 and SHA-256+ stay. Public-key RSA and elliptic curves are
   deprecated after 2030 and disallowed after 2035 (NIST IR 8547, final 2026-10-27): new key establishment that
   protects long-lived secrets uses a hybrid X25519 + ML-KEM-768 (FIPS 203); signatures get a dated move to ML-DSA
   (FIPS 204).
8. **Encoding is not encryption.** Base64, hex and URL encoding hide nothing.

## 2. Approved choices

| Use | Approved | Never |
|---|---|---|
| Data at rest | AES-256-GCM, 96-bit random nonce, one DEK per value; ChaCha20-Poly1305 where AES has no hardware support | ECB, CBC or CTR without a MAC, a reused nonce under one key, 3DES, Blowfish, RC4 |
| Key wrapping | AES-256-GCM with associated data (local), KMS / transit `encrypt` with context | storing a DEK unwrapped beside its data |
| KEK holding | customer KMS or HSM > OpenBao/Vault transit (`derived=true`, checked before use; context = tenant) > 0600 file outside the database | the key in the database, the image, `.env`, git, logs or a prompt |
| Random values | OS CSPRNG, ≥ 128 bits (tokens 256) | `random`, `Math.random`, timestamps, UUIDv1, counters |
| Passwords | Argon2id, or scrypt N=2^16 r=8 p=2 (OWASP), cost stored with the hash and raised on sign-in | encryption, plain or salted SHA-x, MD5 |
| Key derivation | HKDF-SHA256 from key material; Argon2id from a passphrase | a hash of a password as a key |
| Hash / MAC | SHA-256, SHA-384, SHA-512, SHA3; HMAC-SHA256 compared in constant time | MD5, SHA-1 for any security use |
| Signatures | Ed25519 or ECDSA P-256 / RSA-3072 with SHA-2 today; ML-DSA-65 (FIPS 204) added alongside by 2030 | RSA PKCS#1 v1.5 for new designs, SHA-1, DSA |
| Key establishment | hybrid X25519 + ML-KEM-768 for anything that must stay secret past 2030; X25519 alone for short-lived data | static RSA key transport, finite-field DH under 3072 bits |
| Transport | TLS 1.3 (1.2 minimum) with AEAD suites; the hybrid group X25519MLKEM768 where offered; HSTS | TLS ≤ 1.1, disabled verification |
| Tokens in URLs | base64url without padding (RFC 4648 §5) | standard base64 (`+`, `/`) in a URL |
| Text | UTF-8, NFC-normalised before comparing or hashing | comparing unnormalised text |
| Output | encode for the context: HTML, attribute, JS, URL, CSS; SQL only by parameters | string-built SQL or HTML |

## 3. Key lifecycle (NIST SP 800-57 Part 1)

| Stage | Factory rule |
|---|---|
| Generation | `os.urandom(32)` / `AESGCM.generate_key(256)` by the engine's own user; written whole to a temporary file, synced, linked into place (never two keys for one version, never a part-written key), mode 0600 in a 0700 folder; the escrow lands before the key |
| Storage | KEK: `<data>/keys/kek/<factory>/v<n>.key`, or the transit store (`AGENT_FACTORY_KEYRING=transit:<key>`). DEKs: wrapped only |
| Use | one DEK per value; one KEK per factory; a key file readable by others is refused |
| Rotation | `agent-factory keys rotate --confirm` adds a version; yearly, at the latest after 2^32 wraps, and at once on suspected exposure. `envelope.rewrap` moves values to the new version without re-encrypting them |
| Retirement | `LocalKeyring.retire(n)` once no envelope names `local:n` (`envelope.key_id`); it deletes the key and its escrow, so a retired key can't be recovered; never the current version. Transit: the store's `rewrap` and `min_decryption_version` |
| Recovery | every KEK version is escrowed to an offline recovery key (hybrid X25519 + ML-KEM-768) when `AGENT_FACTORY_RECOVERY_PUBLIC_KEY` is set; `agent-factory keys recover --key-file` writes back what is missing |
| Recovery key holders | made once with `agent-factory keys recovery-init --out FILE` on a trusted machine, then moved offline: paper or a hardware token in two places, or split between holders by OpenBao's Shamir unseal (3 of 5). The factory never holds the private half |
| Destruction | delete the key file and its escrow; backups older than the retention keep their own copy until they expire |

## 4. Tenant separation

The factory's tenancy rule (ADR-0051 §9): **one factory serves one customer**, and a hosted service runs one isolated
factory per customer (its own state, credentials and execution); customer code never runs in shared execution.
Cryptography adds a second wall under that one:

| Layer | Rule | Proof |
|---|---|---|
| Keys | one KEK per factory (folder per factory id, or a transit key derived per factory id) | `test_another_factory_cannot_open_even_with_the_scope_rewritten`, transit test |
| Keyring | a keyring serves only its own factory, refuses any other scope | `test_keyring_never_seals_for_another_factory` |
| Envelope | scope (factory, owner kind, owner id, purpose) is in both AEAD tags; the caller states the scope it expects | `test_envelope_moved_to_another_owner_or_purpose_fails` |
| No default tenant | a scope with any part missing is refused | `test_no_default_tenant_or_owner` |
| Recovery | escrow is bound to its factory and key version | `test_escrow_is_bound_to_its_factory_and_version` |
| Before self-service SaaS | the two-tenant test (ADR-0051 §9) over products, evidence, secrets and jobs | roadmap gate, not built yet |

Products the factory builds that hold several customers' data must do the same: a key per tenant, tenant id in the
associated data, every query and job scoped on the server, and a test that tenant A can't read tenant B
(`security-pillar` skill, "Cryptography and encoding").

## 5. Cryptographic inventory of the factory (ASVS V11.1)

| What | Algorithm | Where the key lives | Quantum status | Plan |
|---|---|---|---|---|
| Data at rest (ADR-0055) | AES-256-GCM DEK per value, AES-256-GCM KEK wrap | `<data>/keys/kek/<factory>/` or transit | safe (256-bit symmetric) | first consumers in the next slice (§7) |
| KEK recovery escrow | X25519 + ML-KEM-768 → HKDF-SHA256 → AES-256-GCM | public half on the host, private half offline | safe (hybrid) | — |
| Evidence signatures (ADR-0050, 0054) | SSHSIG Ed25519; ECDSA P-256 / RSA-SHA2 in a customer KMS | `<data>/keys/evidence/` or the KMS | deprecated after 2030 | add an ML-DSA-65 signature beside SSHSIG once a verifier format is agreed; before 2030 |
| Licence keys (ADR-0051) | Ed25519 | issuer offline; public keys in `issuers.txt` | deprecated after 2030 | ML-DSA-65 issuer key beside Ed25519 before 2030 |
| Passwords (auth) | scrypt N=2^16 r=8 p=2, 16-byte salt, cost per hash, at most 4 hashes at once | auth DB | safe | raised from N=2^14 in this change (S-14); old hashes re-hashed at sign-in (until then such an account answers a little faster than an unknown name) |
| Sessions, API tokens | 256-bit `token_urlsafe`; stored as SHA-256 | auth DB | safe | — |
| SSO state, gateway proof | 256-bit random, compared in constant time | memory / `factory-init` secret | safe | — |
| SAML / OIDC | signxml (RSA/ECDSA), the identity provider's JWKS | the identity provider | deprecated after 2030 | follows the identity providers |
| SIEM audit chain (ADR-0053) | SHA-256 hash chain | — | safe | — |
| Backups (S-17) | age, X25519 recipient | recipient key with the operator | vulnerable to "harvest now, decrypt later" | use an age post-quantum hybrid recipient (age 1.3+, `age-keygen -pq`) once checked on the reference install |
| Transport | nginx on loopback for local installs; TLS is the host's or the ingress's | — | depends on the terminator | require TLS 1.3 with X25519MLKEM768 where the ingress offers it |

## 6. OWASP mapping

| Reference | What covers it |
|---|---|
| ASVS 5.0 V11.1 inventory and documentation | §5 above; this page reviewed yearly |
| ASVS 5.0 V11.2 secure implementation, crypto agility | vetted library only; versioned formats (`afe1`, `afr1`) and key ids, so algorithms and keys can change |
| ASVS 5.0 V11.3 encryption algorithms | AES-256-GCM, no unauthenticated modes, nonces never reused |
| ASVS 5.0 V11.4 hashing and password storage | scrypt at OWASP cost with stored parameters; SHA-256+ |
| ASVS 5.0 V11.5 random values | OS CSPRNG, 128 bits minimum |
| ASVS 5.0 V11.6 public-key cryptography, V11.1 post-quantum plan | hybrid ML-KEM-768 for recovery; dated ML-DSA plan for signatures |
| ASVS 5.0 V13 configuration (secrets) | references, files not `.env` values (S-06); KEK outside the database |
| ASVS 5.0 V14 data protection | envelope encryption with scope binding |
| OWASP Top 10:2025 A04 Cryptographic Failures | §1 to §3 |
| OWASP Top 10:2025 A01 Broken Access Control | §4, tenant separation |

## 7. Not done yet (next slices, in the roadmap)

- **Consumers.** Encrypt the values that are sensitive at rest today: holdout scenarios, admin-made repository
  source settings, and secrets once the secret store lands (ADR-0038). Each moves through `envelope.encrypt` with
  its scope, with a migration that re-reads and re-seals old plaintext once.
- **Customer KMS as KEK** (licensed, beside ADR-0054 signing): a `key_encryption` extension point added in core first.
- **ML-DSA signatures** for evidence and licences, hybrid with Ed25519, before 2030.
- **Post-quantum backups** with age's hybrid recipient.
- **The two-tenant test** before any self-service SaaS (ADR-0051 §9).

## Sources

- OWASP ASVS 5.0.0 (May 2025), chapter V11 Cryptography: https://github.com/OWASP/ASVS
- OWASP Top 10:2025, A04 Cryptographic Failures: https://owasp.org/Top10/2025/A04_2025-Cryptographic_Failures/
- OWASP Cryptographic Storage, Key Management and Password Storage cheat sheets: https://cheatsheetseries.owasp.org/
- NIST SP 800-57 Part 1 (key management), SP 800-38D (GCM), SP 800-227 (KEMs, final 2025-09-18)
- NIST FIPS 203 (ML-KEM), FIPS 204 (ML-DSA), FIPS 205 (SLH-DSA), all 2024-08-13
- NIST IR 8547, Transition to Post-Quantum Cryptography Standards (final 2026-10-27): https://csrc.nist.gov/pubs/ir/8547/final
- X-Wing hybrid KEM (draft-connolly-cfrg-xwing-kem), for the recovery combiner's inputs
