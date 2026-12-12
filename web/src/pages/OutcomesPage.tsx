import { useQuery } from "@tanstack/react-query";
import { Clock, HelpCircle, UserRound } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api, unwrap } from "../api/client";
import type { components } from "../api/schema";
import Problems from "../components/Problems";
import PillarBars from "../components/QualityPillars";
import StatusPill from "../components/StatusPill";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "../components/ui/card";
import { Tip } from "../components/ui/tooltip";
import { ago } from "../lib/time";
import { cn } from "../lib/utils";
import { Advanced, useAdvanced } from "../simple";

type Outcomes = components["schemas"]["OutcomesView"];
type Week = components["schemas"]["WeekPoint"];

const WINDOWS = [7, 30, 90] as const;

/** 45s, 12m, 3h 20m, 2d 4h */
export function duration(s: number | null | undefined): string {
  if (s == null) return "—";
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86_400) {
    const h = Math.floor(s / 3600);
    const m = Math.round((s % 3600) / 60);
    return m ? `${h}h ${m}m` : `${h}h`;
  }
  const d = Math.floor(s / 86_400);
  const h = Math.round((s % 86_400) / 3600);
  return h ? `${d}d ${h}h` : `${d}d`;
}
const pct = (r: number | null | undefined) =>
  r == null ? "—" : `${Math.round(r * 100)}%`;
const usd = (v: number | null | undefined) =>
  v == null ? "—" : `$${v.toFixed(2)}`;

export default function OutcomesPage() {
  const [days, setDays] = useState<number>(30);
  const q = useQuery({
    queryKey: ["outcomes", days],
    queryFn: () =>
      unwrap(api.GET("/api/outcomes", { params: { query: { days } } })),
    refetchInterval: 30_000,
  });
  const o = q.data;

  return (
    <div className="grid min-w-0 grid-cols-[minmax(0,1fr)] gap-6">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="m-0 text-2xl font-semibold tracking-tight">
            Insights
          </h1>
          <p className="mt-1 text-sm text-muted-foreground" data-testid="period">
            {o
              ? `Last ${o.window_days} days · updated ${ago(o.generated_at)}`
              : "How fast, how reliably and at what cost the factory delivers."}
          </p>
        </div>
        <div
          className="flex gap-1 rounded-lg border bg-card p-0.5"
          role="tablist"
          aria-label="Time window"
        >
          {WINDOWS.map((d) => (
            <button
              key={d}
              role="tab"
              aria-selected={days === d}
              className={cn("tab", days === d && "active")}
              onClick={() => setDays(d)}
            >
              {d} days
            </button>
          ))}
        </div>
      </div>
      <Problems error={q.error ?? null} />
      {q.isLoading && (
        <div className="h-40 animate-pulse rounded-xl bg-muted" />
      )}
      {o && (
        <>
          <Headline o={o} />
          <Waiting o={o} />
          <Advanced>
            <Kpis o={o} />
            <TimeSplit o={o} />
            <Weekly weeks={o.weekly ?? []} />
            <Quality o={o} />
            <Effort o={o} />
            <ByWorkflow o={o} />
            <Retired o={o} />
          </Advanced>
          <SimpleMore />
        </>
      )}
    </div>
  );
}

