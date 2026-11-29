import { useQuery } from "@tanstack/react-query";
import { AppWindow, ArrowRight, ArrowUpRight, BellRing, FolderGit2, Plus, Server, Wand2 } from "lucide-react";
import { useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { ACTIVE, api, unwrap, type AttentionItem, type Product } from "../api/client";
import { useHealth } from "../App";
import { useAttention } from "../components/NeedsYou";
import StatusPill from "../components/StatusPill";
import { Button } from "../components/ui/button";
import { ago } from "../lib/time";
import { cn } from "../lib/utils";
import { useAdvanced } from "../simple";

const STOPPED = new Set(["held", "failed", "cancelled", "interrupted", "paused_limits"]);
const TONE_TEXT = { ok: "text-ok", warn: "text-warn", info: "text-info", bad: "text-bad" } as const;
type Filter = "all" | "needs-you" | "in-progress" | "live" | "stopped" | "archived";

/**
 * Home answers one question: what needs me? (UI-10). What the engine says is waiting comes first, then
 * the products, with their counts as filter chips (UI-11). New product is its own page (UI-10, UI-13).
 * An empty factory opens on a guided first start (UI-14, the Guided direction).
 */
export default function HomePage() {
  const [filter, setFilter] = useState<Filter>("all");
  const products = useQuery({
    queryKey: ["products", filter === "archived"],
    queryFn: () => unwrap(api.GET("/api/products", { params: { query: { include_archived: filter === "archived" } } })),
    refetchInterval: 5_000,
  });
  const attention = useAttention();
  const waiting = (attention.data ?? []).filter((a) => a.blocking);
  const all = products.data ?? [];
  const live = all.filter((p) => !p.archived_at);
  const waitingOn = new Set(waiting.map((a) => a.product_id));
  const pick: Record<Filter, (p: Product) => boolean> = {
    all: (p) => !p.archived_at,
    "needs-you": (p) => waitingOn.has(p.id),
    "in-progress": (p) => !!p.latest_status && ACTIVE.has(p.latest_status),
    live: (p) => !!p.release && !p.archived_at,
    stopped: (p) => !!p.latest_status && STOPPED.has(p.latest_status) && !p.archived_at,
    archived: (p) => !!p.archived_at,
  };
  const shown = all.filter(pick[filter]);

  if (products.isSuccess && all.length === 0 && filter === "all") return <FirstStart />;

  return (
    <div className="grid min-w-0 grid-cols-[minmax(0,1fr)] gap-6">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="min-w-0">
          <h1 className="m-0 text-2xl font-semibold tracking-tight">Home</h1>
          <p className="m-0 mt-1 text-sm text-muted-foreground">
            {waiting.length
              ? `${waiting.length} thing${waiting.length === 1 ? "" : "s"} wait${waiting.length === 1 ? "s" : ""} on a person.`
              : "Nothing waits on anyone right now."}
          </p>
        </div>
        <Button asChild variant={waiting.length ? "outline" : "default"}>
          <Link to="/new" className="no-underline hover:no-underline" data-primary-action={waiting.length ? undefined : "new"}>
            <Plus /> New product
          </Link>
        </Button>
      </div>

      {waiting.length > 0 && <NeedsYouList items={waiting} />}

      <section aria-labelledby="products-h" className="grid min-w-0 gap-3">
        <h2 id="products-h" className="m-0 text-base font-semibold">
          Products
        </h2>
        <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label="Show">
          <Chip on={filter === "all"} onClick={() => setFilter("all")} n={live.length}>All</Chip>
          <Chip on={filter === "needs-you"} onClick={() => setFilter("needs-you")} n={live.filter(pick["needs-you"]).length} tone="warn">
            Needs you
          </Chip>
          <Chip on={filter === "in-progress"} onClick={() => setFilter("in-progress")} n={live.filter(pick["in-progress"]).length} tone="info">
            In progress
          </Chip>
          <Chip on={filter === "live"} onClick={() => setFilter("live")} n={live.filter(pick.live).length} tone="ok">
            Live
          </Chip>
          <Chip on={filter === "stopped"} onClick={() => setFilter("stopped")} n={live.filter(pick.stopped).length} tone="bad">
            Stopped
          </Chip>
          <Chip on={filter === "archived"} onClick={() => setFilter("archived")}>Archived and retired</Chip>
        </div>
        {products.isLoading && <div className="h-24 animate-pulse rounded-xl bg-muted" />}
        {products.error && <p className="error">{products.error.message}</p>}
        {products.isSuccess && shown.length === 0 && (
          <p className="m-0 rounded-xl border border-dashed px-4 py-6 text-center text-sm text-muted-foreground">
            No products here.
          </p>
        )}
        {shown.length > 0 && (
          <ul className="m-0 grid list-none gap-0 rounded-xl border bg-card p-1 shadow-sm">
            {shown.map((p) => (
              <ProductRow key={p.id} p={p} waiting={waitingOn.has(p.id)} />
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

function Chip({
  on, onClick, n, tone, children,
}: { on: boolean; onClick: () => void; n?: number; tone?: "ok" | "warn" | "info" | "bad"; children: ReactNode }) {
  return (
    <button
      type="button"
      role="radio"
      aria-checked={on}
      onClick={onClick}
      className={cn(
        "h-8 gap-1.5 rounded-full border px-3 text-sm font-normal shadow-none",
        on ? "border-foreground/30 bg-foreground text-background" : "bg-card text-foreground hover:bg-muted hover:brightness-100",
      )}
    >
      {children}
      {n !== undefined && (
        <span
          className={cn(
            "tabular-nums",
            on ? "opacity-80" : n && tone ? TONE_TEXT[tone] : "text-muted-foreground",
          )}
        >
          {n}
        </span>
      )}
    </button>
  );
}

function NeedsYouList({ items }: { items: AttentionItem[] }) {
  return (
    <section aria-labelledby="needs-h" className="grid gap-2 rounded-xl border border-warn/50 bg-warn/5 p-3 sm:p-4" data-testid="home-needs-you">
      <h2 id="needs-h" className="m-0 flex items-center gap-2 text-base font-semibold">
        <BellRing className="size-4 text-warn" aria-hidden /> What needs you
      </h2>
      <ol className="m-0 grid list-none gap-1.5 p-0">
        {items.slice(0, 6).map((a, n) => (
          <li key={`${a.change_id}-${a.kind}-${n}`}>
            <Link
              to={`/products/${a.product_id}`}
              className={cn(
                "flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 rounded-lg px-3 py-2.5 text-foreground no-underline hover:no-underline",
                n === 0 ? "bg-card shadow-sm ring-1 ring-warn/40" : "hover:bg-card",
              )}
              data-primary-action={n === 0 ? a.kind : undefined}
            >
              <span className="min-w-0 flex-1 basis-56">
                <span className="block font-medium">{a.title}</span>
                <span className="block truncate text-xs text-muted-foreground">
                  {a.product_title} · waiting {ago(a.since).replace(" ago", "")}
                </span>
              </span>
              <span className={cn("inline-flex items-center gap-1 text-sm", n === 0 ? "font-semibold text-primary" : "text-muted-foreground")}>
                Open <ArrowRight className="size-4" aria-hidden />
              </span>
            </Link>
          </li>
        ))}
      </ol>
      {items.length > 6 && <p className="m-0 text-xs text-muted-foreground">and {items.length - 6} more on the products below</p>}
    </section>
  );
}

function ProductRow({ p, waiting }: { p: Product; waiting: boolean }) {
  const { advanced } = useAdvanced();
  const where = p.target === "repo" ? (p.repo_url ?? "").replace(/^https:\/\/(github\.com\/)?/, "") : advanced ? `${p.slug} · ${p.blueprint}` : p.slug;
  return (
    <li className="flex min-w-0 items-center gap-2 rounded-lg pr-3 transition hover:bg-muted/70">
      <Link to={`/products/${p.id}`} className="flex min-w-0 flex-1 flex-wrap items-center gap-3 px-3 py-3 text-foreground no-underline hover:no-underline">
        <span aria-hidden className="grid size-9 shrink-0 place-items-center rounded-lg bg-primary/10 text-sm font-semibold uppercase text-primary">
          {p.target === "repo" ? <FolderGit2 className="size-4" /> : p.title.slice(0, 1)}
        </span>
        <span className="min-w-0 flex-1 basis-40">
          <span className="block truncate font-medium">{p.title}</span>
          <span className="block truncate text-xs text-muted-foreground">
            {where} · {ago(p.created_at)}
            {p.created_by ? ` · by ${p.created_by}` : ""}
          </span>
        </span>
        {waiting && <span className="pill warn">needs you</span>}
        {p.archived_at ? <span className="pill muted">{p.retirement ? "retired" : "archived"}</span> : p.latest_status && <StatusPill status={p.latest_status} />}
      </Link>
      {p.app_url && !p.archived_at && (
        <a href={p.app_url} target="_blank" rel="noreferrer" className="inline-flex shrink-0 items-center gap-0.5 text-xs" aria-label={`Open ${p.title}`}>
          open <ArrowUpRight className="size-3" />
        </a>
      )}
    </li>
  );
}

/** An empty factory (UI-14, Guided): three plain starts and a sample to try in practice mode. */
function FirstStart() {
  const h = useHealth().data;
  const practice = !!h && h.mode !== "live";
  return (
    <div className="mx-auto grid max-w-3xl gap-6 py-4 sm:py-10">
      <div className="grid gap-2">
        <h1 className="m-0 text-3xl font-semibold tracking-tight sm:text-4xl">What should the factory build first?</h1>
        <p className="m-0 max-w-prose text-muted-foreground">
          Describe it in your own words. The factory writes the spec, builds and tests it, puts it live and checks it
          works, then asks what you think.
        </p>
      </div>
      <div className="grid gap-3 sm:grid-cols-3">
        <Start to="/new?start=web" icon={<AppWindow />} title="A web app people use" text="Pages, sign-in and data, ready on a phone." />
        <Start to="/new?start=api" icon={<Server />} title="An API other software calls" text="A service with its own data and checks." />
        <Start to="/new/repository" icon={<FolderGit2 />} title="Improve a repository I have" text="A read-only review first; changes come as pull requests." />
      </div>
      {practice && (
        <div className="flex flex-wrap items-center gap-3 rounded-xl border bg-card px-4 py-3">
          <Wand2 className="size-5 text-primary" aria-hidden />
          <p className="m-0 min-w-0 flex-1 basis-60 text-sm">
            <strong className="font-semibold">Not sure yet?</strong>{" "}
            <span className="text-muted-foreground">Try a sample in practice mode: it's free and takes a few minutes.</span>
          </p>
          <Button asChild>
            <Link to="/new?sample=1" className="no-underline hover:no-underline" data-primary-action="sample">
              Try a sample
            </Link>
          </Button>
        </div>
      )}
    </div>
  );
}

function Start({ to, icon, title, text }: { to: string; icon: ReactNode; title: string; text: string }) {
  return (
    <Link
      to={to}
      className="group grid content-start gap-2 rounded-xl border bg-card p-4 text-foreground no-underline shadow-sm transition hover:border-primary/60 hover:no-underline focus-visible:border-primary"
    >
      <span className="text-primary [&_svg]:size-5">{icon}</span>
      <span className="font-semibold">{title}</span>
      <span className="text-sm text-muted-foreground">{text}</span>
    </Link>
  );
}
