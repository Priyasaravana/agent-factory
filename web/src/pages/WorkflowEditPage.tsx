import { cn } from "../lib/utils";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { toast } from "sonner";
import { api, unwrap, type AgentSpec, type DraftView, type RefDoc } from "../api/client";
import type { components } from "../api/schema";
import AgentCard from "../components/AgentCard";
import AgentEditor from "../components/AgentEditor";
import PhaseBoard, { type BoardOps } from "../components/PhaseBoard";

type Editing = { kind: "agent"; spec?: AgentSpec } | { kind: "doc"; doc?: RefDoc } | null;

type Tab = "stations" | "approvals" | "agents" | "docs" | "evaluation";
const TABS: [Tab, string][] = [
  ["stations", "Stations"],
  ["approvals", "Approvals"],
  ["agents", "Agents"],
  ["docs", "Docs"],
  ["evaluation", "Evaluation"],
];

export default function WorkflowEditPage() {
  const { workflowId = "" } = useParams();
  const wid = { workflow_id: workflowId };
  const qc = useQueryClient();
  const nav = useNavigate();
  const draft = useQuery({
    queryKey: ["draft", workflowId],
    queryFn: () => unwrap(api.GET("/api/workflows/{workflow_id}/draft", { params: { path: wid } })),
  });
  const templates = useQuery({ queryKey: ["templates"], queryFn: () => unwrap(api.GET("/api/workflow-templates")) });
  const [template, setTemplate] = useState("");
  const [gh, setGh] = useState({ repo: "", path: "", ref: "main" });
  const catalog = useQuery({ queryKey: ["catalog"], queryFn: () => unwrap(api.GET("/api/catalog")) });
  const [editing, setEditing] = useState<Editing>(null);
  const [note, setNote] = useState("");
  const [dupFrom, setDupFrom] = useState<string | null>(null);
  const [dupId, setDupId] = useState("");
  // UI-41: one tab at a time instead of one 4,000 px page; the publish bar stays on top
  const [tab, setTab] = useState<Tab>("stations");

  const apply = (d: DraftView) => qc.setQueryData(["draft", workflowId], d);
  const m = useMutation({
    mutationFn: (fn: () => Promise<DraftView>) => fn(),
    onSuccess: (d) => {
      apply(d);
      setEditing(null);
      setDupFrom(null);
    },
  });
  const publish = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/workflows/{workflow_id}/draft/publish", { params: { path: wid }, body: { note } })),
    onSuccess: (info) => {
      ["draft", "workflow", "wf-versions", "workflows", "config", "evals"].forEach((k) =>
        qc.invalidateQueries({ queryKey: [k] }),
      );
      if (info.evaluation) toast(`v${info.version} published: ${info.evaluation}`);
      nav(`/workflows/${workflowId}`);
    },
  });

  if (!draft.data || !catalog.data) return <p className="muted">Loading…</p>;
  const d = draft.data;
  const boardOps: BoardOps = {
    run: (fn) => m.mutate(fn),
    apply,
    busy: m.isPending,
    editAgent: (id) => {
      const spec = d.agents.find((a) => a.spec.id === id)?.spec;
      if (!spec) return;
      setEditing({ kind: "agent", spec });
      setTab("agents");
      requestAnimationFrame(() => document.getElementById("agents")?.scrollIntoView({ behavior: "smooth" }));
    },
  };

  return (
    <div className="stack">
      <section className="card sticky top-0 z-10">
        <div className="row spread">
          <h2>
            Edit workflow <code>{workflowId}</code> <span className="pill muted">draft from v{d.base_version}</span>{" "}
            {d.dirty ? <span className="pill warn">unpublished changes</span> : <span className="pill ok">no changes</span>}
          </h2>
          <Link to={`/workflows/${workflowId}`}>← back to the workflow</Link>
        </div>
        {d.stale && (
          <p className="note">
            The active workflow is now v{d.active_version}. Publishing this draft will replace it; discard to start from v
            {d.active_version}.
          </p>
        )}
        {Object.keys(d.skill_updates ?? {}).length > 0 && (
          <p className="note">
            Updated imported skills will be pinned when you publish:{" "}
            {Object.entries(d.skill_updates!).map(([n, sha]) => (
              <code key={n}>
                {n}@{sha.slice(0, 7)}{" "}
              </code>
            ))}
          </p>
        )}
        {d.problems.length > 0 && (
          <div className="problems">
            <strong>Fix before publishing:</strong>
            <ul>{d.problems.map((p) => <li key={p}>{p}</li>)}</ul>
          </div>
        )}
        {(d.warnings ?? []).length > 0 && (
          <details className="warnings">
            <summary>{d.warnings!.length} suggestion(s) — publishing is allowed</summary>
            <ul>{d.warnings!.map((w) => <li key={w}>{w}</li>)}</ul>
          </details>
        )}
        <div className="row">
          <input
            className="grow"
            placeholder="What changed? e.g. stricter acceptance agent"
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
          <button
            disabled={(!d.dirty && Object.keys(d.skill_updates ?? {}).length === 0) || d.problems.length > 0 || note.trim().length < 3 || publish.isPending}
            onClick={() => publish.mutate()}
          >
            Publish as v{d.next_version || Math.max(d.active_version, d.base_version) + 1}
          </button>
          <button
            className="secondary"
            disabled={!d.dirty}
            onClick={() => m.mutate(() => unwrap(api.DELETE("/api/workflows/{workflow_id}/draft", { params: { path: wid } })))}
          >
            Discard draft
          </button>
        </div>
        {publish.error && <p className="error">{publish.error.message}</p>}
        <p className="muted small">
          Changes are saved to the draft as you go. Publishing validates the workflow (including each station's role and
          tool needs) and makes it the active version for new changes; changes in flight keep their version.
          {d.eval_gate === "block" && (d.evals?.length ?? 0) > 0 && (
            <>
              {" "}
              <strong>Evaluation gate is on:</strong> the new version is first measured on {d.evals!.length} fixed
              requests against the active version, and activates only if nothing regressed. This draft is kept until then.
            </>
          )}
        </p>
      </section>

      <div className="flex flex-wrap gap-1 rounded-lg border bg-card p-0.5" role="tablist" aria-label="Workflow parts">
        {TABS.map(([id, label]) => (
          <button key={id} role="tab" aria-selected={tab === id} className={cn("tab", tab === id && "active")} onClick={() => setTab(id)}>
            {label}
          </button>
        ))}
      </div>

      {tab === "stations" && (
      <section className="card">
        <div className="mb-3 grid gap-0.5">
          <h3 className="m-0">Stations</h3>
          <p className="muted small m-0">
            What runs, phase by phase. Add stations to each phase, or pick a preset where the lane offers them.
          </p>
        </div>
        <PhaseBoard workflowId={workflowId} draft={d} catalog={catalog.data} ops={boardOps} />
        {m.error && <p className="error">{m.error.message}</p>}
      </section>
      )}

      {tab === "approvals" && (<>
      <section className="card" data-testid="spec-review-setting">
        <h3>Spec review gate</h3>
        <p className="muted small">
          Pause each change after design until a person approves the specification (product spec, technical design,
          numbered requirements and acceptance scenarios). Reviewers can approve, request changes or edit the spec.
        </p>
        <div className="flex flex-wrap gap-1 rounded-lg border bg-card p-1 w-fit" role="radiogroup" aria-label="Spec review">
          {(
            [
              ["off", "Off", "never pause (fully automatic)"],
              ["first", "First iteration", "new products pause; feedback changes continue"],
              ["always", "Every iteration", "every run pauses after design"],
            ] as const
          ).map(([value, label, hint]) => (
            <button
              key={value}
              role="radio"
              aria-checked={d.spec_review === value}
              title={hint}
              className={`tab ${d.spec_review === value ? "active" : ""}`}
              disabled={m.isPending}
              onClick={() =>
                m.mutate(() =>
                  unwrap(
                    api.PATCH("/api/workflows/{workflow_id}/draft/settings", {
                      params: { path: wid },
                      body: { spec_review: value },
                    }),
                  ),
                )
              }
            >
              {label}
            </button>
          ))}
        </div>
      </section>

      {d.stations.some((s) => s.handler === "design") && (
        <section className="card" data-testid="decisions-setting">
          <h3>Design decisions</h3>
          <p className="muted small">
            Who answers the stack's design questions (sign-in, roles, data, look…). The architect always recommends an
            answer for each. With <strong>Ask a person</strong> every change waits on the review page after design, where
            you confirm or change the choices and talk them through with the architect, then approve.
          </p>
          <div
            className="flex flex-wrap gap-1 rounded-lg border bg-card p-1 w-fit"
            role="radiogroup"
            aria-label="Design decisions"
          >
            {(
              [
                ["autonomous", "Architect decides", "the architect's recommendations stand; the change doesn't wait"],
                ["ask", "Ask a person", "wait on the review page until a person agrees the choices"],
              ] as const
            ).map(([value, label, hint]) => (
              <button
                key={value}
                role="radio"
                aria-checked={d.decisions === value}
                title={hint}
                className={`tab ${d.decisions === value ? "active" : ""}`}
                disabled={m.isPending}
                onClick={() =>
                  m.mutate(() =>
                    unwrap(
                      api.PATCH("/api/workflows/{workflow_id}/draft/settings", {
                        params: { path: wid },
                        body: { decisions: value },
                      }),
                    ),
                  )
                }
              >
                {label}
              </button>
            ))}
          </div>
          {Object.keys(d.decision_constraints ?? {}).length > 0 && (
            <p className="muted small">
              Allowed options are fixed for:{" "}
              {Object.entries(d.decision_constraints ?? {})
                .map(([q, opts]) => `${q} (${opts.join(", ")})`)
                .join("; ")}
              .
            </p>
          )}
        </section>
      )}

      {d.works_on === "repo" &&
        d.stations.some((s) => s.handler === "handover" || s.handler === "pull-request") && (
        <section className="card" data-testid="ci-fix-setting">
          <h3>Red CI on a pull request</h3>
          <p className="muted small">
            When the team's CI fails on a pull request this lane opened, the factory offers a fix that continues the
            same pull request: it works on the pull request's branch and pushes to it (fast-forward only, never forced,
            never a second pull request). With <strong>Fix by itself</strong> the factory starts it on its own, once per
            failing commit and at most a few times per pull request; a member can always start one from the change page.
          </p>
          <div className="flex flex-wrap gap-1 rounded-lg border bg-card p-1 w-fit" role="radiogroup" aria-label="CI fix">
            {(
              [
                ["ask", "A member starts it", "the change page offers the fix; nothing starts until someone presses it"],
                ["autonomous", "Fix by itself", "the factory starts the fix when it reads red CI on the pull request"],
              ] as const
            ).map(([value, label, hint]) => (
              <button
                key={value}
                role="radio"
                aria-checked={d.ci_fix === value}
                title={hint}
                className={`tab ${d.ci_fix === value ? "active" : ""}`}
                disabled={m.isPending}
                onClick={() =>
                  m.mutate(() =>
                    unwrap(
                      api.PATCH("/api/workflows/{workflow_id}/draft/settings", {
                        params: { path: wid },
                        body: { ci_fix: value },
                      }),
                    ),
                  )
                }
              >
                {label}
              </button>
            ))}
          </div>
        </section>
      )}

      {d.works_on === "repo" &&
        d.stations.some((s) => s.handler === "handover" || s.handler === "pull-request") && (
        <section className="card" data-testid="pr-feedback-setting">
          <h3>Feedback on a pull request</h3>
          <p className="muted small">
            When someone with write access to the repo reviews a pull request this lane opened (changes requested, a
            line comment, a question in the conversation), the factory offers a change that answers each piece on the
            same pull request: it fixes the code and pushes to the branch (fast-forward only), replies with an answer,
            or explains why it would not change it. Replies go in each comment's thread. Feedback from anyone else is
            shown, never acted on. With <strong>Answer by itself</strong> the factory starts it on its own, never twice
            for the same feedback and at most a few times per pull request.
          </p>
          <div className="flex flex-wrap gap-1 rounded-lg border bg-card p-1 w-fit" role="radiogroup" aria-label="Feedback">
            {(
              [
                ["ask", "A member starts it", "the change page offers to answer; nothing starts until someone presses it"],
                ["autonomous", "Answer by itself", "the factory answers when it reads new feedback from the team"],
              ] as const
            ).map(([value, label, hint]) => (
              <button
                key={value}
                role="radio"
                aria-checked={d.pr_feedback === value}
                title={hint}
                className={`tab ${d.pr_feedback === value ? "active" : ""}`}
                disabled={m.isPending}
                onClick={() =>
                  m.mutate(() =>
                    unwrap(
                      api.PATCH("/api/workflows/{workflow_id}/draft/settings", {
                        params: { path: wid },
                        body: { pr_feedback: value },
                      }),
                    ),
                  )
                }
              >
                {label}
              </button>
            ))}
          </div>
        </section>
      )}
      </>)}

      {tab === "evaluation" && (<>

      {d.evaluable ? (
        <EvalSettings
          d={d}
          busy={m.isPending}
          setGate={(value) =>
            m.mutate(() =>
              unwrap(
                api.PATCH("/api/workflows/{workflow_id}/draft/settings", {
                  params: { path: wid },
                  body: { eval_gate: value },
                }),
              ),
            )
          }
          saveCases={(cases) =>
            m.mutate(() =>
              unwrap(api.PUT("/api/workflows/{workflow_id}/draft/evals", { params: { path: wid }, body: { cases } })),
            )
          }
        />
      ) : (
        d.eval_gate !== "off" && (
          <section className="card">
            <h3>Evaluation gate</h3>
            <p className="warnings">
              The gate is set to <strong>{d.eval_gate}</strong>, but evaluations build fixed new products and this lane
              doesn't build new products, so no version could ever pass it. Turn it off to publish.
            </p>
            <button disabled={m.isPending} onClick={() =>
              m.mutate(() =>
              unwrap(
                api.PATCH("/api/workflows/{workflow_id}/draft/settings", {
                  params: { path: wid },
                  body: { eval_gate: "off" },
                }),
              ),
            )
            }>
              Turn the evaluation gate off
            </button>
          </section>
        )
      )}

      </>)}

      {tab === "approvals" && (
      <section className="card" data-testid="learn-setting">
        <h3>Learn from changes</h3>
        <p className="muted small">
          After a run that needed help, suggest short lessons for the agent that caused it. Suggestions appear on the
          workflow page for an admin to accept into this draft or reject; nothing changes until you publish.
        </p>
        <label className="flex w-fit items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={d.learn_from_runs ?? true}
            disabled={m.isPending}
            onChange={(e) =>
              m.mutate(() =>
                unwrap(
                  api.PATCH("/api/workflows/{workflow_id}/draft/settings", {
                    params: { path: wid },
                    body: { learn_from_runs: e.target.checked },
                  }),
                ),
              )
            }
          />
          Suggest learnings after runs that needed help
        </label>
      </section>
      )}

      {tab === "stations" && (
      <details className="card">
        <summary className="cursor-pointer font-medium">Start over from a template</summary>

      <div>
        <h3>Start from a template</h3>
        <p className="muted small">
          Replaces this draft with a template. Nothing changes for orders until you publish. Current draft template:{" "}
          <code>{d.template}</code>
        </p>
        <div className="row">
          <select value={template} onChange={(e) => setTemplate(e.target.value)}>
            <option value="">built-in template…</option>
            {templates.data?.map((t) => (
              <option key={t.name} value={t.name}>
                {t.name} — {t.stations.length} stations
              </option>
            ))}
          </select>
          <button
            className="secondary"
            disabled={!template || m.isPending}
            onClick={() =>
              m.mutate(() =>
                unwrap(
                  api.POST("/api/workflows/{workflow_id}/draft/from-template", {
                    params: { path: wid },
                    body: { template },
                  }),
                ),
              )
            }
          >
            Use template
          </button>
        </div>
        <div className="row">
          <input placeholder="owner/repo" value={gh.repo} onChange={(e) => setGh({ ...gh, repo: e.target.value })} />
          <input
            className="grow"
            placeholder="path/to/folder (contains workflow.yaml)"
            value={gh.path}
            onChange={(e) => setGh({ ...gh, path: e.target.value })}
          />
          <input placeholder="ref" value={gh.ref} onChange={(e) => setGh({ ...gh, ref: e.target.value })} />
          <button
            className="secondary"
            disabled={!gh.repo || m.isPending}
            onClick={() =>
              m.mutate(() =>
                unwrap(
                  api.POST("/api/workflows/{workflow_id}/draft/from-github", { params: { path: wid }, body: gh }),
                ),
              )
            }
          >
            Import from GitHub
          </button>
        </div>
        <p className="muted small">
          GitHub imports are pinned to the exact commit. Private repos use <code>SKILLS_GITHUB_TOKEN</code> from{" "}
          <code>.env</code>.
        </p>
      </div>
      </details>
      )}


      {tab === "agents" && (
      <section className="card scroll-mt-4" id="agents">
        <div className="row spread">
          <h3>Agents</h3>
          <button onClick={() => setEditing({ kind: "agent" })}>New agent</button>
        </div>
        {m.error && <p className="error">{m.error.message}</p>}
        {editing?.kind === "agent" && (
          <AgentEditor
            key={editing.spec?.id ?? "new"}
            initial={editing.spec}
            catalog={catalog.data}
            docs={d.docs}
            saving={m.isPending}
            error={m.error?.message}
            onCancel={() => setEditing(null)}
            onSave={(spec) =>
              m.mutate(() =>
                unwrap(
                  api.PUT("/api/workflows/{workflow_id}/draft/agents/{agent_id}", {
                    params: { path: { ...wid, agent_id: spec.id } },
                    body: spec,
                  }),
                ),
              )
            }
          />
        )}
        <div className="grid2">
          {d.agents.map((a) => (
            <AgentCard
              key={a.spec.id}
              a={a}
              actions={
                <>
                  <button className="secondary" onClick={() => setEditing({ kind: "agent", spec: a.spec })}>
                    Edit
                  </button>
                  {dupFrom === a.spec.id ? (
                    <>
                      <input value={dupId} onChange={(e) => setDupId(e.target.value)} placeholder="new-agent-id" />
                      <button
                        onClick={() =>
                          m.mutate(() =>
                            unwrap(
                              api.POST("/api/workflows/{workflow_id}/draft/agents/{agent_id}/duplicate", {
                                params: { path: { ...wid, agent_id: a.spec.id } },
                                body: { new_id: dupId },
                              }),
                            ),
                          )
                        }
                      >
                        Copy
                      </button>
                    </>
                  ) : (
                    <button
                      className="secondary"
                      onClick={() => {
                        setDupFrom(a.spec.id);
                        setDupId(`${a.spec.id}-copy`);
                      }}
                    >
                      Duplicate
                    </button>
                  )}
                  <button
                    className="secondary"
                    disabled={a.used_by.length > 0}
                    title={a.used_by.length ? `Used by ${a.used_by.join(", ")} — assign another agent first` : "Delete"}
                    onClick={() =>
                      m.mutate(() =>
                        unwrap(api.DELETE("/api/workflows/{workflow_id}/draft/agents/{agent_id}", {
                            params: { path: { ...wid, agent_id: a.spec.id } },
                          })),
                      )
                    }
                  >
                    Delete
                  </button>
                </>
              }
            />
          ))}
        </div>
      </section>
      )}

      {tab === "docs" && (
      <section className="card">
        <div className="row spread">
          <h3>Reference documents</h3>
          <button onClick={() => setEditing({ kind: "doc" })}>New document</button>
        </div>
        <p className="muted small">
          Team standards and conventions. Attach them to agents in the agent editor; max {catalog.data.max_doc_chars} characters
          each.
        </p>
        {editing?.kind === "doc" && (
          <DocEditor
            key={editing.doc?.id ?? "new"}
            initial={editing.doc}
            saving={m.isPending}
            onCancel={() => setEditing(null)}
            onSave={(doc) =>
              m.mutate(() =>
                unwrap(api.PUT("/api/workflows/{workflow_id}/draft/docs/{doc_id}", {
                    params: { path: { ...wid, doc_id: doc.id } },
                    body: doc,
                  })),
              )
            }
          />
        )}
        {d.docs.map((doc) => {
          const users = d.agents.filter((a) => (a.spec.context_docs ?? []).includes(doc.id)).map((a) => a.spec.id);
          return (
            <div key={doc.id} className="row spread doc">
              <span>
                <strong>{doc.title}</strong> <span className="muted small">({doc.id}) · used by {users.join(", ") || "none"}</span>
              </span>
              <span className="row">
                <button className="secondary" onClick={() => setEditing({ kind: "doc", doc })}>
                  Edit
                </button>
                <button
                  className="secondary"
                  disabled={users.length > 0}
                  onClick={() =>
                    m.mutate(() => unwrap(api.DELETE("/api/workflows/{workflow_id}/draft/docs/{doc_id}", {
                      params: { path: { ...wid, doc_id: doc.id } },
                    })))
                  }
                >
                  Delete
                </button>
              </span>
            </div>
          );
        })}
      </section>
      )}
    </div>
  );
}