// --------------------------------------------------------------- headline --
/** UI-30: three numbers against the baselines this install recorded (vision G0); lower is better for all three. */
function Headline({ o }: { o: Outcomes }) {
  const b = o.baselines;
  const versus = (now: number | null | undefined, base: number | null | undefined, fmt: (x: number) => string) => {
    if (now == null) return { text: "not enough deliveries yet", tone: "muted" as const };
    if (base == null) return { text: "no baseline recorded yet", tone: "muted" as const };
    if (base === 0 && now === 0) return { text: `same as the baseline (${fmt(base)})`, tone: "ok" as const };
    const better = now <= base;
    const change = base ? Math.round((Math.abs(now - base) / base) * 100) : 100;
    return {
      text: `${better ? "better" : "worse"} than the baseline (${fmt(base)})${change ? `, ${change}%` : ""}`,
      tone: better ? ("ok" as const) : ("warn" as const),
    };
  };
  const rows = [
    {
      label: "Time to deliver a change",
      value: duration(o.lead_time.median_s),
      cmp: versus(o.lead_time.median_s, b?.lead_time_p50_s, (x) => duration(x)),
      help: "The middle value (median) from asking for a change to having it delivered, waiting on people included.",
    },
    {
      label: "Changes that failed or needed rescue",
      value: pct(o.change_failure_rate),
      cmp: versus(o.change_failure_rate, b?.change_failure_rate, (x) => pct(x)),
      help: "Of the changes that finished, the share that failed or needed a person to rescue them.",
    },
    {
      label: "Cost per delivered change",
      value: usd(o.cost_per_delivery_usd),
      cmp: versus(o.cost_per_delivery_usd, b?.cost_per_delivery_usd, (x) => usd(x)),
      help: "All model spend in the period, failed changes included, divided by the changes delivered.",
    },
  ];
  return (
    <section className="grid gap-3 sm:grid-cols-3" aria-label="Headline numbers" data-testid="headline">
      {rows.map((r) => (
        <div key={r.label} className="grid gap-1 rounded-xl border bg-card p-4">
          <div className="flex items-center gap-1 text-sm text-muted-foreground">
            {r.label}
            <Tip label={<span className="block max-w-72">{r.help}</span>} side="top">
              <button className="help" aria-label={`How "${r.label}" is measured`}>
                <HelpCircle className="size-3.5" />
              </button>
            </Tip>
          </div>
          <div className="text-3xl font-semibold tabular-nums tracking-tight">{r.value}</div>
          <div className={cn("text-xs", r.cmp.tone === "ok" ? "text-ok" : r.cmp.tone === "warn" ? "text-warn" : "text-muted-foreground")}>
            {r.cmp.text}
          </div>
        </div>
      ))}
      {b?.taken_at && (
        <p className="m-0 text-xs text-muted-foreground sm:col-span-3">
          Baseline recorded {ago(b.taken_at)} from {b.changes} finished changes.
        </p>
      )}
    </section>
  );
}

/** In Simple, one line says where the rest is (it is never hidden silently). */
function SimpleMore() {
  const { advanced } = useAdvanced();
  if (advanced) return null;
  return (
    <p className="m-0 text-sm text-muted-foreground">
      More detail (deliveries per week, autonomy, quality, where the time goes) appears with &ldquo;Show engineering
      details&rdquo; in your menu.
    </p>
  );
}

