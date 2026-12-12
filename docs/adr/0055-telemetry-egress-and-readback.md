# ADR-0055: Products' telemetry: engine-owned egress, readback by owner, proved live

**Status:** proposed · 2026-12-01 (phase C, telemetry O4–O6;
[plans/telemetry-standards.md](../planning/plans/telemetry-standards.md)).

## Context
O1–O3 put the factory and both stack packs on one log contract, with OpenTelemetry traces and Prometheus metrics,
and a tested redaction boundary. Nothing yet sends a product's signals anywhere. Sending them means a pod in the
product's namespace talking to something outside it. That is exactly what S-02 closed: the engine applies a
default-deny egress policy before every release, and refuses a chart that ships anything that widens it.

Three facts shape the design. The product's chart is agent-written, so it can't be trusted to render egress rules.
The standard NetworkPolicy API has no host-name selector, and backends sit behind changing addresses, so "only this
backend" needs a plugin-specific or out-of-cluster mechanism. And a policy that the API server accepted proves
only that a CRD exists, not that the network plugin enforces it.

## Decision
1. **Three modes per product** (`Product.telemetry`): `off` (the default: nothing leaves), `existing` (the
   organisation's collector; the factory deploys none) and `bundled` (one product-scoped collector, a
   factory-owned release of `cluster/charts/telemetry-collector`; with no backend address it runs the debug
   exporter and nothing leaves). The app's chart gets only the `OTEL_*` environment; the factory and product ids in
   it come from the engine.
2. **Egress is the engine's, one adapter per mechanism** (`telemetry/egress.py`): `fqdn-cilium`, `fqdn-gke`,
   `fqdn-openshift`, `fqdn-calico`, `fqdn-antrea`, `mesh-istio`, and the universal `egress-proxy`, `cidr`,
   `external`, plus `unenforced`, which must be acknowledged. An in-cluster collector is reached by namespace and pod
   selector. Every object carries `app.kubernetes.io/managed-by: agent-factory`, this factory's id and a spec hash.
   The chart guard (`widening`) is unchanged: a product chart that renders any of these kinds is still refused.
3. **Fail closed before anything is installed.** No mechanism, a mechanism whose API the cluster doesn't serve, a
   plain-HTTP or credential-carrying endpoint, `unenforced` unacknowledged, a bundled collector without a
   digest-pinned image: the deploy is refused, naming what this cluster supports.
4. **Readback by owner, after every release.** Every kind that can widen egress is read back, cluster-scoped kinds
   included, and sorted by owner (`egress.classify`): this factory's own objects are compared with a fresh render
   (drift is re-applied and fails the deploy); this release's objects that widen are removed and fail it;
   **anything else is never changed or deleted**: if it widens the product's egress, the deploy holds as a person's
   decision (`RequiredAction` `foreign_egress`) and names it; another factory's objects are ignored. The removals
   `app_network.after_release` made since S-02 come under the same rule: a ClusterRoleBinding the factory didn't make
   is held and named, no longer deleted.
5. **"Enforced" is measured.** After readback a short-lived probe pod with the exporter's labels must reach the
   backend (or the proxy) and must fail to reach another host, an IP literal, the backend on another port, the
   metadata address and a pod in another namespace. Any must-fail case that connects fails the deploy. The result is
   evidence (`artifacts/<change>/telemetry-egress.json`). An adapter is **preview** until that check has passed on a
   real cluster of its type (`telemetry.supported_for_production`, recorded by O7); preview and `unenforced` block
   the production readiness tier.
6. **Readback from a backend needs declared isolation.** Test connection goes hop by hop (settings, egress,
   collector, backend) and says "Verified at destination" only when the backend's own query finds the test record
   for this factory and product. A query adapter declares `tenant-credential` or `dedicated`; one that declares
   neither is never read back from. Test records never count as real data.
7. **Metrics keep their meaning through the move** (O5): packs fastapi-service 1.4.0 and nextjs-web 1.8.0 emit the
   stable `http.server.request.duration` histogram beside the old counter; the watch reads the histogram's `_count`
   and falls back to `http_requests_total` for products still on an earlier pack version, and lists them
   (`GET /api/operations/old-counter`).

## Consequences
- A cluster whose plugin doesn't enforce what it accepts fails the deploy at the probe, not silently in production.
- A platform team's own wide policy holds a product's deploy until someone looks; the factory never edits it.
- The cluster images (collector, probe) must be pinned in the factory config before bundled mode or the live check
  can run (`scripts/pin-images.py --resolve --write`).
- Not in this decision: the factory's own collector in its compose stack (the factory already exports with the
  standard `OTEL_*` variables, O1–O3), and a per-pod token in `existing` mode (refused: the token would sit in the
  app's environment).

## Best practices
Mapped to [practices.md](../practices.md) and the [threat model](../security/threat-model.md).

| Practice | How this decision meets it |
|---|---|
| §7 Security: least privilege | Egress opens one host and port for the exporter's pods only; the collector runs non-root, read-only, no token, no host access, limits set, ingress from the product's pods only. |
| §7 Security: secrets | Tokens are references, resolved just in time into a Secret through stdin; never in values, argv, events or evidence. |
| §7 Security: fail closed | No mechanism, no API, no pinned image, an unreadable answer, a probe case without an answer: refused or failed, never assumed. |
| §3 OWASP agentic: tool misuse | Agent-written charts still can't render egress; the engine alone renders, applies and reads back. |
| §6 Enterprise governance | What the factory doesn't own is never modified; it is named for the platform operator. |
| §5 Reliability / operability | Standard OpenTelemetry semantics; bounded cardinality; a hop-by-hop test that never claims more than it proved. |
| Compliance & evidence | The live enforcement result is sealed with the change's evidence. |
