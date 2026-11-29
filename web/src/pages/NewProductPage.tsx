import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AppWindow, ArrowLeft, Clock, FolderGit2, Rocket, ScanSearch, Server } from "lucide-react";
import { useState, type ReactNode } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { api, unwrap } from "../api/client";
import Problems from "../components/Problems";
import { SourcePicker } from "../components/RepoSources";
import StackCards, { type StackCard } from "../components/StackCards";
import { Button } from "../components/ui/button";
import { cn } from "../lib/utils";
import { useAdvanced } from "../simple";

type Start = "web" | "api";
const BUILDS_FOR: Record<Start, string> = { web: "web-app", api: "service" };

const SAMPLE = {
  title: "Team kudos board",
  requirements:
    "A small web app where colleagues thank each other. Anyone signed in can post a short thank-you to a named " +
    "colleague, everyone sees the newest first, and a person can see the thanks they received.",
};

/**
 * New product, its own focused page (UI-10). The first question is what it is, in plain words (UI-12);
 * the stack cards and a written spec are under engineering details. Bringing a repository is a separate
 * start (UI-13). Under Create, the engine's estimate from this factory's own deliveries (UI-14).
 */
export default function NewProductPage({ repository = false }: { repository?: boolean }) {
  return (
    <div className="mx-auto grid w-full max-w-2xl grid-cols-[minmax(0,1fr)] gap-5">
      <Link to="/" className="inline-flex w-fit items-center gap-1 text-sm text-muted-foreground">
        <ArrowLeft className="size-4" /> Home
      </Link>
      {repository ? <RepoStart /> : <ProductStart />}
    </div>
  );
}

function StartChoice({ value, onChange, unavailable }: { value: Start; onChange: (s: Start) => void; unavailable: (s: Start) => boolean }) {
  const opts: [Start | "repo", string, string, ReactNode][] = [
    ["web", "A web app people use", "Pages, sign-in and data, ready on a phone", <AppWindow key="w" />],
    ["api", "An API other software calls", "A service with its own data and checks", <Server key="a" />],
    ["repo", "Improve a repository I have", "Review it first; changes come as pull requests", <FolderGit2 key="r" />],
  ];
  return (
    <div className="grid gap-1.5">
      <span className="text-sm font-medium" id="start-label">
        What is it?
      </span>
      <div role="radiogroup" aria-labelledby="start-label" className="grid gap-2 sm:grid-cols-3">
        {opts.map(([v, title, text, icon]) =>
          v === "repo" ? (
            <Link
              key={v}
              to="/new/repository"
              className="grid content-start gap-1 rounded-lg border bg-card p-3 text-foreground no-underline hover:border-primary/60 hover:no-underline"
            >
              <span className="text-muted-foreground [&_svg]:size-4">{icon}</span>
              <span className="text-sm font-medium">{title}</span>
              <span className="text-xs text-muted-foreground">{text}</span>
            </Link>
          ) : (
            <button
              key={v}
              type="button"
              role="radio"
              aria-checked={value === v}
              disabled={unavailable(v)}
              onClick={() => onChange(v)}
              className={cn(
                "grid h-auto content-start justify-start justify-items-start gap-1 whitespace-normal rounded-lg border p-3 text-left font-normal shadow-none hover:brightness-100",
                value === v ? "border-primary bg-primary/10 text-foreground ring-1 ring-primary/40" : "bg-card text-foreground hover:bg-muted",
              )}
            >
              <span className={cn("[&_svg]:size-4", value === v ? "text-primary" : "text-muted-foreground")}>{icon}</span>
              <span className="text-sm font-medium">{title}</span>
              <span className="text-xs text-muted-foreground">{text}</span>
            </button>
          ),
        )}
      </div>
    </div>
  );
}

/** The blueprint a plain start builds with: the first installed stack that builds that kind of thing. */
function blueprintFor(start: Start, stacks: StackCard[]): string | undefined {
  return stacks.find((s) => s.builds === BUILDS_FOR[start])?.blueprint;
}

