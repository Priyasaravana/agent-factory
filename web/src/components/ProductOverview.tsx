import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity, ArrowDownToLine, CheckCircle2, ChevronDown, CircleAlert, CircleDot, History, Play, Radio, RotateCcw, Rocket,
  ShieldCheck, Wrench,
} from "lucide-react";
import { useState, type ReactNode } from "react";
import { api, unwrap, type AttentionItem } from "../api/client";
import type { components } from "../api/schema";
import { useAuth, useIsAdmin } from "../auth";
import { ago } from "../lib/time";
import { cn } from "../lib/utils";
import { useAdvanced } from "../simple";
import Problems from "./Problems";
import { Button } from "./ui/button";
import { openPanel } from "./ui/panel";

export type ProductOverview = components["schemas"]["ProductOverview"];
type HealthLine = components["schemas"]["HealthLine"];

const TONE_TEXT: Record<string, string> = { ok: "text-ok", warn: "text-warn", bad: "text-bad", info: "text-info", muted: "text-muted-foreground" };
const TONE_DOT: Record<string, string> = { ok: "bg-ok", warn: "bg-warn", bad: "bg-bad", info: "bg-info", muted: "bg-muted-foreground/50" };

export function useOverview(productId: string) {
  return useQuery({
    queryKey: ["overview", productId],
    queryFn: () => unwrap(api.GET("/api/products/{product_id}/overview", { params: { path: { product_id: productId } } })),
    refetchInterval: 5_000,
  });
}

/** Who acts, as the viewer reads it. */
function useWho() {
  const auth = useAuth();
  const admin = useIsAdmin();
  const me = auth.kind === "signed-in" ? auth.me.username : null;
  return (owner: string) => {
    if (owner === "system") return { label: "the factory's operator", mine: admin };
    if (owner === "an admin") return { label: admin ? "you (admin)" : "an admin", mine: admin };
    if (auth.kind === "open" || owner === me) return { label: "you", mine: true };
    return { label: owner, mine: false };
  };
}

/**
 * "What's next": the one primary action on the product page (UI-20), chosen by the engine
 * (`ProductOverview.next`); everything else that waits is listed under it, never competing with it.
 */