// ------------------------------------------------------------------- KPIs --
function Kpis({ o }: { o: Outcomes }) {
  const lead = o.lead_time;
  return (
    <section
      className="grid grid-cols-[repeat(auto-fit,minmax(10.5rem,1fr))] gap-3"
      aria-label="Key outcomes"
      data-testid="kpis"
    >
      <Stat
        label="Deliveries"
        value={String(o.deliveries)}
        sub={`${o.deliveries_per_week} per week`}
        help="Iterations that reached “delivered” (running, verified by hidden scenarios, feedback gate open) in this window."
      />
      <Stat
        label="Lead time"
        value={duration(lead.median_s)}
        sub={
          lead.n
            ? `median · p90 ${duration(lead.p90_s)} · ${lead.n} deliveries`
            : "no deliveries yet"
        }
        help="From the moment an iteration was requested (new product or feedback) until it was delivered, including any time spent waiting on people."
      />
      <Stat
        label="Change failure rate"
        value={pct(o.change_failure_rate)}
        sub={
          o.finished
            ? `${o.failed_or_rescued} of ${o.finished} failed or needed rescue${o.recovery_time?.n ? ` · recovery ${duration(o.recovery_time.median_s)}` : ""}`
            : "nothing finished yet"
        }
        help="Of the iterations that finished (delivered or failed; cancelled ones excluded), the share that failed or was held and needed a person to rescue it. Recovery: median time from first held to delivered."
      />
      <Stat
        label="Autonomy"
        value={pct(o.autonomy_ratio)}
        sub={
          o.deliveries
            ? `${o.unplanned_touches_per_delivery} unplanned touches per delivery`
            : "no deliveries yet"
        }
        help="Share of deliveries that needed no unplanned human help: no blocking questions, no rescue from held, no resume after a restart. Spec reviews and feedback are planned touches and do not count against autonomy."
      />
      <Stat
        label="Cost per delivered change"
        value={usd(o.cost_per_delivery_usd)}
        sub={
          o.gateway_cost_per_delivery_usd != null
            ? `${usd(o.cost_total_usd)} spent in total · gateway meter ${usd(o.gateway_cost_per_delivery_usd)}`
            : `${usd(o.cost_total_usd)} spent in total`
        }
        help="All model spend of iterations started in this window (failed ones included) divided by deliveries, on the factory's meter (priced by model and vendor). With a model gateway, its own meter for the same calls is shown beside it: the two should agree."
      />
      <Stat
        label="Fix loops per delivery"
        value={o.fix_loops_per_delivery == null ? "—" : String(o.fix_loops_per_delivery)}
        sub="times a change went back to be fixed"
        help="How many times, on average, a delivered change looped back from a failed check to the developer before it passed."
      />
      <Stat
        label="Live apps at Level 3"
        value={o.products ? `${o.products_level3}/${o.products}` : "—"}
        sub={
          o.requirements_total
            ? `${o.requirements_verified_live}/${o.requirements_total} requirements verified live`
            : "no traced requirements yet"
        }
        help="Apps (not archived) whose latest delivery scored agent-readiness Level 3, and how many of their requirements were verified on the running app by hidden scenarios that all passed."
      />
    </section>
  );
}

function Stat({
  label,
  value,
  sub,
  help,
}: {
  label: string;
  value: string;
  sub: string;
  help: string;
}) {
  return (
    <div className="grid gap-1 rounded-xl border bg-card p-4">
      <div className="flex items-center gap-1 text-xs text-muted-foreground">
        {label}
        <Tip label={<span className="block max-w-72">{help}</span>} side="top">
          <button className="help" aria-label={`How ${label} is measured`}>
            <HelpCircle className="size-3.5" />
          </button>
        </Tip>
      </div>
      <div className="text-2xl font-semibold tabular-nums tracking-tight">
        {value}
      </div>
      <div className="text-xs text-muted-foreground">{sub}</div>
    </div>
  );
}

