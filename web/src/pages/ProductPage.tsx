import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  KeyRound,
  Archive,
  ArrowLeft,
  ArrowUpRight,
  FileText,
  GitBranch,
  Globe,
  Layers,
  Link2,
  MoreHorizontal,
  PowerOff,
} from "lucide-react";
import { toast } from "sonner";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useParams } from "react-router-dom";
import { ACTIVE, KIND_LABEL, api, unwrap } from "../api/client";
import Problems from "../components/Problems";
import ChangePanel from "../components/ChangePanel";
import WorkLedger from "../components/WorkLedger";
import { useAttention } from "../components/NeedsYou";
import { HealthCard, Timeline, WhatsNext, useOverview } from "../components/ProductOverview";
import NextIteration from "../components/NextIteration";
import { Panel, openPanel } from "../components/ui/panel";
import SpendCard from "../components/SpendCard";
import { useAuth } from "../auth";
import ReadyFor from "../components/ReadyFor";
import ReleaseStrategy from "../components/ReleaseStrategy";
import TelemetrySetup from "../components/TelemetrySetup";
import Operations from "../components/Operations";
import { ProductHistory, RetireButton, Retired } from "../components/Retire";
import { ProductSource } from "../components/RepoSources";
import { Button } from "../components/ui/button";
import { ConfirmDialog } from "../components/ui/confirm-dialog";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from "../components/ui/dropdown-menu";
import { useAdvanced } from "../simple";
import { ago } from "../lib/time";
import { cn } from "../lib/utils";

