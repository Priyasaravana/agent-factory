import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, CircleAlert, CircleDashed, Radio, Send } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { api, unwrap } from "../api/client";
import type { components } from "../api/schema";
import { ago } from "../lib/time";
import { cn } from "../lib/utils";
import Problems from "./Problems";
import { Button } from "./ui/button";
import { Panel } from "./ui/panel";

type Settings = components["schemas"]["TelemetryInput"];
type Mode = Settings["mode"];
type Mechanism = NonNullable<NonNullable<Settings["egress"]>["enforcement"]>;

const MODES: { id: Mode; title: string; what: string }[] = [
  { id: "off", title: "Off", what: "Nothing leaves the app's space. Logs stay where the cluster keeps them." },
  {
    id: "existing",
    title: "Your collector",
    what: "Your organisation already collects telemetry. The app sends straight to it; the factory deploys nothing extra.",
  },
  {
    id: "bundled",
    title: "A collector for this app",
    what: "The factory runs a small collector beside the app. With no backend address, nothing leaves (good for trying it).",
  },
];

const MECH_TEXT: Record<string, string> = {
  "fqdn-cilium": "Cilium: only the backend's host name",
  "fqdn-gke": "GKE: only the backend's host name",
  "fqdn-openshift": "OpenShift egress firewall",
  "fqdn-calico": "Calico DNS policy",
  "fqdn-antrea": "Antrea host name policy",
  "mesh-istio": "Istio: registered hosts only",
  "egress-proxy": "Through your egress proxy",
  cidr: "Only the backend's address ranges",
  external: "A firewall outside the cluster",
  unenforced: "Not enforced (any host on the port)",
};

const STAGE: Record<string, { text: string; tone: "ok" | "warn" | "bad" | "muted" }> = {
  verified_at_destination: { text: "Verified at destination", tone: "ok" },
  collector_accepted: { text: "Collector accepted, not seen at the destination", tone: "warn" },
  not_verifiable: { text: "Collector accepted; the destination can't be checked from here", tone: "muted" },
  refused: { text: "Not delivered", tone: "bad" },
  not_set_up: { text: "Not set up", tone: "muted" },
};

const NO_EGRESS = { acknowledge_unenforced: false, firewall: "", cidrs: [], proxy_cidrs: [] };
const blank: Settings = {
  mode: "off",
  protocol: "http/protobuf",
  metrics_delivery: "push",
  credentials_header: "Authorization",
  egress: NO_EGRESS,
  collector_labels: {},
};

/**
 * Telemetry setup (plans/telemetry-standards.md O6): choose where the app's logs, metrics and traces go, how
 * their egress is enforced, and test the connection hop by hop without leaving the product page. The last test
 * and the last real data are shown apart; test records never count as real data.
 */