// ---------------------------------------------------------- waiting board --
function Waiting({ o }: { o: Outcomes }) {
  const items = o.waiting ?? [];
  const people = items.filter((w) => w.owner !== "system");
  return (
    <Card data-testid="waiting">
      <CardHeader>
        <div>
          <CardTitle>Waiting on a person now</CardTitle>
          <CardDescription>
            Changes that cannot continue until someone acts, longest wait first.
            The factory never waits silently.
          </CardDescription>
        </div>
        <span className={cn("pill", people.length ? "warn" : "ok")}>
          {people.length ? `${people.length} waiting` : "nobody"}
        </span>
      </CardHeader>
      <CardContent>
        {items.length === 0 ? (
          <p className="m-0 text-sm text-muted-foreground">
            Nobody is blocking the factory right now.
          </p>
        ) : (
          <table className="wide">
            <thead>
              <tr>
                <td>product</td>
                <td>status</td>
                <td>what to do</td>
                <td>who</td>
                <td>waiting</td>
              </tr>
            </thead>
            <tbody>
              {items.map((w) => (
                <tr key={w.change_id}>
                  <td>
                    <Link to={`/products/${w.product_id}`}>{w.product_title}</Link>
                    <span className="ml-1 text-xs text-muted-foreground">
                      iteration {w.iteration}
                    </span>
                  </td>
                  <td>
                    <StatusPill status={w.status} />
                  </td>
                  <td className="text-sm">{w.action}</td>
                  <td className="text-sm">
                    <span className="inline-flex items-center gap-1">
                      <UserRound className="size-3.5 text-muted-foreground" />
                      {w.owner}
                    </span>
                  </td>
                  <td className="text-sm tabular-nums">
                    <span className="inline-flex items-center gap-1">
                      <Clock className="size-3.5 text-muted-foreground" />
                      {duration(w.waiting_s)}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </CardContent>
    </Card>
  );
}

// ------------------------------------------------------- where time goes --
const BUCKETS = [
  {
    key: "agents_s",
    label: "Agents working",
    color: "var(--series-1)",
    help: "queued or running",
  },
  {
    key: "person_s",
    label: "Waiting on a person",
    color: "var(--series-2)",
    help: "questions, held, spec review, interrupted",
  },
  {
    key: "system_s",
    label: "Waiting on the system",
    color: "var(--series-3)",
    help: "paused for the model usage window",
  },
  {
    key: "suspended_s",
    label: "Host asleep",
    // neutral, not a category colour: nobody was working or waiting
    color: "var(--muted-foreground)",
    help: "the computer slept or Docker was paused: nothing ran",
  },
] as const;

function TimeSplit({ o }: { o: Outcomes }) {
  const s = o.time_split;
  const total = BUCKETS.reduce((n, b) => n + (s[b.key] ?? 0), 0);
  return (
    <Card data-testid="time-split">
      <CardHeader>
        <div>
          <CardTitle>Where the time goes</CardTitle>
          <CardDescription>
            Change time in this window by who the change was waiting on. Based on{" "}
            {o.changes_with_timeline} of {o.changes_in_window} changes
            {o.changes_with_timeline < o.changes_in_window
              ? " (older changes have no timeline)"
              : ""}
            .
          </CardDescription>
        </div>
      </CardHeader>
      <CardContent className="grid gap-3">
        {total === 0 ? (
          <p className="m-0 text-sm text-muted-foreground">
            No change time recorded in this window yet.
          </p>
        ) : (
          <>
            <div
              className="flex h-4 w-full gap-0.5"
              role="img"
              aria-label="Change time split"
            >
              {BUCKETS.filter((b) => (s[b.key] ?? 0) > 0).map((b) => (
                <Tip
                  key={b.key}
                  side="top"
                  label={`${b.label}: ${duration(s[b.key] ?? 0)} (${Math.round((100 * (s[b.key] ?? 0)) / total)}%)`}
                >
                  <div
                    className="h-full rounded-[4px] first:rounded-l-[4px] last:rounded-r-[4px]"
                    style={{
                      width: `${(100 * (s[b.key] ?? 0)) / total}%`,
                      minWidth: 4,
                      background: b.color,
                    }}
                  />
                </Tip>
              ))}
            </div>
            <ul className="m-0 grid list-none gap-1 p-0 text-sm sm:grid-cols-2 lg:grid-cols-4">
              {BUCKETS.map((b) => (
                <li key={b.key} className="flex items-baseline gap-2">
                  <span
                    className="inline-block size-2.5 shrink-0 translate-y-[1px] rounded-sm"
                    style={{ background: b.color }}
                  />
                  <span>
                    <span className="font-medium">{b.label}</span>{" "}
                    <span className="tabular-nums">
                      {duration(s[b.key] ?? 0)} ·{" "}
                      {Math.round((100 * (s[b.key] ?? 0)) / total)}%
                    </span>
                    <span className="block text-xs text-muted-foreground">
                      {b.help}
                    </span>
                  </span>
                </li>
              ))}
            </ul>
            <p className="m-0 text-xs text-muted-foreground">
              Human touches in this window: {o.touches.answered_questions}{" "}
              answered questions, {o.touches.rescued} rescues,{" "}
              {o.touches.restarts} restarts (unplanned) ·{" "}
              {o.touches.spec_reviews} spec reviews, {o.touches.risk_approvals ?? 0} change-risk decisions (planned).
            </p>
          </>
        )}
      </CardContent>
    </Card>
  );
}

// ----------------------------------------------------------------- weekly --
/** The element's rendered width, so SVG text and marks stay at their real pixel size. */
function useWidth<T extends HTMLElement>(
  fallback: number,
): [React.RefObject<T | null>, number] {
  const ref = useRef<T>(null);
  const [w, setW] = useState(fallback);
  useEffect(() => {
    if (!ref.current) return;
    const ro = new ResizeObserver(([e]) =>
      setW(Math.max(240, Math.round(e.contentRect.width))),
    );
    ro.observe(ref.current);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

function Weekly({ weeks }: { weeks: Week[] }) {
  const max = Math.max(1, ...weeks.map((w) => w.deliveries));
  const [box, W] = useWidth<HTMLDivElement>(640);
  const H = 160;
  const pad = { l: 28, r: 8, t: 8, b: 22 };
  const slot = (W - pad.l - pad.r) / Math.max(1, weeks.length);
  const bw = Math.min(28, slot * 0.5);
  const y = (v: number) => pad.t + (H - pad.t - pad.b) * (1 - v / max);
  const label = (w: Week) =>
    new Date(w.week_start).toLocaleDateString(undefined, {
      month: "short",
      day: "numeric",
    });
  return (
    <Card data-testid="weekly">
      <CardHeader>
        <div>
          <CardTitle>Deliveries per week</CardTitle>
          <CardDescription>
            Hover a week for its cost and median lead time.
          </CardDescription>
        </div>
      </CardHeader>
      <CardContent className="grid grid-cols-[minmax(0,1fr)] gap-2">
        <div ref={box} className="w-full min-w-0">
          <svg
            width={W}
            height={H}
            viewBox={`0 0 ${W} ${H}`}
            className="block"
            role="img"
            aria-label="Deliveries per week"
          >
            {[0, max].map((v) => (
              <g key={v}>
                <line
                  x1={pad.l}
                  x2={W - pad.r}
                  y1={y(v)}
                  y2={y(v)}
                  className="stroke-border"
                  strokeWidth={1}
                />
                <text
                  x={pad.l - 6}
                  y={y(v) + 4}
                  textAnchor="end"
                  className="fill-muted-foreground text-[11px]"
                >
                  {v}
                </text>
              </g>
            ))}
            {weeks.map((w, i) => {
              const cx = pad.l + slot * i + slot / 2;
              const top = y(w.deliveries);
              const h = y(0) - top;
              return (
                <Tip
                  key={w.week_start}
                  side="top"
                  label={
                    <span className="grid">
                      <strong>Week of {label(w)}</strong>
                      <span>{w.deliveries} deliveries</span>
                      <span>{usd(w.cost_usd)} spent</span>
                      <span>
                        median lead time {duration(w.lead_time_median_s)}
                      </span>
                    </span>
                  }
                >
                  <g className="cursor-default">
                    {/* hit target: the whole column, bigger than the mark */}
                    <rect
                      x={cx - slot / 2}
                      y={pad.t}
                      width={slot}
                      height={H - pad.t - pad.b}
                      fill="transparent"
                    />
                    {h > 0 && (
                      <path
                        d={`M${cx - bw / 2},${y(0)} V${top + 4} Q${cx - bw / 2},${top} ${cx - bw / 2 + 4},${top} H${cx + bw / 2 - 4} Q${cx + bw / 2},${top} ${cx + bw / 2},${top + 4} V${y(0)} Z`}
                        fill="var(--series-1)"
                      />
                    )}
                    <text
                      x={cx}
                      y={H - 6}
                      textAnchor="middle"
                      className="fill-muted-foreground text-[11px]"
                    >
                      {label(w)}
                    </text>
                  </g>
                </Tip>
              );
            })}
          </svg>
        </div>
        <details className="min-w-0 overflow-x-auto text-sm">
          <summary className="cursor-pointer text-xs text-muted-foreground">
            Show as table
          </summary>
          <table className="wide mt-2">
            <thead>
              <tr>
                <td>week of</td>
                <td>deliveries</td>
                <td>spent</td>
                <td>median lead time</td>
              </tr>
            </thead>
            <tbody>
              {weeks.map((w) => (
                <tr key={w.week_start}>
                  <td>{label(w)}</td>
                  <td className="tabular-nums">{w.deliveries}</td>
                  <td className="tabular-nums">{usd(w.cost_usd)}</td>
                  <td className="tabular-nums">
                    {duration(w.lead_time_median_s)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      </CardContent>
    </Card>
  );
}

// ------------------------------------------------------------ by workflow --
function ByWorkflow({ o }: { o: Outcomes }) {
  const rows = o.by_workflow ?? [];
  if (!rows.length) return null;
  return (
    <Card data-testid="by-workflow">
      <CardHeader>
        <div>
          <CardTitle>By workflow</CardTitle>
          <CardDescription>
            Compare blueprints, or a workflow before and after a change.
          </CardDescription>
        </div>
      </CardHeader>
      <CardContent>
        <table className="wide">
          <thead>
            <tr>
              <td>workflow</td>
              <td>deliveries</td>
              <td>autonomy</td>
              <td>cost per delivery</td>
              <td>median lead time</td>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.workflow_id}>
                <td>
                  <Link to={`/workflows/${r.workflow_id}`}>
                    {r.workflow_id}
                  </Link>
                </td>
                <Num>{r.deliveries}</Num>
                <Num>{pct(r.autonomy_ratio)}</Num>
                <Num>{usd(r.cost_per_delivery_usd)}</Num>
                <Num>{duration(r.lead_time_median_s)}</Num>
              </tr>
            ))}
          </tbody>
        </table>
      </CardContent>
    </Card>
  );
}

/** Products decommissioned in the window (J5), each with the digest of its sealed decommission record. */
function Retired({ o }: { o: Outcomes }) {
  const rows = o.retired ?? [];
  if (!rows.length) return null;
  return (
    <Card data-testid="retired">
      <CardHeader>
        <div>
          <CardTitle>Retired</CardTitle>
          <CardDescription>
            Products decommissioned in this window. Each keeps its history and a sealed decommission record.
          </CardDescription>
        </div>
      </CardHeader>
      <CardContent>
        <table className="wide">
          <thead>
            <tr>
              <td>product</td>
              <td>retired by</td>
              <td>why</td>
              <td>changes</td>
              <td>deliveries</td>
              <td>record</td>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.product_id}>
                <td>
                  <Link to={`/products/${r.product_id}`}>{r.title}</Link>
                </td>
                <td>
                  {r.retired_by}
                  {r.owner && r.owner !== r.retired_by ? ` (owner ${r.owner})` : ""}
                </td>
                <td className="max-w-[24rem] truncate" title={r.reason}>
                  {r.reason}
                </td>
                <Num>{r.changes}</Num>
                <Num>{r.deliveries}</Num>
                <td>
                  <code className="text-xs text-muted-foreground">{r.record_sha256?.slice(0, 12) ?? "–"}</code>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </CardContent>
    </Card>
  );
}

const Num = ({ children }: { children: ReactNode }) => (
  <td className="tabular-nums">{children}</td>
);

// ---------------------------------------------------------------- effort --
function Quality({ o }: { o: Outcomes }) {
  const pillars = o.quality_pillars ?? [];
  const apps = o.quality_by_app ?? [];
  if (!pillars.length) return null;
  const uncovered = pillars.filter((p) => !p.signals);
  const covered = pillars.filter((p) => p.signals);
  return (
    <Card data-testid="quality">
      <CardHeader>
        <div>
          <CardTitle>Quality pillars of what is live</CardTitle>
          <CardDescription>
            Readiness signals passing per pillar, across live apps' latest
            deliveries ({apps.length} assessed). Each signal counts for one
            pillar; a pillar with no signals is uncovered, not 100%. The Level 3
            gate is unchanged.
          </CardDescription>
        </div>
        {uncovered.length > 0 && (
          <span className="pill warn" title="pillars with no signals yet">
            {uncovered.length} uncovered
          </span>
        )}
      </CardHeader>
      <CardContent className="grid gap-4">
        <PillarBars
          rows={pillars.map((p) => ({
            id: p.pillar,
            title: p.title,
            passed: p.passed ?? 0,
            applicable: p.applicable ?? 0,
            signals: p.signals ?? 0,
          }))}
        />
        {apps.length > 0 && (
          <div className="overflow-x-auto">
            <table className="wide" data-testid="quality-by-app">
              <thead>
                <tr>
                  <td>app</td>
                  {covered.map((p) => (
                    <td key={p.pillar} title={p.title}>
                      {p.pillar}
                    </td>
                  ))}
                </tr>
              </thead>
              <tbody>
                {apps.map((a) => (
                  <tr key={a.change_id}>
                    <td>
                      <Link to={`/products/${a.product_id}`}>{a.product_title}</Link>
                    </td>
                    {covered.map((c) => {
                      const p = (a.pillars ?? []).find(
                        (x) => x.pillar === c.pillar,
                      );
                      const gap = p && (p.passed ?? 0) < (p.applicable ?? 0);
                      return (
                        <Num key={c.pillar}>
                          <span className={cn(gap && "font-semibold")}>
                            {p?.applicable
                              ? `${p.passed}/${p.applicable}`
                              : "—"}
                          </span>
                        </Num>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
            {uncovered.length > 0 && (
              <p className="mt-2 mb-0 text-xs text-muted-foreground">
                Uncovered, so not shown as columns:{" "}
                {uncovered.map((p) => p.title).join(", ")}.
              </p>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function Effort({ o }: { o: Outcomes }) {
  const rows = o.effort_by_station ?? [];
  if (!rows.length) return null;
  return (
    <Card data-testid="effort">
      <CardHeader>
        <div>
          <CardTitle>Agent effort by station</CardTitle>
          <CardDescription>
            Every agent call in this window: where the money and time go, what
            the guardrails refused, and the infrastructure failures retried in
            place. Open a change's Agent calls for transcripts.
          </CardDescription>
        </div>
        <span className={cn("pill", o.guardrail_denials ? "bad" : "ok")}>
          {o.guardrail_denials
            ? `${o.guardrail_denials} guardrail denials`
            : "no guardrail denials"}
        </span>
      </CardHeader>
      <CardContent>
        <table className="wide">
          <thead>
            <tr>
              <td>station</td>
              <td>calls</td>
              <td>cost</td>
              <td>median turns</td>
              <td>median time</td>
              <td>tool calls</td>
              <td>denied</td>
              <td title="Infrastructure failures retried in place, with the time spent waiting">
                retries
              </td>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.station}>
                <td className="font-mono text-xs">{r.station}</td>
                <Num>{r.calls}</Num>
                <Num>{usd(r.cost_usd)}</Num>
                <Num>{r.turns_median ?? "—"}</Num>
                <Num>{duration(r.duration_median_s)}</Num>
                <Num>{r.tool_calls}</Num>
                <Num>
                  {r.denied ? <span className="text-bad">{r.denied}</span> : 0}
                </Num>
                <Num>
                  {r.retries
                    ? `${r.retries} (${duration(r.retry_wait_s)})`
                    : 0}
                </Num>
              </tr>
            ))}
          </tbody>
        </table>
      </CardContent>
    </Card>
  );
}