function Estimate() {
  const q = useQuery({ queryKey: ["estimate"], queryFn: () => unwrap(api.GET("/api/estimate")), staleTime: 60_000 });
  if (!q.data) return null;
  return (
    <p className="m-0 flex items-start gap-1.5 text-xs text-muted-foreground" data-testid="estimate">
      <Clock className="mt-0.5 size-3.5 shrink-0" aria-hidden /> {q.data.text}
    </p>
  );
}

function ProductStart() {
  const qc = useQueryClient();
  const nav = useNavigate();
  const [params] = useSearchParams();
  const { advanced } = useAdvanced();
  const config = useQuery({ queryKey: ["config"], queryFn: () => unwrap(api.GET("/api/config")) });
  const stacks = config.data?.stacks ?? [];
  const sample = params.get("sample") === "1";
  const [start, setStart] = useState<Start>(params.get("start") === "api" ? "api" : "web");
  const [title, setTitle] = useState(sample ? SAMPLE.title : "");
  const [requirements, setRequirements] = useState(sample ? SAMPLE.requirements : "");
  const [picked, setPicked] = useState<string | null>(null);
  const [format, setFormat] = useState<"prose" | "spec">("prose");
  const selectedStack = picked ? stacks.find((s) => s.blueprint === picked) : undefined;
  const blueprint = config.isSuccess ? selectedStack?.blueprint ?? blueprintFor(start, stacks) : undefined;
  const problem = config.isError
    ? "The factory could not load its available stacks."
    : config.isPending
      ? "Checking which stacks are available…"
      : !blueprint
        ? "There is no installed stack for this choice. Choose another kind or select an installed stack in engineering details."
        : null;
  const loadSpec = async (file: File | undefined) => {
    if (!file) return;
    setRequirements(await file.text());
    setFormat("spec");
    if (!title) setTitle(file.name.replace(/\.(md|markdown|txt)$/i, "").replace(/[-_]+/g, " "));
  };
  const create = useMutation({
    mutationFn: (resolvedBlueprint: string) =>
      unwrap(api.POST("/api/products", { body: { title, requirements, blueprint: resolvedBlueprint, requirements_format: format, target: "new" } })),
    onSuccess: (d) => {
      qc.invalidateQueries({ queryKey: ["products"] });
      toast.success("Product started", { description: d.product.title });
      nav(`/products/${d.product.id}`);
    },
  });
  return (
    <>
      <div>
        <h1 className="m-0 text-2xl font-semibold tracking-tight">New product</h1>
        <p className="m-0 mt-1 text-sm text-muted-foreground">
          Say what you want in your own words. The factory writes the spec, builds and tests it, puts it live and checks it
          works, then asks for your feedback.
        </p>
      </div>
      <form
        className="grid gap-4 rounded-xl border bg-card p-4 shadow-sm sm:p-5"
        onSubmit={(e) => {
          e.preventDefault();
          if (blueprint && !create.isPending) create.mutate(blueprint);
        }}
      >
        <StartChoice
          value={start}
          onChange={(value) => {
            setPicked(null);
            setStart(value);
          }}
          unavailable={(value) => config.isSuccess && !blueprintFor(value, stacks)}
        />
        <label>
          Name
          <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Team kudos board" required minLength={3} />
        </label>
        <label>
          {format === "spec" ? "Your specification" : "What should it do?"}
          <textarea
            rows={format === "spec" ? 14 : 7}
            value={requirements}
            onChange={(e) => setRequirements(e.target.value)}
            placeholder={
              format === "spec"
                ? "Paste your specification (Markdown). Its wording and numbering are kept; the factory only fills gaps."
                : "Who uses it, what they do with it, and anything it must never do."
            }
            required
            minLength={10}
            className="font-sans text-sm"
          />
        </label>
        {advanced && (
          <fieldset className="gap-3" data-testid="new-advanced">
            <legend>Engineering details</legend>
            {stacks.length > 0 && <StackCards
              cards={stacks}
              value={blueprint ?? ""}
              onChange={(id) => {
                const builds = stacks.find((s) => s.blueprint === id)?.builds;
                if (builds === BUILDS_FOR.web) setStart("web");
                if (builds === BUILDS_FOR.api) setStart("api");
                setPicked(id);
              }}
            />}
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span className="font-medium">Requirements as</span>
              <div className="flex gap-1 rounded-lg border bg-card p-0.5" role="radiogroup" aria-label="How you describe it">
                {(
                  [
                    ["prose", "Plain words"],
                    ["spec", "A written spec"],
                  ] as const
                ).map(([v, label]) => (
                  <button key={v} type="button" role="radio" aria-checked={format === v} className={`tab ${format === v ? "active" : ""}`} onClick={() => setFormat(v)}>
                    {label}
                  </button>
                ))}
              </div>
            </div>
            {format === "spec" && (
              <label className="text-xs font-normal text-muted-foreground">
                or load a Markdown file
                <input type="file" accept=".md,.markdown,.txt,text/markdown,text/plain" onChange={(e) => void loadSpec(e.target.files?.[0])} className="text-xs" />
              </label>
            )}
          </fieldset>
        )}
        <div className="grid gap-2">
          {problem && <p role="status" className="m-0 text-sm text-muted-foreground">{problem}</p>}
          <Button disabled={!blueprint || create.isPending} size="lg" className="w-full sm:w-fit" data-primary-action="create">
            <Rocket /> {create.isPending ? "Starting…" : "Create product"}
          </Button>
          <Estimate />
        </div>
        <Problems error={create.error} />
      </form>
    </>
  );
}

