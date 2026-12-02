import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, Cpu, CircleDollarSign, RotateCcw, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { api, unwrap } from "../api/client";
import type { components } from "../api/schema";
import { useIsAdmin } from "../auth";
import { cn } from "../lib/utils";
import Problems from "./Problems";
import { Button } from "./ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "./ui/card";

type View = components["schemas"]["ModelRoutingView"];
type Input = components["schemas"]["ModelRoutingInput"];
type Estimate = components["schemas"]["CostEstimateView"];
type PriceRow = components["schemas"]["PriceView"];

const usd = (n: number | null | undefined) => (n == null ? "–" : `$${n < 1 ? n.toFixed(3) : n.toFixed(2)}`);
const SOURCE: Record<string, string> = { config: "your rate", gateway: "gateway", shipped: "list price" };

const TIERS = [
  { id: "judgment", label: "Judgment", hint: "intake, design, review, acceptance" },
  { id: "default", label: "Default", hint: "implementation" },
  { id: "fast", label: "Fast", hint: "mechanical helpers" },
] as const;

const list = (text: string) =>
  text
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);

function pinsText(pins: Record<string, string>): string {
  return Object.entries(pins)
    .map(([s, m]) => `${s}: ${m}`)
    .join("\n");
}

function parsePins(text: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const line of text.split("\n")) {
    const [station, model] = line.split(":").map((s) => s.trim());
    if (station && model) out[station] = model;
  }
  return out;
}

interface Draft {
  enabled: boolean;
  failover: boolean;
  chains: Record<string, string>;
  pins: string;
  so: boolean;
  soModels: string;
  soMode: "strict" | "advisory";
}

function draftOf(v: View): Draft {
  const so = v.second_opinion as { enabled?: boolean; models?: string[]; mode?: "strict" | "advisory" };
  return {
    enabled: v.enabled,
    failover: v.failover,
    chains: Object.fromEntries(TIERS.map((t) => [t.id, (v.chains[t.id] ?? []).join(", ")])),
    pins: pinsText(v.stations),
    so: !!so.enabled,
    soModels: (so.models ?? []).join(", "),
    soMode: so.mode ?? "strict",
  };
}

function Switch({
  checked,
  onChange,
  label,
  hint,
  disabled,
  testId,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: string;
  hint: string;
  disabled?: boolean;
  testId: string;
}) {
  return (
    <label className={cn("flex items-start gap-3 text-sm", disabled ? "opacity-60" : "cursor-pointer")}>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        data-testid={testId}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={cn(
          "relative mt-0.5 h-5 w-9 shrink-0 rounded-full transition-colors",
          checked ? "bg-primary" : "bg-muted-foreground/30",
        )}
      >
        <span
          className={cn(
            "absolute top-0.5 left-0.5 size-4 rounded-full bg-background shadow transition-transform",
            checked && "translate-x-4",
          )}
        />
      </button>
      <span>
        <strong className="block">{label}</strong>
        <span className="text-xs text-muted-foreground">{hint}</span>
      </span>
    </label>
  );
}

function Chain({ models }: { models: string[] }) {
  return (
    <span className="flex flex-wrap items-center gap-1">
      {models.map((m, i) => (
        <span key={m} className="flex items-center gap-1">
          {i > 0 && <ArrowRight className="size-3 text-muted-foreground" />}
          <span className={cn("pill", i === 0 ? "info" : "muted")}>{m}</span>
        </span>
      ))}
    </span>
  );
}

/** Model routing (ADR-0055): the master switch, failover chains per tier, station pins and second
 * opinions. Everyone sees what is in force; admins change it, from the next agent call. */
