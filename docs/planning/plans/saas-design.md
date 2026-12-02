# Design: hosted Agent Software Factory (SaaS)

Status: **design only** (phase E, decided 2026-11-21: no hosted service in December). Proposed by Claude
2026-12-02 for Saravana's review; the open calls at the end use the plan's proposed answers until he decides.
Context: [open-source-release.md](open-source-release.md) §SaaS, [ADR-0051 §9](../../adr/0051-open-core-seam.md)
(tenancy belongs to the core), [vision.md](../vision.md) ("not hosted SaaS until there is a team to run one").

## What we are designing
Two offers, in order:
1. **Managed single-tenant (2027 H1, through consulting).** One isolated factory per customer, run by the practice
   on infrastructure we operate. No shared control plane yet: each customer gets their own URL and sign-in.
2. **Self-serve multi-tenant (2027 H2 at the earliest).** A shared **control plane** that signs people in, knows
   which customers they belong to, and routes them to **their customer's factory**. Tenants never share a factory:
   agents run customer code, so state, credentials and execution stay per customer.

Neither is a new product. Both run the same images as a self-hosted install (core or enterprise), deployed by the
Helm chart, with the differences below living in a private `ops` repository (infrastructure, provisioning, runbooks),
never in the product code.

## Architecture
```
                 ┌──────────────── control plane (shared) ─────────────────┐
 person ──TLS──► │ edge (WAF, rate limits) ─► sign-in (auth service + SSO) │
                 │ tenant directory: tenants, memberships, roles, plans    │
                 │ router: tenant ─► that tenant's factory URL             │
                 │ metering (from the model-gateway meters), billing       │
                 │ status page, support access (break-glass, recorded)     │
                 └────────────────────────────┬────────────────────────────┘
                                              │ signed tenant assertion
                ┌─────────────────────────────┼─────────────────────────────┐
                ▼                             ▼                             ▼
     tenant A: own namespace/cluster   tenant B: …                  tenant C: …
     factory + dind + auth + web       (same chart, own volumes,    (dedicated cluster
     own DB, volumes, evidence key,     own secrets, own egress)      for regulated plans)
     own model-gateway virtual keys
     products deploy to A's clusters
```

### Isolation (the non-negotiables)
- **Execution:** one factory per tenant, each in its own namespace on dedicated node pools (the Docker sidecar is
  privileged: ADR-0018), or its own cluster for regulated plans. No tenant's code ever runs on another's nodes.
- **State:** each factory keeps its own database and volumes; backups are per tenant, encrypted with a per-tenant key.
- **Credentials:** each tenant's tokens live in its own secret store path; the control plane holds none of them.
  Model access is a per-tenant virtual key at the gateway (ADR-0036), capped by plan.
- **Evidence:** each tenant has its own signing key (or their own KMS key, licensed). A signer or audit destination
  a tenant configured never falls back to another tenant's or the platform's (ADR-0051 §3, §9).
- **Network:** a factory reaches only its tenant's targets and the egress allowlist; factories can't reach each
  other or the control plane's stores.

### Tenancy in the core (before self-serve, not before managed single-tenant)
Per ADR-0051 §9 the core, not `licensed/`, will:
- establish the principal and check their membership on every request;
- bind the active tenant to the request and to every job it starts (watch, drills, PR loop);
- deny a request or job without a tenant in a hosted deployment (never a default tenant);
- enforce ownership of every product, change, evidence folder, secret and job.
Phase D's factory scope (`X-Auth-Factory`, `identity.out_of_scope`) is the first piece: a request scoped to another
factory is refused. The control plane sends that scope with a signed assertion, verified like the gateway proof.

**Gate before self-service sign-up:** the two-tenant test proves that tenant A's admin can't read or change B's
products, evidence, secrets or jobs, and that removing someone from A leaves their membership of B intact.

## Lifecycle of a tenant
1. **Sign-up / contract:** the directory records the tenant, plan and first admin.
2. **Provision** (`ops`, idempotent): namespace or cluster, volumes, secrets path, gateway key, evidence key, DNS,
   the Helm release by digest. Done when the factory's readiness checks pass and the admin signs in.
3. **Operate:** upgrades roll tenant by tenant (canary tenants first); each factory keeps its own restore drill and
   Git mirror (phase A); the status page shows the control plane and each region.
4. **Offboard:** export everything (evidence bundles with the public key, the product record, the audit log),
   archive for the contract's retention, then destroy keys and volumes and record a signed decommission record.

## Metering and plans
Usage comes from records we already keep: model spend per call (observe.AgentCall and gateway meters), changes
delivered, products under operate, seats. Plans cap model spend through the gateway's virtual-key budgets, so a
runaway agent hits a cap, not an invoice.

## Security and compliance
- Support access is break-glass only: time-bound, approved by the tenant's admin, recorded in their audit log.
- Our own controls map to ISO 27001 Annex A and SOC 2 with the compliance pack's facts for each tenant; a SOC 2
  Type I for the service is a precondition for self-serve, not for managed single-tenant.
- Data residency: one region per tenant (UK and EU first), chosen at sign-up; backups stay in that region.

## Costs (rough, to check before pricing)
A tenant factory needs about 4 vCPU and 16 GB while building (the Docker sidecar dominates) and far less idle.
Managed single-tenant is priced per factory plus model usage at cost with a margin; self-serve needs idle
scale-down of the build sidecar to be viable, which is engineering work we haven't done.

## Not decided (proposed answers, for Saravana)
| Question | Proposed |
|---|---|
| Cloud for the first managed tenants | One cloud, the customer's region (UK first); two-cloud recovery stays the self-hosted drill's |
| Factory per namespace or per cluster | Namespace on dedicated node pools by default; a cluster for regulated plans |
| Who holds model credentials | The tenant's own key by default; ours at cost with a margin as an option |
| Control plane: build or buy sign-in | Reuse the auth service with SSO; add a tenant directory beside it |
| When to start self-serve | After the first two managed tenants and the two-tenant test |

## What has to exist first
- Managed single-tenant: the Helm chart (phase E), the recovery runbook and mirror (phase A), the private `ops`
  repo, and a person on call.
- Self-serve: tenancy in the core, the two-tenant test, metering into billing, idle scale-down, SOC 2 Type I.
