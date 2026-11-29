# ADR-0054: Evidence signed with a key in the customer's KMS

**Status:** proposed · 2026-11-28 (phase D, paid feature `kms`). Number taken after ADR-0053 (SIEM delivery, PR
#223); it may need a bump if another branch takes 0054 first.

## Context
ADR-0050 signs every sealed manifest with an ed25519 key kept in the factory's data folder. Anyone who checks a
downloaded bundle against a published fingerprint can tell it hasn't changed, but anyone with write access to that
folder (or its backups) can also sign. Regulated customers want the private key somewhere the factory host can't
read: their own KMS or HSM, with their own access policy, audit trail and rotation. ADR-0051 left a seam for this:
the `evidence_signer` extension point, used only when named (`AGENT_FACTORY_EVIDENCE_SIGNER`), failing closed with
`SignerUnavailable`, and never falling back to the local key.

Two facts shape the design. KMSs don't all hold ed25519 keys, but every major one holds ECDSA P-256 and RSA keys
that sign a digest. And OpenSSH's SSHSIG, our signature format, already defines `ecdsa-sha2-nistp256` and
`rsa-sha2-512` / `rsa-sha2-256`, which `ssh-keygen -Y verify` checks.

## Decision
1. **The format stays SSHSIG; the key types widen.** The core's `signing.check` and `scripts/verify-evidence.py`
   accept, besides ed25519: ECDSA on P-256 (`ecdsa-sha2-nistp256`), and RSA of 2048 bits or more with SHA-2
   (`rsa-sha2-512`, `rsa-sha2-256`). Never SHA-1 RSA, never another curve, never a signature algorithm that doesn't
   go with its key's type. The verifier still needs only Python's standard library plus `cryptography`, or OpenSSH,
   and still never trusts a key from inside the bundle. Verifying stays in core; only signing is licensed.
2. **The licensed signer (`licensed/…/kms`, feature `kms`)** signs with a key in AWS KMS, Google Cloud KMS or Azure
   Key Vault / Managed HSM. It sends only a digest of SSHSIG's signed data (never the manifest), checks the
   signature it gets back against the key's public half before anything is written, and armors it as SSHSIG. No
   cloud SDK: plain HTTPS from the standard library (certificates checked, no redirects, bounded time and size),
   SigV4 for AWS, OAuth tokens for Google and Azure, because the enterprise image installs `licensed/` without
   dependencies. PKCS#11 (an on-premises HSM) is not built: it needs a native module per vendor; it can come
   behind the same `KeyService` interface.
3. **Credentials are workload identity first, files second (S-06).** AWS: web identity (`AWS_ROLE_ARN` +
   `AWS_WEB_IDENTITY_TOKEN_FILE`, EKS IRSA), else an access key with the secret in a mounted file. Google: a service
   account key file, else the metadata server (GKE Workload Identity). Azure: workload identity
   (`AZURE_FEDERATED_TOKEN_FILE`), else a client secret in a file, else the managed identity. Never on a command
   line, never in a URL, never logged. Plain http only to the cloud's fixed metadata address or to loopback (an
   emulator in a test).
4. **Fail closed, always.** No licence (checked before each signature, `licence.Live`), the KMS unreachable after
   three tries (backoff 0.5 s, 1.5 s; 429 and 5xx retried, other refusals not), a key that isn't the pinned one
   (`AGENT_FACTORY_KMS_FINGERPRINT`), a key that differs from the one this factory already signed with under the
   same name, a reply that doesn't check: nothing is signed. The core makes that visible:
   - the seal is **signed before anything of it is written** (`evidence.seal`, and the decommission record), so a
     signer that fails leaves the earlier seal and signature exactly as they were;
   - the failure is an `evidence_seal_failed` event (level error, with the reason), the change still stops
     normally (a seal never fails a change), the evidence panel says "not sealed" with the reason, and Needs-you
     shows **Seal the evidence again** (`reseal`, blocking, for the product's creator, owner or an admin);
   - `POST /api/changes/{id}/evidence/seal` seals it again once the cause is fixed;
   - a signer that can't even be set up (a missing setting) is `SignerUnavailable` with its reason, and then no
     key is trusted, rather than some other key.
5. **Trust never needs the KMS, and widens only by name.** A key's public half is cached in
   `<data>/keys/evidence/kms/` the first time it is fetched, so checking evidence works with the KMS down. The
   trusted set is the current key plus the fingerprints listed in `AGENT_FACTORY_KMS_ALSO_TRUST`: a rotated KMS key,
   or the factory's local key for evidence sealed before the switch. The local key is **not** trusted by default
   once a KMS signs: its private half is still on the host, which is what the customer is moving away from.
6. **Rotation is the KMS's.** Make a new key or key version there, add the old fingerprint to
   `AGENT_FACTORY_KMS_ALSO_TRUST`, point `AGENT_FACTORY_KMS_KEY` and the pin at the new one, restart, publish the new
   fingerprint. `agent-factory evidence-key show` and `GET /api/evidence/key` say where the key is held (`kind`,
   `key_ref`); `evidence-key rotate` refuses for a KMS key and says what to do instead. Keys are named by version
   where the KMS has versions (Cloud KMS, Key Vault); an AWS alias works but can be re-pointed, so it should be
   pinned.

## Consequences
- A bundle signed in a KMS verifies with the standard tools and one fingerprint, like any other.
- The factory host can no longer forge evidence that verifies against the customer's published fingerprint, as long
  as the key's policy allows only `GetPublicKey`/`Sign` (or the providers' equivalents) for the factory's identity.
  It can still ask the KMS to sign while it holds that identity: the KMS's own audit log records every signature.
- Two KMS calls per process for the public key (then cached in memory), one per seal. A KMS outage delays sealing,
  never a change; sealing is retried by a person, with the reason on screen.
- Without a pin, someone who can write the factory's data folder could replace the cached public key; the next
  signature then fails its self-check and stops signing, but until then the factory's own view of old evidence
  could be misled. Pinning closes that; the external verifier is unaffected either way.
- Not built: PKCS#11 / on-premises HSMs, and a key per product (one factory, one customer: ADR-0051 §9).

## Best practices
Mapped to [practices.md](../practices.md) and the [threat model](../security/threat-model.md).

| Practice | How this decision meets it |
|---|---|
| §7 Security: secrets | The private key never leaves the customer's KMS or HSM; credentials are short-lived workload identity first, mounted files second (S-06); nothing on argv, in URLs or logs. |
| §7 Security: least privilege | The factory's identity needs only "get public key" and "sign" on one key; only a digest is sent. |
| §7 Security: fail closed | No licence, no KMS, a wrong key or a bad reply: nothing is signed and nothing of the seal is written; never the local key instead. |
| §7 Security: integrity | Standard SSHSIG over P-256 or RSA with SHA-2 only; every KMS reply is checked before use; Cloud KMS CRC32C checked both ways; key pinning. |
| §6 Enterprise governance | Signing is audited in the customer's own KMS; rotation follows their key policy; earlier keys stay trusted only when named. |
| §5 Reliability | Bounded retries with backoff for transient failures; trust needs no network; an outage is shown with a one-click retry. |
| Compliance & evidence | Bundles stay checkable by anyone with `ssh-keygen` or the standalone verifier. |