export function ModelRoutingCard() {
  const qc = useQueryClient();
  const admin = useIsAdmin();
  const q = useQuery({ queryKey: ["model-routing"], queryFn: () => unwrap(api.GET("/api/model-routing")) });
  const [draft, setDraft] = useState<Draft | null>(null);
  useEffect(() => {
    if (q.data) setDraft(draftOf(q.data));
  }, [q.data]);
  const save = useMutation({
    mutationFn: (body: Input) => unwrap(api.PUT("/api/model-routing", { body })),
    onSuccess: (v) => {
      qc.setQueryData(["model-routing"], v);
      qc.invalidateQueries({ queryKey: ["cost-estimate"] });
      toast.success(v.source === "config" ? "Back to the config's settings" : "Model routing saved");
    },
  });
  const v = q.data;
  const editable = admin && !!v?.editable;

  const body = (d: Draft): Input => {
    const chains: Record<string, string[]> = {};
    for (const t of TIERS) if (list(d.chains[t.id]).length) chains[t.id] = list(d.chains[t.id]);
    return {
      enabled: d.enabled,
      failover: d.failover,
      chains,
      stations: parsePins(d.pins),
      second_opinion: { enabled: d.so, models: list(d.soModels), mode: d.soMode },
      reset: false,
    };
  };
  const submit = () => draft && save.mutate(body(draft));
  // what a new product costs with the settings on screen (nothing is saved), and with those in force
  const [debounced, setDebounced] = useState<Input | null>(null);
  useEffect(() => {
    if (!draft) return;
    const t = setTimeout(() => setDebounced(body(draft)), 400);
    return () => clearTimeout(t);
  }, [draft]);
  const whatIf = useQuery({
    queryKey: ["cost-estimate", debounced],
    queryFn: () => unwrap(api.POST("/api/cost-estimate", { body: debounced as Input })),
    enabled: !!debounced,
    placeholderData: (prev) => prev,
  });
  const current = useQuery({ queryKey: ["cost-estimate"], queryFn: () => unwrap(api.GET("/api/cost-estimate")) });
  const set = (patch: Partial<Draft>) => draft && setDraft({ ...draft, ...patch });

  return (
    <Card data-testid="model-routing">
      <CardHeader>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <CardTitle className="flex items-center gap-2">
              <Cpu className="size-4 text-primary" /> Models
              {v && <span className={cn("pill", v.enabled ? "ok" : "muted")}>{v.enabled ? "multi-model on" : "off"}</span>}
            </CardTitle>
            <CardDescription>
              More than one model per tier, so one provider going down or hitting a limit doesn't stop a change, and a
              second model can check the first one's review. Off: one model per tier, as before.
            </CardDescription>
          </div>
          {v && (
            <span className="text-xs text-muted-foreground">
              {v.source === "admin" ? `changed by ${v.updated_by ?? "an admin"}` : "from the config file"}
            </span>
          )}
        </div>
      </CardHeader>
      <CardContent className="grid gap-5">
        <Problems error={q.error ?? save.error ?? null} />
        {q.isLoading && <div className="h-24 animate-pulse rounded-xl bg-muted" />}
        {v?.problems && v.problems.length > 0 && (
          <ul className="m-0 grid gap-1 rounded-lg border border-warn/40 p-3 text-sm text-warn">
            {v.problems.map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
        )}
        {v && draft && (
          <>
            <div className="grid gap-4 sm:grid-cols-3">
              <Switch
                testId="routing-enabled"
                checked={draft.enabled}
                onChange={(enabled) => set({ enabled })}
                disabled={!editable}
                label="Multi-model routing"
                hint="The master switch for everything below"
              />
              <Switch
                testId="routing-failover"
                checked={draft.failover}
                onChange={(failover) => set({ failover })}
                disabled={!editable || !draft.enabled}
                label="Fail over"
                hint="A model that is down, overloaded or out of quota hands the call to the next"
              />
              <Switch
                testId="routing-second-opinion"
                checked={draft.so}
                onChange={(so) => set({ so })}
                disabled={!editable || !draft.enabled}
                label="Second opinion"
                hint="Other models review each change too; the engine merges and judges"
              />
            </div>

            <div className="grid gap-2">
              <h3 className="m-0 text-sm font-semibold">Chains, in order of preference</h3>
              <ul className="m-0 grid list-none divide-y p-0">
                {TIERS.map((t) => (
                  <li key={t.id} className="grid gap-2 py-2 text-sm md:grid-cols-[10rem_minmax(0,1fr)_minmax(0,1fr)] md:items-center">
                    <div>
                      <strong>{t.label}</strong>
                      <div className="text-xs text-muted-foreground">{t.hint}</div>
                    </div>
                    <input
                      aria-label={`${t.label} chain`}
                      placeholder={`${v.tiers[t.id]} (alone)`}
                      value={draft.chains[t.id]}
                      disabled={!editable}
                      onChange={(e) => set({ chains: { ...draft.chains, [t.id]: e.target.value } })}
                    />
                    <div className="flex items-center gap-2">
                      <span className="text-xs text-muted-foreground">now</span>
                      <Chain models={v.effective[t.id] ?? []} />
                    </div>
                  </li>
                ))}
              </ul>
              <p className="m-0 text-xs text-muted-foreground">
                Comma-separated. Claude models (opus, sonnet, haiku) work directly; other models (gpt-5, gemini-2.5-pro, a
                local model) are reached through the model gateway ({v.gateway === "litellm" ? "on" : "off: set model_gateway.provider: litellm"}).
              </p>
            </div>

            <div className="grid gap-4 md:grid-cols-2">
              <label className="grid gap-1 text-sm">
                <strong>Station pins</strong>
                <span className="text-xs text-muted-foreground">
                  One per line, <code>station: tier or model</code>, e.g. <code>implement: judgment</code>
                </span>
                <textarea
                  rows={3}
                  value={draft.pins}
                  disabled={!editable}
                  onChange={(e) => set({ pins: e.target.value })}
                  className="font-mono text-xs"
                />
              </label>
              <div className="grid content-start gap-2 text-sm">
                <label className="grid gap-1">
                  <strong>Second-opinion models</strong>
                  <input
                    aria-label="Second-opinion models"
                    placeholder="e.g. sonnet, gpt-5"
                    value={draft.soModels}
                    disabled={!editable || !draft.so}
                    onChange={(e) => set({ soModels: e.target.value })}
                  />
                </label>
                <label className="flex items-center gap-2">
                  <span className="text-xs text-muted-foreground">Their blockers</span>
                  <select
                    aria-label="Second-opinion mode"
                    value={draft.soMode}
                    disabled={!editable || !draft.so}
                    onChange={(e) => set({ soMode: e.target.value as Draft["soMode"] })}
                  >
                    <option value="strict">block, like the primary's (strict)</option>
                    <option value="advisory">are recorded as minor (advisory)</option>
                  </select>
                </label>
              </div>
            </div>

            <Costs estimate={whatIf.data} current={current.data} />

            {editable && (
              <div className="flex flex-wrap justify-end gap-2">
                {v.source === "admin" && (
                  <Button variant="ghost" onClick={() => save.mutate({ reset: true })} disabled={save.isPending}>
                    <RotateCcw /> Back to the config
                  </Button>
                )}
                <Button onClick={submit} disabled={save.isPending}>
                  <Save /> {save.isPending ? "Saving…" : "Save"}
                </Button>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}

/** Cost by model and vendor (ADR-0056): each model's price and where it comes from, and what a new
 * product costs with the settings on screen, beside the settings in force. */
function Costs({ estimate, current }: { estimate?: Estimate; current?: Estimate }) {
  if (!estimate) return null;
  const unpriced = estimate.unpriced ?? [];
  const prices = estimate.prices ?? [];
  const changed = current?.usd != null && estimate.usd != null && Math.abs(current.usd - estimate.usd) > 0.005;
  return (
    <div className="grid gap-3" data-testid="model-costs">
      <h3 className="m-0 flex items-center gap-2 text-sm font-semibold">
        <CircleDollarSign className="size-4 text-primary" /> Cost
      </h3>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 rounded-lg bg-muted/50 p-3 text-sm">
        {estimate.usd != null ? (
          <>
            <span className="text-2xl font-semibold tracking-tight" data-testid="cost-per-product">
              {usd(estimate.usd)}
            </span>
            <span className="text-muted-foreground">per new product with these models</span>
            {changed && (
              <span className={cn("pill", estimate.usd! < current!.usd! ? "ok" : "warn")}>
                {estimate.usd! < current!.usd! ? "cheaper" : "dearer"} than now ({usd(current!.usd)})
              </span>
            )}
          </>
        ) : (
          <span className="text-muted-foreground">{estimate.text}</span>
        )}
      </div>
      {estimate.usd != null && <p className="m-0 text-xs text-muted-foreground">{estimate.text}</p>}
      {unpriced.length > 0 && (
        <p className="m-0 text-xs text-warn">
          No price for {unpriced.join(", ")}: add it under <code>model_prices</code> in the config, or serve it
          through the gateway, which knows most vendors' prices.
        </p>
      )}
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-xs uppercase tracking-wide text-muted-foreground">
              <th className="py-1 pr-3 font-medium">model</th>
              <th className="py-1 pr-3 font-medium">vendor</th>
              <th className="py-1 pr-3 text-right font-medium">input</th>
              <th className="py-1 pr-3 text-right font-medium">output</th>
              <th className="py-1 pr-3 text-right font-medium">cache read</th>
              <th className="py-1 font-medium">price from</th>
            </tr>
          </thead>
          <tbody className="divide-y">
            {prices.map((p: PriceRow) => (
              <tr key={p.model}>
                <td className="py-1.5 pr-3 font-mono text-xs">{p.model}</td>
                <td className="py-1.5 pr-3">{p.vendor || "–"}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{usd(p.input)}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{usd(p.output)}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{usd(p.cache_read ?? p.input)}</td>
                <td className="py-1.5">
                  {p.priced ? (
                    <span className="text-xs text-muted-foreground">
                      {SOURCE[p.source] ?? p.source}
                      {p.as_of ? `, ${p.as_of}` : ""}
                    </span>
                  ) : (
                    <span className="pill warn">no price</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <p className="m-0 mt-1 text-xs text-muted-foreground">US dollars per million tokens.</p>
      </div>
    </div>
  );
}