function RepoStart() {
  const qc = useQueryClient();
  const nav = useNavigate();
  const { advanced } = useAdvanced();
  const [url, setUrl] = useState("");
  const [branch, setBranch] = useState("");
  const [notes, setNotes] = useState("");
  const [source, setSource] = useState<string | null>(null);
  const onboard = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/repos", { body: { repo_url: url.trim(), branch: branch.trim() || null, notes: notes.trim() || null, source } })),
    onSuccess: (d) => {
      qc.invalidateQueries({ queryKey: ["products"] });
      toast.success("Review started", { description: d.product.title });
      nav(`/products/${d.product.id}`);
    },
  });
  return (
    <>
      <div>
        <h1 className="m-0 text-2xl font-semibold tracking-tight">Bring a repository</h1>
        <p className="m-0 mt-1 text-sm text-muted-foreground">
          The factory reads it without changing anything and reports what it found and what to fix first. Changes you ask
          for later come as pull requests your team merges.
        </p>
      </div>
      <form
        className="grid gap-4 rounded-xl border bg-card p-4 shadow-sm sm:p-5"
        onSubmit={(e) => {
          e.preventDefault();
          onboard.mutate();
        }}
      >
        <label>
          Repository address
          <input
            value={url}
            onChange={(e) => {
              setUrl(e.target.value);
              setSource(null); // the engine picks the access covering the new owner, unless chosen again
            }}
            placeholder="https://github.com/owner/repo"
            required
            type="url"
            pattern="https://.*"
          />
        </label>
        <label>
          What do you want to know? <span className="font-normal text-muted-foreground">(optional)</span>
          <textarea
            rows={4}
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            placeholder="Is it ready for production? What should we fix first?"
            className="font-sans text-sm"
          />
        </label>
        {advanced && (
          <fieldset className="gap-3" data-testid="repo-advanced">
            <legend>Engineering details</legend>
            <label>
              Branch <span className="font-normal text-muted-foreground">(optional: the default branch)</span>
              <input value={branch} onChange={(e) => setBranch(e.target.value)} placeholder="main" />
            </label>
            <SourcePicker url={url} value={source} onChange={setSource} />
          </fieldset>
        )}
        <Button disabled={onboard.isPending} size="lg" className="w-full sm:w-fit" data-primary-action="review">
          <ScanSearch /> {onboard.isPending ? "Starting…" : "Review the repository"}
        </Button>
        <Problems error={onboard.error} />
      </form>
    </>
  );
}
