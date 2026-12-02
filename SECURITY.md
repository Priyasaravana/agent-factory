# Security policy

## Reporting a vulnerability
Please report privately, never in a public issue or pull request:
- GitHub: **Security → Report a vulnerability** on this repository (private advisory), or
- email the maintainers at the address in the repository's profile, with "SECURITY" in the subject.

Tell us what you found, how to reproduce it, the version or commit, and what an attacker could do with it. We
acknowledge within **3 working days**, agree a fix and disclosure date with you, and credit you in the advisory
unless you prefer otherwise. Please give us **90 days** before public disclosure, or less once a fix is released.

## Supported versions
The latest release and `main`. Before v1.0, fixes land in the next release; there are no back-ports.

## What is in scope
The factory (engine, auth service, web gateway, images, Helm chart), the scripts in this repository, and the stack
packs' templates. Products the factory builds are their owners' to secure, though a template flaw that every product
inherits is in scope.

## How the factory protects itself
The threat model and the assessments are in [docs/security/](docs/security/): sandboxed agents and agent-written code,
an engine that only answers the gateway, signed evidence anyone can verify, locked and scanned images, and secrets as
references. Residual risks are stated in the ADRs (for example ADR-0018 on the privileged Docker-in-Docker container).