export default function TelemetrySetup({ productId, canChange }: { productId: string; canChange: boolean }) {
  const qc = useQueryClient();
  const path = { params: { path: { product_id: productId } } };
  const view = useQuery({
    queryKey: ["telemetry", productId],
    queryFn: () => unwrap(api.GET("/api/products/{product_id}/telemetry", path)),
  });
  const [draft, setDraft] = useState<Settings>(blank);
  const [editing, setEditing] = useState(false);
  useEffect(() => {
    if (view.data && !editing) {
      const s = view.data.settings;
      setDraft({
        mode: s.mode,
        endpoint: s.endpoint,
        protocol: s.protocol,
        collector_namespace: s.collector_namespace,
        collector_labels: s.collector_labels ?? {},
        metrics_delivery: s.metrics_delivery,
        egress: { ...NO_EGRESS, ...s.egress },
        credentials_ref: s.credentials_ref,
        credentials_header: s.credentials_header,
        backend: s.backend,
        read_endpoint: s.read_endpoint,
        read_credentials_ref: s.read_credentials_ref,
      });
    }
  }, [view.data, editing]);
  const save = useMutation({
    mutationFn: (body: Settings) => unwrap(api.PUT("/api/products/{product_id}/telemetry", { ...path, body })),
    onSuccess: (v) => {
      qc.setQueryData(["telemetry", productId], v);
      setEditing(false);
      toast.success("Saved. It takes effect at the next deploy, which proves the egress live.");
    },
  });
  const test = useMutation({
    mutationFn: () => unwrap(api.POST("/api/products/{product_id}/telemetry/test", path)),
    onSuccess: (v) => qc.setQueryData(["telemetry", productId], v),
  });
  const v = view.data;
  if (!v) return null;
  const set = (patch: Partial<Settings>) => {
    setEditing(true);
    setDraft((d) => ({ ...d, ...patch }));
  };
  const setEgress = (patch: Partial<NonNullable<Settings["egress"]>>) =>
    set({ egress: { ...NO_EGRESS, ...draft.egress, ...patch } });
  const last = v.last_test;
  const stage = last ? STAGE[last.stage] : null;
  const inCluster = draft.mode === "existing" && !!draft.collector_namespace;
  const needsMechanism = draft.mode !== "off" && !(draft.mode === "bundled" && !draft.endpoint) && !inCluster;
  const mech = draft.egress?.enforcement ?? null;

  return (
    <Panel
      id="telemetry"
      icon={<Radio className="text-primary" />}
      title="Telemetry"
      summary={
        <>
          <span className="line-clamp-1">{v.status}</span>
          {v.enforced === "preview" && <span className="pill warn">enforcement in preview</span>}
          {v.enforced === "unenforced" && <span className="pill bad">egress not enforced</span>}
        </>
      }
    >
      <div className="grid gap-4 text-sm" data-testid="telemetry-setup">
        <fieldset className="grid gap-2" disabled={!canChange}>
          <legend className="mb-1 font-medium">Where should the app's logs, metrics and traces go?</legend>
          <div className="grid gap-2 sm:grid-cols-3">
            {MODES.map((m) => (
              <label
                key={m.id}
                className={cn(
                  "grid cursor-pointer gap-1 rounded-lg border p-3",
                  draft.mode === m.id ? "border-primary ring-1 ring-primary/30" : "hover:bg-muted/40",
                )}
              >
                <span className="flex items-center gap-2 font-medium">
                  <input type="radio" name="telemetry-mode" checked={draft.mode === m.id} onChange={() => set({ mode: m.id })} />
                  {m.title}
                </span>
                <span className="text-muted-foreground">{m.what}</span>
              </label>
            ))}
          </div>
        </fieldset>

        {draft.mode !== "off" && (
          <fieldset className="grid gap-3" disabled={!canChange}>
            <label className="grid gap-1">
              <span className="font-medium">
                {draft.mode === "existing" ? "Your collector's OTLP address" : "Backend OTLP address (optional)"}
              </span>
              <span className="text-xs text-muted-foreground">
                https:// outside the cluster; an address inside it may be http://. Never put a token in the address.
              </span>
              <input
                value={draft.endpoint ?? ""}
                placeholder={draft.mode === "existing" ? "http://otel-gateway.observability.svc.cluster.local:4318" : "https://otlp-gateway-prod-eu-west-2.grafana.net/otlp"}
                onChange={(e) => set({ endpoint: e.target.value.trim() || null })}
              />
            </label>
            {draft.mode === "existing" && (
              <div className="grid gap-2 sm:grid-cols-2">
                <label className="grid gap-1">
                  <span className="font-medium">Is it in this cluster? Its namespace</span>
                  <input
                    value={draft.collector_namespace ?? ""}
                    placeholder="observability (leave empty if outside)"
                    onChange={(e) => set({ collector_namespace: e.target.value.trim() || null })}
                  />
                </label>
                {inCluster && (
                  <label className="grid gap-1">
                    <span className="font-medium">Its pod labels</span>
                    <input
                      value={Object.entries(draft.collector_labels ?? {}).map(([k, x]) => `${k}=${x}`).join(",")}
                      placeholder="app.kubernetes.io/name=otel-gateway"
                      onChange={(e) =>
                        set({
                          collector_labels: Object.fromEntries(
                            e.target.value
                              .split(",")
                              .map((p) => p.split("=").map((x) => x.trim()))
                              .filter((p) => p.length === 2 && p[0] && p[1]),
                          ),
                        })
                      }
                    />
                  </label>
                )}
                <label className="grid gap-1">
                  <span className="font-medium">Metrics</span>
                  <select
                    value={draft.metrics_delivery ?? "push"}
                    onChange={(e) => set({ metrics_delivery: e.target.value as Settings["metrics_delivery"] })}
                  >
                    <option value="push">The app pushes them to your collector</option>
                    <option value="org-scrape">Your collector scrapes the app</option>
                  </select>
                </label>
              </div>
            )}
            {draft.mode === "bundled" && draft.endpoint && (
              <label className="grid gap-1">
                <span className="font-medium">Backend token (a reference, never the value)</span>
                <input
                  value={draft.credentials_ref ?? ""}
                  placeholder="env://GRAFANA_OTLP_TOKEN"
                  onChange={(e) => set({ credentials_ref: e.target.value.trim() || null })}
                />
              </label>
            )}
            {needsMechanism && (
              <div className="grid gap-2">
                <span className="font-medium">How is the app kept to that address only?</span>
                <select
                  value={mech ?? ""}
                  aria-label="Egress enforcement"
                  onChange={(e) => setEgress({ enforcement: (e.target.value || null) as Mechanism | null })}
                >
                  <option value="">Choose…</option>
                  {v.mechanisms.map((m) => (
                    <option key={m} value={m}>
                      {MECH_TEXT[m] ?? m}
                    </option>
                  ))}
                </select>
                {(mech === "cidr" || mech === "external") && (
                  <input
                    placeholder="Address ranges, comma separated (203.0.113.0/24)"
                    value={(draft.egress?.cidrs ?? []).join(",")}
                    onChange={(e) => setEgress({ cidrs: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) })}
                  />
                )}
                {mech === "external" && (
                  <input
                    placeholder="Which firewall enforces it (e.g. AWS Network Firewall fw-telemetry)"
                    value={draft.egress?.firewall ?? ""}
                    onChange={(e) => setEgress({ firewall: e.target.value })}
                  />
                )}
                {mech === "egress-proxy" && (
                  <div className="grid gap-2 sm:grid-cols-2">
                    <input
                      placeholder="http://proxy.corp.internal:3128"
                      value={draft.egress?.proxy ?? ""}
                      onChange={(e) => setEgress({ proxy: e.target.value.trim() || null })}
                    />
                    <input
                      placeholder="Where the proxy is (10.20.0.0/24)"
                      value={(draft.egress?.proxy_cidrs ?? []).join(",")}
                      onChange={(e) =>
                        setEgress({ proxy_cidrs: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) })
                      }
                    />
                  </div>
                )}
                {mech === "unenforced" && (
                  <label className="flex items-center gap-2 text-warn">
                    <input
                      type="checkbox"
                      checked={!!draft.egress?.acknowledge_unenforced}
                      onChange={(e) => setEgress({ acknowledge_unenforced: e.target.checked })}
                    />
                    I understand the app could reach any host on this port. This blocks production readiness.
                  </label>
                )}
              </div>
            )}
            {(draft.endpoint || draft.mode === "existing") && (
              <details className="rounded-lg border p-3">
                <summary className="cursor-pointer font-medium">Check delivery at the destination (optional)</summary>
                <div className="mt-2 grid gap-2 sm:grid-cols-3">
                  <select
                    aria-label="Backend"
                    value={draft.backend ?? ""}
                    onChange={(e) => set({ backend: e.target.value || null })}
                  >
                    <option value="">No check</option>
                    {v.backends.map((b) => (
                      <option key={b} value={b}>
                        {b}
                      </option>
                    ))}
                  </select>
                  <input
                    placeholder="https://logs-prod-012.grafana.net"
                    value={draft.read_endpoint ?? ""}
                    onChange={(e) => set({ read_endpoint: e.target.value.trim() || null })}
                  />
                  <input
                    placeholder="env://GRAFANA_READ_TOKEN"
                    value={draft.read_credentials_ref ?? ""}
                    onChange={(e) => set({ read_credentials_ref: e.target.value.trim() || null })}
                  />
                </div>
                <p className="m-0 mt-2 text-xs text-muted-foreground">
                  The read token must see only this factory's data (a tenant-scoped token, or a backend used by this
                  factory alone); otherwise the factory never reads back.
                </p>
              </details>
            )}
          </fieldset>
        )}

        {canChange && (
          <div className="flex flex-wrap gap-2">
            <Button disabled={!editing || save.isPending} onClick={() => save.mutate(draft)}>
              Save
            </Button>
            {editing && (
              <Button variant="outline" onClick={() => setEditing(false)}>
                Cancel
              </Button>
            )}
            <Button
              variant="outline"
              disabled={editing || v.settings.mode === "off" || test.isPending}
              onClick={() => test.mutate()}
              data-testid="telemetry-test"
            >
              <Send /> {test.isPending ? "Testing…" : "Test connection"}
            </Button>
          </div>
        )}
        <Problems error={save.error ?? test.error} />

        <div className="grid gap-1 rounded-lg border p-3" aria-live="polite">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-medium">Last test:</span>
            {last && stage ? (
              <>
                <span className={cn("pill", stage.tone)}>{stage.text}</span>
                <span className="text-muted-foreground">{ago(last.at)}</span>
              </>
            ) : (
              <span className="text-muted-foreground">never</span>
            )}
          </div>
          {last && (
            <ol className="m-0 grid list-none gap-1 p-0">
              {(last.hops ?? []).map((h) => (
                <li key={h.hop} className="flex items-start gap-2">
                  {h.ok ? (
                    <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-ok" aria-label="passed" />
                  ) : h.hop === "backend" || h.hop === "egress" ? (
                    <CircleDashed className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-label="not proved" />
                  ) : (
                    <CircleAlert className="mt-0.5 size-4 shrink-0 text-bad" aria-label="failed" />
                  )}
                  <span>
                    <span className="font-medium capitalize">{h.hop}</span>: {h.text}
                  </span>
                </li>
              ))}
            </ol>
          )}
          <div>
            <span className="font-medium">Real data last seen:</span>{" "}
            <span className="text-muted-foreground">
              {v.last_real_data_at ? ago(v.last_real_data_at) : "not seen yet (test records never count)"}
            </span>
          </div>
        </div>
      </div>
    </Panel>
  );
}
