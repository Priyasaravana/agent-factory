import { useQuery } from "@tanstack/react-query";
import { KeyRound, Settings2 } from "lucide-react";
import { api, unwrap } from "../api/client";
import type { components } from "../api/schema";
import Problems from "../components/Problems";
import { cn } from "../lib/utils";

type Field = components["schemas"]["SettingField"];

function show(v: unknown): string {
  if (v === null || v === undefined || v === "") return "not set";
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (Array.isArray(v)) return v.length ? v.map(show).join(", ") : "none";
  if (typeof v === "object") {
    const entries = Object.entries(v as Record<string, unknown>);
    return entries.length ? entries.map(([k, x]) => `${k}: ${show(x)}`).join(" · ") : "none";
  }
  return String(v);
}

function Value({ f }: { f: Field }) {
  if (f.credential) {
    const tone = f.credential === "configured" ? "ok" : f.credential === "missing" ? "bad" : "muted";
    return (
      <span className={cn("pill", tone)}>
        <KeyRound aria-hidden /> {f.credential}
      </span>
    );
  }
  return <span className="break-words">{show(f.value)}</span>;
}

/**
 * Factory settings (UI-44): what the factory is set to, read-only, for its admins. Only approved fields, where each
 * value came from, and for credentials only whether they are configured. Editing stays in the config files.
 */
export default function SettingsPage() {
  const q = useQuery({ queryKey: ["factory-settings"], queryFn: () => unwrap(api.GET("/api/factory-settings")) });
  const v = q.data;
  return (
    <div className="grid min-w-0 gap-6">
      <div>
        <h1 className="m-0 flex items-center gap-2 text-2xl font-semibold tracking-tight">
          <Settings2 className="size-6 text-primary" aria-hidden /> Factory settings
        </h1>
        <p className="mt-1 text-sm text-muted-foreground">
          What this factory is set to. To change a value, edit <code>config.local.yaml</code> beside the shipped
          config and restart; values set there are marked <em>yours</em>.
        </p>
      </div>
      <Problems error={q.error ?? null} />
      {v?.sections.map((s) => (
        <section key={s.section} className="grid gap-2 rounded-xl border bg-card p-4" aria-labelledby={`s-${s.section}`}>
          <h2 id={`s-${s.section}`} className="m-0 text-base font-semibold">
            {s.section}
          </h2>
          <dl className="m-0 grid gap-x-4 gap-y-2 text-sm sm:grid-cols-[minmax(12rem,1fr)_2fr]">
            {s.fields.map((f) => (
              <div key={f.path} className="contents">
                <dt className="text-muted-foreground">{f.label}</dt>
                <dd className="m-0 flex flex-wrap items-center gap-2">
                  <Value f={f} />
                  {f.source === "local" && <span className="pill info">yours</span>}
                </dd>
              </div>
            ))}
          </dl>
        </section>
      ))}
    </div>
  );
}