function DocEditor({
  initial,
  saving,
  onSave,
  onCancel,
}: {
  initial?: RefDoc;
  saving: boolean;
  onSave: (d: RefDoc) => void;
  onCancel: () => void;
}) {
  const [d, setD] = useState<RefDoc>(initial ?? { id: "", title: "", content: "" });
  return (
    <form
      className="panel editor"
      onSubmit={(e) => {
        e.preventDefault();
        onSave(d);
      }}
    >
      <div className="grid2">
        <label>
          Id
          <input value={d.id} disabled={!!initial} onChange={(e) => setD({ ...d, id: e.target.value })} pattern="[a-z][a-z0-9-]{1,40}" required />
        </label>
        <label>
          Title
          <input value={d.title} onChange={(e) => setD({ ...d, title: e.target.value })} required />
        </label>
      </div>
      <label>
        Content (Markdown)
        <textarea className="mono" rows={12} value={d.content} onChange={(e) => setD({ ...d, content: e.target.value })} required />
      </label>
      <div className="row">
        <button disabled={saving}>Save to draft</button>
        <button type="button" className="secondary" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}

type EvalCaseIn = components["schemas"]["EvalCase"];

/** Evaluation gate and suite (ADR-0025): the fixed orders every new version is measured on. */
function EvalSettings({
  d,
  busy,
  setGate,
  saveCases,
}: {
  d: DraftView;
  busy: boolean;
  setGate: (g: "off" | "warn" | "block") => void;
  saveCases: (cases: EvalCaseIn[]) => void;
}) {
  const [cases, setCases] = useState<EvalCaseIn[] | null>(null);
  const shown = cases ?? d.evals ?? [];
  const edit = (i: number, patch: Partial<EvalCaseIn>) =>
    setCases(shown.map((c, j) => (j === i ? { ...c, ...patch } : c)));
  return (
    <section className="card" data-testid="eval-setting">
      <h3>Evaluation gate</h3>
      <p className="muted small">
        Measure every new version on fixed requests against the active version before it serves real ones: pass rate,
        autonomy, Level 3, requirements verified live, cost and fix loops. Each case is a full build, test and deploy.
      </p>
      <div className="flex flex-wrap gap-1 rounded-lg border bg-card p-1 w-fit" role="radiogroup" aria-label="Evaluation gate">
        {(
          [
            ["off", "Off", "publish activates at once; evaluate by hand"],
            ["warn", "Warn", "publish activates at once, then evaluates and reports"],
            ["block", "Block", "a new version stays a candidate until it shows no regression"],
          ] as const
        ).map(([value, label, hint]) => (
          <button
            key={value}
            role="radio"
            aria-checked={d.eval_gate === value}
            title={hint}
            className={`tab ${d.eval_gate === value ? "active" : ""}`}
            disabled={busy}
            onClick={() => setGate(value)}
          >
            {label}
          </button>
        ))}
      </div>
      <h4 className="mt-3">Suite ({shown.length} cases)</h4>
      <div className="grid gap-2">
        {shown.map((c, i) => (
          <div key={i} className="grid gap-1 rounded-lg border p-2">
            <div className="row">
              <input
                aria-label="Case id"
                value={c.id}
                onChange={(e) => edit(i, { id: e.target.value })}
                className="w-40 font-mono text-xs"
              />
              <input
                aria-label="Case title"
                value={c.title}
                onChange={(e) => edit(i, { title: e.target.value })}
                className="flex-1"
              />
              <button className="secondary" onClick={() => setCases(shown.filter((_, j) => j !== i))}>
                Remove
              </button>
            </div>
            <textarea
              aria-label="Case requirements"
              rows={3}
              value={c.requirements}
              onChange={(e) => edit(i, { requirements: e.target.value })}
            />
            <input
              aria-label="Answers if intake asks"
              placeholder="answer if intake asks blocking questions (optional; counts as needing help)"
              value={(c.answers ?? []).join(" | ")}
              onChange={(e) =>
                edit(i, { answers: e.target.value ? e.target.value.split("|").map((x) => x.trim()) : [] })
              }
            />
          </div>
        ))}
      </div>
      <div className="row mt-2">
        <button
          className="secondary"
          disabled={shown.length >= 8}
          onClick={() =>
            setCases([...shown, { id: `case-${shown.length + 1}`, title: "New case", requirements: "", answers: [] }])
          }
        >
          Add case
        </button>
        <button disabled={busy || cases === null} onClick={() => { saveCases(shown); setCases(null); }}>
          Save suite to draft
        </button>
        {cases !== null && <span className="muted small">unsaved suite changes</span>}
      </div>
    </section>
  );
}