export function WhatsNext({
  overview,
  selectedChange,
  onSelectChange,
}: {
  overview: ProductOverview;
  selectedChange?: string;
  onSelectChange: (changeId: string) => void;
}) {
  const qc = useQueryClient();
  const who = useWho();
  const [open, setOpen] = useState(false);
  const resume = useMutation({
    mutationFn: (changeId: string) => unwrap(api.POST("/api/changes/{change_id}/resume", { params: { path: { change_id: changeId } } })),
    onSuccess: (_d, changeId) => {
      for (const k of [["attention"], ["change", changeId], ["product", overview.product_id], ["overview", overview.product_id]])
        qc.invalidateQueries({ queryKey: k });
    },
  });
  const go = (i: AttentionItem) => {
    if (i.change_id !== selectedChange) onSelectChange(i.change_id);
    // the change panel mounts after a selection change: give it a moment before opening the panel
    window.setTimeout(() => openPanel(i.panel), i.change_id !== selectedChange ? 400 : 0);
  };
  const next = overview.next;
  const more = overview.more ?? [];
  if (!next)
    return (
      <section className="flex items-center gap-2 rounded-xl border bg-card px-4 py-3 text-sm" data-testid="whats-next" data-blocking="0">
        <CheckCircle2 className="size-4 text-ok" aria-hidden />
        <span>Nothing to do right now.</span>
      </section>
    );
  const w = who(next.owner);
  const urgent = next.blocking;
  return (
    <section
      className={cn(
        "grid gap-3 rounded-xl border p-4 shadow-sm",
        urgent ? "border-warn/60 bg-warn/5 ring-1 ring-warn/20" : "bg-card",
      )}
      aria-labelledby="whats-next-h"
      data-testid="whats-next"
      data-blocking={urgent ? "1" : "0"}
    >
      <div className="flex flex-wrap items-start gap-3">
        <span className={cn("grid size-9 shrink-0 place-items-center rounded-full", urgent ? "bg-warn/15 text-warn" : "bg-primary/10 text-primary")}>
          {next.kind === "incident" ? <CircleAlert className="size-4" /> : <CircleDot className="size-4" />}
        </span>
        <div className="grid min-w-0 flex-1 basis-56 gap-0.5">
          <h2 id="whats-next-h" className="m-0 text-sm font-medium text-muted-foreground">
            {urgent ? (w.mine ? "What's next: you" : `What's next: waiting on ${w.label}`) : "What's next (optional)"}
          </h2>
          <p className="m-0 text-base font-semibold">{next.title}</p>
          {next.detail && <p className="m-0 text-sm text-muted-foreground">{next.detail}</p>}
        </div>
        <div className="flex shrink-0 gap-2">
          {next.kind === "resume" ? (
            <Button onClick={() => resume.mutate(next.change_id)} disabled={resume.isPending} data-primary-action="resume">
              <Play /> Resume
            </Button>
          ) : (
            <Button onClick={() => go(next)} data-primary-action={next.kind}>
              {next.kind === "factory_hold" ? <Wrench /> : <ArrowDownToLine />} {w.mine || !urgent ? "Do it" : "See it"}
            </Button>
          )}
        </div>
      </div>
      {more.length > 0 && (
        <div className="grid gap-2 border-t pt-2">
          <button
            type="button"
            className="w-fit gap-1 bg-transparent px-0 py-0 text-sm font-normal text-muted-foreground shadow-none hover:text-foreground hover:brightness-100"
            aria-expanded={open}
            onClick={() => setOpen(!open)}
          >
            <ChevronDown className={cn("size-4 transition-transform", open && "rotate-180")} aria-hidden />
            {more.length} more waiting
          </button>
          {open && (
            <ol className="m-0 grid list-none gap-1.5 p-0">
              {more.map((i, n) => (
                <li key={`${i.change_id}-${i.kind}-${n}`} className="flex flex-wrap items-center gap-2 rounded-lg border bg-background/60 px-3 py-2">
                  <span className="min-w-0 flex-1 basis-48 text-sm">
                    <span className="font-medium">{i.title}</span>
                    <span className="block text-xs text-muted-foreground">
                      {who(i.owner).label} · waiting {ago(i.since).replace(" ago", "")}
                    </span>
                  </span>
                  <Button size="sm" variant="outline" onClick={() => go(i)}>
                    Open
                  </Button>
                </li>
              ))}
            </ol>
          )}
        </div>
      )}
      <Problems error={resume.error} />
    </section>
  );
}

function Line({ icon, label, line, testid }: { icon: ReactNode; label: string; line: HealthLine; testid: string }) {
  return (
    <div className="flex min-w-0 items-start gap-3" data-testid={testid} data-state={line.state}>
      <span className="mt-0.5 text-muted-foreground [&_svg]:size-4">{icon}</span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span className="text-sm text-muted-foreground">{label}</span>
          <span className={cn("inline-flex items-center gap-1.5 font-semibold", TONE_TEXT[line.tone])}>
            <span className={cn("size-2 rounded-full", TONE_DOT[line.tone])} aria-hidden />
            {line.text}
          </span>
        </div>
        <p className="m-0 text-sm text-muted-foreground">
          {line.detail}
          {line.verified_at && <> Checked {ago(line.verified_at)}.</>}
        </p>
      </div>
    </div>
  );
}

/**
 * Is it healthy? (the product health card). User impact first, the version users reach, when it was last
 * checked; the app and its telemetry on separate lines, so a collector outage never reads as an app outage.
 */
export function HealthCard({ overview, appUrl }: { overview: ProductOverview; appUrl?: string | null }) {
  const h = overview.health;
  return (
    <section className="grid gap-3 rounded-xl border bg-card p-4 shadow-sm" aria-labelledby="health-h" data-testid="health-card">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 id="health-h" className="m-0 text-base font-semibold">
          Is it healthy?
        </h2>
        {h.version != null && (
          <span className="text-sm text-muted-foreground" data-testid="live-version">
            Users reach version {h.version}
            {h.released_at ? `, live since ${ago(h.released_at).replace(" ago", "")}` : ""}
            {appUrl && (
              <>
                {" · "}
                <a href={appUrl} target="_blank" rel="noreferrer">
                  open it
                </a>
              </>
            )}
          </span>
        )}
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <Line icon={<Activity />} label="App" line={h.app} testid="health-app" />
        <Line icon={<Radio />} label="Telemetry" line={h.telemetry} testid="health-telemetry" />
      </div>
      {h.affected_version != null && (
        <p className="m-0 rounded-lg border border-bad/30 bg-bad/5 px-3 py-2 text-sm" data-testid="affected-version">
          The open incident counts against <strong>version {h.affected_version}</strong>.
        </p>
      )}
    </section>
  );
}