export default function ProductPage() {
  const { productId = "" } = useParams();
  // Simple or Advanced is one per-person switch now (ui-redesign.md, rule 4), in the user menu
  const { advanced, setAdvanced } = useAdvanced();
  const detail = useQuery({
    queryKey: ["product", productId],
    queryFn: () =>
      unwrap(
        api.GET("/api/products/{product_id}", {
          params: { path: { product_id: productId } },
        }),
      ),
    refetchInterval: 4_000,
  });
  const [selected, setSelected] = useState<string | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const [destination, setDestination] = useState<{ productId: string; panel: string } | null>(null);
  const go = (id: string, panel: string) => {
    setSelected(id);
    setDestination({ productId, panel });
  };
  // what the next iteration addresses: ticked on the card or added from Work items (one flow)
  const [nextPicks, setNextPicks] = useState<Set<string>>(new Set());
  const attention = useAttention(productId, true);
  const [confirmArchive, setConfirmArchive] = useState(false);
  const [retireOpen, setRetireOpen] = useState(false);
  const overview = useOverview(productId);
  const qc = useQueryClient();
  const auth = useAuth();
  const archive = useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/products/{product_id}/archive", {
          params: { path: { product_id: productId } },
        }),
      ),
    onSuccess: (o) => {
      setConfirmArchive(false);
      qc.invalidateQueries({ queryKey: ["product", productId] });
      qc.invalidateQueries({ queryKey: ["products"] });
      qc.invalidateQueries({ queryKey: ["overview", productId] });
      toast.success("Product archived", {
        description: `${o.title}: app removed, port freed`,
      });
    },
  });

  useEffect(() => {
    const page = root.current;
    if (!detail.isSuccess || !page || !destination || destination.productId !== productId) return;
    const openWhenMounted = () => {
      if (!page.querySelector(`#${CSS.escape(destination.panel)}`)) return;
      observer.disconnect();
      openPanel(destination.panel);
      setDestination(null);
    };
    const observer = new MutationObserver(openWhenMounted);
    observer.observe(page, { childList: true, subtree: true });
    openWhenMounted();
    return () => observer.disconnect();
  }, [detail.isSuccess, destination, productId]);

  if (detail.isLoading)
    return <div className="h-40 animate-pulse rounded-xl bg-muted" />;
  if (detail.error) return <p className="error">{detail.error.message}</p>;
  const { product, changes, feedback, spend } = detail.data!;
  const changeId = selected ?? product.latest_change_id ?? changes[0]?.id;
  // the product's creator, its named owner or an admin steers it (the engine checks it too)
  const canSteer =
    auth.kind === "open" ||
    (auth.kind === "signed-in" &&
      (auth.me.role === "admin" ||
        !product.created_by ||
        product.created_by === auth.me.username ||
        product.owner === auth.me.username));
  const retirement = product.retirement;
  const retiring = !!retirement && !retirement.finished_at;
  // a delivered product is retired (J5: export, undeploy, archive, sealed record); one that never
  // delivered is simply archived
  const retireInstead = product.target !== "repo" && (!!product.release || !!retirement);

  return (
    <div ref={root} className="grid min-w-0 grid-cols-[minmax(0,1fr)] gap-5">
      <Link
        to="/"
        className="inline-flex w-fit items-center gap-1 text-sm text-muted-foreground"
      >
        <ArrowLeft className="size-4" /> Home
      </Link>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h1 className="m-0 break-words text-2xl font-semibold tracking-tight">{product.title}</h1>
          <p className="m-0 mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground">
            {overview.data && (
              <span className={cn("pill", overview.data.status.tone)} data-testid="product-status">
                {overview.data.status.text}
              </span>
            )}
            <span>
              created {ago(product.created_at)}
              {product.created_by ? ` by ${product.created_by}` : ""}
              {product.owner ? ` · owned by ${product.owner}` : ""}
            </span>
          </p>
        </div>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="outline" size="sm" aria-label="More actions" data-testid="more-menu">
              <MoreHorizontal /> More
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-56">
            {product.app_url && !product.archived_at && (
              <DropdownMenuItem asChild>
                <a href={product.app_url} target="_blank" rel="noreferrer" className="text-foreground no-underline hover:no-underline">
                  <ArrowUpRight /> Open the app
                </a>
              </DropdownMenuItem>
            )}
            <DropdownMenuItem
              onSelect={() => {
                void navigator.clipboard?.writeText(window.location.href).then(
                  () => toast.success("Link copied"),
                  () => toast.error("Couldn't copy the link"),
                );
              }}
            >
              <Link2 /> Copy link to this page
            </DropdownMenuItem>
            {canSteer && retireInstead && !retirement?.finished_at && (
              <>
                <DropdownMenuSeparator />
                <DropdownMenuItem
                  onSelect={() => setRetireOpen(true)}
                  disabled={!retiring && !!product.latest_status && ACTIVE.has(product.latest_status)}
                  className="text-bad"
                  data-testid="retire"
                >
                  <PowerOff /> {retiring ? "Continue retiring" : "Retire…"}
                </DropdownMenuItem>
              </>
            )}
            {!product.archived_at && !retireInstead && (
              <>
                <DropdownMenuSeparator />
                <DropdownMenuItem
                  onSelect={() => setConfirmArchive(true)}
                  disabled={product.latest_status ? ACTIVE.has(product.latest_status) : false}
                  className="text-bad"
                >
                  <Archive /> Archive…
                </DropdownMenuItem>
              </>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
        {canSteer && retireInstead && !retirement?.finished_at && (
          <RetireButton product={product} open={retireOpen} onOpenChange={setRetireOpen} hideTrigger />
        )}
      </div>
      {retirement && <Retired product={product} />}
      {overview.error && <p className="error m-0">{overview.error.message}</p>}
      {overview.data && (!product.archived_at || retiring) && (
        <WhatsNext
          overview={overview.data}
          onOpenAction={(item) => {
            if (item.kind === "retire" && canSteer) setRetireOpen(true);
            else go(item.change_id, item.panel);
          }}
        />
      )}
      {overview.data && (
        <div className="grid grid-cols-[minmax(0,1fr)] items-start gap-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
          <HealthCard overview={overview.data} appUrl={product.archived_at ? null : product.app_url} />
          <Timeline
            overview={overview.data}
            onOpenEvidence={(id) => {
              setAdvanced(true);
              go(id, "evidence");
            }}
          />
        </div>
      )}
      {!product.archived_at && product.target !== "repo" && (
        <NextIteration
          productId={product.id}
          latestStatus={product.latest_status}
          picked={nextPicks}
          onPickedChange={setNextPicks}
          onStarted={() => setSelected(null)}
          onFollow={(id) => {
            setSelected(id);
            document.getElementById("change")?.scrollIntoView({ behavior: "smooth", block: "start" });
          }}
        />
      )}
      {!product.archived_at && product.target !== "repo" && product.release && (
        <Operations productId={product.id} canSteer={canSteer} />
      )}
      {(advanced || !!retirement) && <ProductHistory productId={product.id} defaultOpen={!!retirement?.finished_at} />}
      {product.archived_at && !retirement && (
        <p className="note m-0">
          Archived {ago(product.archived_at)}
          {product.archived_by ? ` by ${product.archived_by}` : ""}. The app was
          removed from the cluster and its port freed; the product repo, changes
          and evidence are kept. Create a new product to build it again.
        </p>
      )}
      <ConfirmDialog
        open={confirmArchive}
        onOpenChange={setConfirmArchive}
        title={`Archive “${product.title}”?`}
        confirm="Archive product"
        destructive
        busy={archive.isPending}
        onConfirm={() => archive.mutate()}
      >
        <p className="m-0">
          The running app{product.app_url ? ` at ${product.app_url}` : ""} is
          removed from the cluster and its port is freed for new products. No
          further iterations are possible.
        </p>
        <p className="m-0">
          Kept: the product repo, every change, its events and evidence.
        </p>
        <Problems error={archive.error} />
      </ConfirmDialog>

      <div className={cn("grid grid-cols-2 items-start gap-3", advanced && "lg:grid-cols-4")}>
        {advanced && <Fact icon={<Layers />} label="Blueprint">
          {product.blueprint}
          {product.pack && (
            <span className="block text-xs font-normal text-muted-foreground">
              stack pack {product.pack}
            </span>
          )}
          {product.target === "repo" && (
            <span
              className="block whitespace-normal text-xs font-normal text-muted-foreground"
              data-testid="stack-guidance"
            >
              {(product.stack_matches ?? []).length === 0
                ? "no stack pack detected: generic mode"
                : (product.stack_matches ?? []).map((m) => (
                    <span key={`${m.id}:${m.folder}`} className="block">
                      {m.title || m.id} guidance in{" "}
                      {m.folder ? `${m.folder}/` : "root"}
                      {(m.egress ?? []).length > 0 &&
                        ` · egress ${(m.egress ?? []).join(", ")}`}
                    </span>
                  ))}
            </span>
          )}
        </Fact>}
        {product.target === "repo" ? (
          <Fact icon={<GitBranch />} label="Branch">
            {product.repo_ref ?? (
              <span className="text-muted-foreground">
                default (found on clone)
              </span>
            )}
          </Fact>
        ) : (
          <Fact icon={<Globe />} label="App">
            {product.app_url ? (
              <a
                href={product.app_url}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-0.5"
              >
                {product.app_url.replace(/^https?:\/\//, "")}{" "}
                <ArrowUpRight className="size-3" />
              </a>
            ) : (
              <span className="text-muted-foreground">
                {product.archived_at
                  ? "removed from the cluster"
                  : product.host_port
                    ? `will be served on :${product.host_port}`
                    : "not deployed yet"}
              </span>
            )}
          </Fact>
        )}
        <Fact icon={<GitBranch />} label="Repository">
          {product.repo_url ? (
            <a
              href={product.repo_url}
              target="_blank"
              rel="noreferrer"
              className="truncate"
            >
              {product.repo_url.replace(/^https:\/\/(github\.com\/)?/, "")}
            </a>
          ) : (
            <span className="text-muted-foreground">local only</span>
          )}
        </Fact>
        {product.target === "repo" && product.repo_url && (
          <Fact icon={<KeyRound />} label="Reached through">
            <ProductSource productId={product.id} repoUrl={product.repo_url} current={product.repo_source} />
          </Fact>
        )}
        {advanced && <SpendCard spend={spend} />}
      </div>

      {advanced && <Panel
        id="requirements"
        icon={<FileText className="text-primary" />}
        title={
          product.target === "repo"
            ? "What the team wants to know"
            : "Requirements"
        }
        summary={
          <>
            <span className="line-clamp-1">
              {product.requirements.split("\n")[0]}
            </span>
            {feedback.length > 0 && (
              <span className="pill muted">
                {feedback.length} change request
                {feedback.length === 1 ? "" : "s"}
              </span>
            )}
          </>
        }
      >
        <pre className="pre m-0">{product.requirements}</pre>
        {feedback.length > 0 && (
          <div className="grid gap-1">
            <span className="text-sm font-medium">
              Change requests ({feedback.length})
            </span>
            <ol className="m-0 grid gap-2 pl-5 text-sm">
              {feedback.map((f) => (
                <li key={f.id}>{f.text}</li>
              ))}
            </ol>
          </div>
        )}
      </Panel>}

      {product.target !== "repo" && !product.archived_at && (
        <ReadyFor productId={product.id} latestStatus={product.latest_status} />
      )}

      {product.target !== "repo" && !product.archived_at && (
        <TelemetrySetup productId={product.id} canChange={canSteer} />
      )}
      {advanced && product.target !== "repo" && !product.archived_at && (
        <ReleaseStrategy
          productId={product.id}
          canChange={!product.archived_at && canSteer}
        />
      )}

      {advanced && <WorkLedger
        productId={product.id}
        canChange={
          !product.archived_at &&
          !ACTIVE.has(String(product.latest_status ?? ""))
        }
        attention={(attention.data ?? []).some(
          (a) => a.kind === "accept_risk",
        )}
        onChanged={() =>
          qc.invalidateQueries({ queryKey: ["product", productId] })
        }
        {...(product.target !== "repo" && !product.archived_at
          ? {
              nextIteration: nextPicks,
              onAddToNext: (ids: string[]) =>
                setNextPicks(new Set([...nextPicks, ...ids])),
            }
          : {})}
      />}

      {changes.length > 1 && (
        <div
          className="flex w-fit flex-wrap gap-1 rounded-lg border bg-card p-1"
          role="tablist"
          aria-label="Iterations"
        >
          {changes.map((r) => (
            <button
              key={r.id}
              role="tab"
              aria-selected={r.id === changeId}
              className={cn("tab", r.id === changeId && "active")}
              onClick={() => {
                setDestination(null);
                setSelected(r.id);
              }}
            >
              iteration {r.iteration}
              {r.kind && r.kind !== "new" && r.kind !== "feature"
                ? ` · ${KIND_LABEL[r.kind]}`
                : ""}
            </button>
          ))}
        </div>
      )}
      {changeId && (
        <div id="change" className="grid min-w-0 scroll-mt-4">
          <ChangePanel
            canSteer={canSteer}
            simple={!advanced}
            key={changeId}
            changeId={changeId}
            productId={product.id}
            archived={!!product.archived_at}
            target={product.target}
          />
        </div>
      )}
    </div>
  );
}

function Fact({
  icon,
  label,
  children,
}: {
  icon: ReactNode;
  label: string;
  children: ReactNode;
}) {
  return (
    <div className="flex min-w-0 items-start gap-3 rounded-xl border bg-card px-4 py-3 shadow-sm">
      <span className="mt-0.5 text-muted-foreground [&_svg]:size-4">
        {icon}
      </span>
      <div className="min-w-0">
        <div className="text-xs font-medium text-muted-foreground">{label}</div>
        <div className="truncate text-sm">{children}</div>
      </div>
    </div>
  );
}