const KIND_ICON: Record<string, ReactNode> = {
  released: <Rocket />,
  rolled_back: <RotateCcw />,
  switched_back: <RotateCcw />,
  rollback_failed: <CircleAlert />,
  incident_opened: <CircleAlert />,
  incident_step: <Wrench />,
  restored: <ShieldCheck />,
  resolved: <CheckCircle2 />,
  recovered: <CheckCircle2 />,
};

/**
 * What changed? The release and incident timeline, newest first (the feature to demo), built by the
 * engine (`timeline.of_product`). Each version that went live links to its sealed evidence.
 */
export function Timeline({ overview, onOpenEvidence }: { overview: ProductOverview; onOpenEvidence?: (changeId: string) => void }) {
  const { advanced } = useAdvanced();
  const [all, setAll] = useState(false);
  const entries = overview.timeline ?? [];
  const shown = all ? entries : entries.slice(0, 6);
  return (
    <section className="grid gap-3 rounded-xl border bg-card p-4 shadow-sm" aria-labelledby="timeline-h" data-testid="timeline">
      <h2 id="timeline-h" className="m-0 flex items-center gap-2 text-base font-semibold">
        <History className="size-4 text-muted-foreground" aria-hidden /> What changed?
      </h2>
      {entries.length === 0 ? (
        <p className="m-0 text-sm text-muted-foreground">Nothing has gone live yet. Versions, rollbacks and incidents appear here.</p>
      ) : (
        <ol className="relative m-0 grid list-none gap-0 p-0">
          {shown.map((e, n) => (
            <li key={`${e.at}-${e.kind}-${n}`} className="relative grid grid-cols-[1.75rem_minmax(0,1fr)] gap-x-3 pb-4 last:pb-0" data-kind={e.kind}>
              {n < shown.length - 1 && <span className="absolute left-[0.85rem] top-7 bottom-0 w-px bg-border" aria-hidden />}
              <span className={cn("relative z-10 grid size-7 place-items-center rounded-full border bg-card [&_svg]:size-3.5", TONE_TEXT[e.tone])}>
                {KIND_ICON[e.kind] ?? <CircleDot />}
              </span>
              <div className="min-w-0 pt-0.5">
                <div className="flex flex-wrap items-baseline gap-x-2">
                  <span className="font-medium">{e.title}</span>
                  <time className="text-xs text-muted-foreground" dateTime={e.at} title={new Date(e.at).toLocaleString()}>
                    {ago(e.at)}
                  </time>
                  {e.by && e.by !== "factory" && <span className="text-xs text-muted-foreground">by {e.by}</span>}
                </div>
                {e.detail && <p className="m-0 text-sm text-muted-foreground">{e.detail}</p>}
                {advanced && e.technical && <p className="m-0 break-words font-mono text-xs text-muted-foreground">{e.technical}</p>}
                {e.evidence && e.change_id && onOpenEvidence && (
                  <button
                    type="button"
                    onClick={() => onOpenEvidence(e.change_id!)}
                    className="mt-0.5 h-auto bg-transparent p-0 text-xs font-normal text-primary shadow-none hover:underline hover:brightness-100"
                  >
                    See the signed record
                  </button>
                )}
              </div>
            </li>
          ))}
        </ol>
      )}
      {entries.length > 6 && (
        <button
          type="button"
          onClick={() => setAll(!all)}
          className="w-fit bg-transparent px-0 py-0 text-sm font-normal text-primary shadow-none hover:underline hover:brightness-100"
        >
          {all ? "Show fewer" : `Show all ${entries.length}`}
        </button>
      )}
    </section>
  );
}
