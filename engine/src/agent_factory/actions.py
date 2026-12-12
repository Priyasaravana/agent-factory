"""Shared actions (pattern borrowed from BuilderIO agent-native).

Each capability is defined ONCE. The same function, with the same validation,
is exposed as:
  * an HTTP route in the OpenAPI contract (the TypeScript UI calls it), and
  * optionally an in-process MCP tool agents can call (agent_tool=True).
Agents never click the UI; UI and agents share one action layer.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from starlette.background import BackgroundTask

from agent_factory import contract as station_contract
from agent_factory import evidence, ledger
from agent_factory import station_templates as tpl
from agent_factory.attention import pending_actions, product_actions
from agent_factory.engine.pipeline import FEEDBACK_OPEN, FactoryError, InvalidRequestError
from agent_factory.engine.workflows import WorkflowError
from agent_factory.github import Fetched, GitHubError, fetch_dir
from agent_factory.identity import current_identity, is_person
from agent_factory.models import (
    AcceptInput,
    ActivateInput,
    AddFromTemplateInput,
    AddStationInput,
    AgentCallView,
    AgentView,
    AnsweredFeedback,
    AnswersInput,
    AssessmentView,
    AssignWorkflowInput,
    AttentionItem,
    AuditDeliveryView,
    AvailabilityInput,
    AvailabilityTarget,
    BlueprintUse,
    CatalogView,
    Change,
    ChangeCallsView,
    ChangeDetail,
    ChangeEntryView,
    ChangeKind,
    ChangeOutcome,
    ChangeRiskView,
    ChangeStatus,
    CiFixView,
    CloseInput,
    ConfigView,
    CopyWorkflowInput,
    CostEstimateView,
    CostRow,
    CreateProductInput,
    DecisionInput,
    DecommissionView,
    DeliveryBinding,
    DeliveryView,
    DenialView,
    DeployStrategyInput,
    DeployStrategyView,
    DraftTemplatesView,
    DraftView,
    DuplicateAgentInput,
    EditionView,
    EntryArtifactView,
    EnvironmentView,
    EstimateView,
    EvalRun,
    EvalSuiteInput,
    Event,
    EventKind,
    EvidenceFile,
    EvidenceKeyView,
    EvidenceView,
    ExtensionView,
    FactorySettingsView,
    FeedbackFixView,
    FeedbackInput,
    FromGitHubInput,
    FromTemplateInput,
    HealthView,
    IncidentResponse,
    InstallSkillInput,
    IntegrationView,
    LaneView,
    LearningProposal,
    ModelRoutingInput,
    ModelRoutingView,
    NextIterationView,
    OnboardRepoInput,
    OperationRecord,
    OperationsView,
    OutcomesView,
    PhaseInfo,
    PreflightView,
    PresetAppliedView,
    PresetInput,
    PriceView,
    Product,
    ProductDetail,
    ProductHistory,
    ProductOverview,
    ProductOwnerInput,
    ProductSourceInput,
    ProductSpend,
    ProductTarget,
    ProvidedArtifactInfo,
    PublishInput,
    ReadinessView,
    ReadyForView,
    ReorderStationsInput,
    ReportPackView,
    RepoSourceInput,
    RepoSourcesView,
    RepoSourceView,
    RequirementView,
    RetireInput,
    ReviewFinding,
    ReviewRequirement,
    ReviewView,
    RiskDecisionInput,
    RiskFindingView,
    ScenarioView,
    SchemaApprovalInput,
    ScopePresetInfo,
    ScreenshotRun,
    ScreenshotsView,
    SettingSection,
    SkillDetail,
    SkillInfo,
    SkillSourceInput,
    SkillVersionInfo,
    SpecEditInput,
    SpecReviewInput,
    SpecView,
    StackCard,
    StartEvalInput,
    StationAgentInput,
    StationTemplateView,
    StationView,
    SwitchBackInput,
    SwitchStackInput,
    TelemetryInput,
    TelemetrySettings,
    TelemetryView,
    TemplateInfo,
    ToolReportView,
    TraceRow,
    UiCriterion,
    UiReviewView,
    UnassignWorkflowInput,
    UpdateStationInput,
    WorkflowSettingsInput,
    WorkflowSummary,
    WorkflowView,
    WorkItem,
    WorkItemDecisionInput,
)
from agent_factory.pr_loop import CiFix, FeedbackFix
from agent_factory.providers import CAPABILITIES
from agent_factory.skills import SkillError, SkillLibrary, SkillPreview, SkillRecord
from agent_factory.workflow import (
    AGENT_HANDLERS,
    CHECK_HANDLERS,
    HANDLER_INFO,
    HANDLER_REQUIREMENTS,
    MAX_DOC_CHARS,
    MAX_LEARNINGS_CHARS,
    OBSERVE_ONLY_PRESETS,
    SAFE_EXTRA_TOOLS,
    TOOL_PRESETS,
    AgentSpec,
    RefDoc,
    WorkflowDoc,
    WorkflowStation,
    WorkflowVersionInfo,
    target_of,
    workflow_warnings,
)

if TYPE_CHECKING:
    from agent_factory.app_factory import Factory


@dataclass
class ActionSpec:
    name: str
    description: str
    method: str
    path: str
    fn: Callable[..., Any]
    agent_tool: bool = False
    status_code: int = 200


REGISTRY: dict[str, ActionSpec] = {}
log = logging.getLogger("agent_factory.actions")


def action(
    name: str, description: str, method: str, path: str, *, agent_tool: bool = False, status_code: int = 200
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        REGISTRY[name] = ActionSpec(name, description, method, path, fn, agent_tool, status_code)
        return fn

    return register


# ------------------------------------------------------------------ views --
def _station_views(f: Factory, change: Change, workflow_id: str) -> list[StationView]:
    views = []
    flow = f.workflows[change.workflow_id or workflow_id].get(change.workflow_version)
    phase_of = flow.phases()
    plan = flow.plan()
    skipped = dict(plan.skipped)
    for s in flow.stations:
        attempts = change.attempts.get(s.id, 0) if change else 0
        state = "skipped" if s.id in skipped and not attempts else "pending"
        if change and state != "skipped":
            if change.current_station == s.id:
                state = {
                    "running": "running",
                    "held": "held",
                    "needs_input": "waiting",
                    "awaiting_risk_approval": "waiting",
                    "paused_limits": "waiting",
                    "interrupted": "held",
                }.get(change.status, "pending")
            elif attempts:
                last = [
                    e
                    for e in f.store.list_events(change.id)
                    if e.station == s.id and e.kind == EventKind.station_finished
                ]
                state = last[-1].data.get("outcome", "passed") if last else "passed"
        views.append(
            StationView(
                id=s.id,
                kind=s.kind,
                role=s.agent,
                handler=s.handler_for(flow.works_on) or s.resolved_handler(),
                label=s.label(),
                phase=phase_of[s.id],
                repair=s.only_on_fail,
                state=state,
                skip_reason=skipped.get(s.id) if state == "skipped" else None,
                attempts=attempts,
                tool=s.tool,
                fail_on=s.fail_on,
                check=s.check_name() or None if s.resolved_handler() == "scan" else None,
                provider=s.provider,
            )
        )
    return views


# ---------------------------------------------------------------- actions --
@action("get_health", "Factory health and readiness", "GET", "/api/health")
def get_health(f: Factory) -> HealthView:
    from agent_factory.overview import factory_status

    mode, model_auth = f.settings.factory_mode, f.settings.model_auth_configured()
    sandbox, preflight = _sandbox_state(f), _preflight_state(f)
    return HealthView(
        status="ok",
        mode=mode,
        model_auth=model_auth,
        github=_publish_token_available(f),
        active_changes=f.manager.active_count(),
        sandbox=sandbox[0],
        sandbox_detail=sandbox[1],
        preflight=preflight,
        sign_in=f.settings.auth_mode == "gateway",
        summary=factory_status(mode, model_auth, preflight, sandbox[0]),
    )


def _preflight_state(f: Factory) -> str:
    pf = f.manager.preflight
    # in-memory checks (ports, model, sandbox) are re-evaluated so the header is never stale
    views = [pf.refresh_local(v) for v in list(pf.cache.values())]
    if not views:
        return "unknown"
    rank = {"ready": 0, "degraded": 1, "failed": 2}
    return max((v.state for v in views), key=lambda s: rank.get(s, 2))


def _sandbox_state(f: Factory) -> tuple[str, list[str]]:
    sb = getattr(f, "sandbox", None)
    if sb is None:
        return "off", []
    return {"unknown": "preparing"}.get(sb.state.state, sb.state.state), list(sb.state.reasons)


@action("get_config", "Factory settings: blueprints, their workflow versions, policies, gates", "GET", "/api/config")
def get_config(f: Factory) -> ConfigView:
    p = f.cfg.policies
    return ConfigView(
        name=f.cfg.factory.name,
        mode=f.settings.factory_mode,
        workflows={w.workflow_id: w.active_version() for w in f.workflows},
        blueprints={k: v.description for k, v in f.cfg.blueprints.items() if v.target == "new"},
        stacks=_stack_cards(f),
        repo_blueprints={k: v.description for k, v in f.cfg.blueprints.items() if v.target == "repo"},
        policies={k: getattr(p, k).mode for k in ("implement", "deploy", "publish", "merge", "recover")},
        gates=[f"{g.kind} after {g.after}" for g in f.cfg.gates],
    )


@action(
    "get_outcomes",
    "Outcomes: deliveries, lead time, change failure rate, autonomy, cost per change, "
    "where the time goes and who the factory is waiting on (ADR-0019)",
    "GET",
    "/api/outcomes",
)
async def get_outcomes(f: Factory, days: Annotated[int, Query(ge=1, le=365)] = 30) -> OutcomesView:
    from agent_factory import baselines
    from agent_factory.outcomes import outcomes

    # reads every change and its timeline: off the event loop (the store is thread-safe)
    view = await asyncio.to_thread(outcomes, f.store, days)
    view.baselines = baselines.recorded(f.store)
    return view


@action("list_products", "List products, newest first (evaluation products are not listed)", "GET", "/api/products")
def list_products(f: Factory, include_archived: bool = False) -> list[Product]:
    return [o for o in f.store.list_products() if (include_archived or not o.archived_at) and not o.eval_run_id]


@action(
    "create_product",
    "Submit requirements for a new product; starts its first change",
    "POST",
    "/api/products",
    status_code=201,
)
async def create_product(f: Factory, body: CreateProductInput) -> ProductDetail:
    await _gate(f, body.blueprint, "product")
    product = f.manager.create_product(body)
    product.created_by, product.created_by_uid = current_identity().user, current_identity().uid or None
    f.store.save_product(product)
    f.manager.start_change(product)
    return get_product(f, product.id)


@action(
    "onboard_repo",
    "Onboard an existing repository (https URL, reached through a repository source) and start its "
    "read-only assessment (ADR-0031, ADR-0047)",
    "POST",
    "/api/repos",
    status_code=201,
)
async def onboard_repo(f: Factory, body: OnboardRepoInput) -> ProductDetail:
    await _gate(f, f.cfg.existing_repos.blueprint, "product")
    product = f.manager.onboard_repo(body)
    product.created_by, product.created_by_uid = current_identity().user, current_identity().uid or None
    f.store.save_product(product)
    f.manager.start_change(product)
    return get_product(f, product.id)


# ------------------------------------------------------- repository sources --
def _source_view(f: Factory, src: Any, admin: bool) -> RepoSourceView:
    """Members see what onboarding needs; admins also the references and whether each resolves."""
    srcs = f.manager.sources
    view = RepoSourceView(
        id=src.id,
        title=src.title,
        provider=src.provider,
        host=src.host,
        owners=list(src.owners),
        access=src.access,
        origin=src.origin,
        products=len(srcs.products_using(src.id)),
    )
    if admin:
        view.api_url = src.api_url
        view.token_ref = src.token_ref
        view.token_ready = srcs.ready(src.token_ref)
        view.webhook_secret_ref = src.webhook_secret_ref
        view.webhook_ready = srcs.ready(src.webhook_secret_ref)
        view.created_by = src.created_by
        view.history = [h.model_dump(mode="json") for h in srcs.history(src.id, 50)]
    return view


def _sources_error(exc: Exception) -> FactoryError:
    msg = str(exc)
    return FactoryError(msg) if "not found" in msg else InvalidRequestError(msg)


# ------------------------------------------------------------ model routing --
def _routing_view(f: Factory) -> ModelRoutingView:
    from agent_factory import model_routing as mr
    from agent_factory.workflow import JUDGMENT_HANDLERS

    r = mr.effective(f.cfg.model_routing, mr.parse_override(f.store.get_meta(mr.META_KEY)))
    gw = f.cfg.model_gateway
    data = r.as_data()
    return ModelRoutingView(
        **{k: data[k] for k in ("enabled", "failover", "max_failovers", "chains", "stations", "second_opinion")},
        source=r.source,  # type: ignore[arg-type]
        updated_by=r.updated_by,
        updated_at=r.updated_at,
        tiers={t: f.cfg.models.resolve(t) for t in mr.TIERS},
        effective={t: mr.chain_for(r, f.cfg.models, "", t) for t in mr.TIERS},
        pinned={s: mr.chain_for(r, f.cfg.models, s, "default") for s in r.stations},
        gateway=gw.provider,
        editable=current_identity().is_admin,
        problems=mr.errors(r, f.cfg.models, gw.provider, gw.allowed_models, JUDGMENT_HANDLERS),
    )


def _proposed_routing(f: Factory, body: ModelRoutingInput) -> tuple[dict[str, Any], dict[str, Any]]:
    """The stored override with `body` on top (a field left out keeps its value), and the change."""
    from agent_factory import model_routing as mr

    current = mr.parse_override(f.store.get_meta(mr.META_KEY)) or {}
    change = body.model_dump(exclude_none=True, exclude={"reset"})
    if "second_opinion" in change:
        change["second_opinion"] = {**(current.get("second_opinion") or {}), **change["second_opinion"]}
    return {**current, **change}, change


def _cost_estimate(f: Factory, override: dict[str, Any] | None) -> CostEstimateView:
    """ADR-0060: the recent new products' tokens, re-priced on the models `override` would use."""
    from agent_factory import model_routing as mr
    from agent_factory import overview, pricing
    from agent_factory.outcomes import gather_deliveries

    routing = mr.effective(f.cfg.model_routing, override)
    prices = pricing.book_from(f.cfg.model_prices, f.store.get_meta(pricing.GATEWAY_META))
    in_play = [m for t in mr.TIERS for m in mr.chain_for(routing, f.cfg.models, "", t)]
    in_play += [m for s in routing.stations for m in mr.chain_for(routing, f.cfg.models, s, "default")]
    if routing.enabled and routing.second_opinion:
        in_play += list(routing.second_opinion_models)
    price_views = []
    for m in dict.fromkeys(in_play):
        p = pricing.lookup(prices, m)
        price_views.append(PriceView(**p.as_data(m)) if p else PriceView(model=m, priced=False))

    facts = gather_deliveries(f.store, 90)
    delivered = [c for c, _ in overview.delivered_new(facts)]
    calls = []
    for change in delivered:
        for e in f.store.list_events(change.id):
            summary = (e.data or {}).get("agent_call")
            if not isinstance(summary, dict) or not summary.get("usage"):
                continue
            tier = summary.get("tier") or pricing.tier_of(str(summary.get("model", "")), f.cfg.models)
            calls.append(pricing.CallRecord(change.id, str(summary.get("station", "")), str(tier), summary["usage"]))
    mode = f.settings.factory_mode
    if not calls:
        text = (
            "No token usage recorded from delivered new products yet: the estimate appears after the first "
            "delivery in live mode. The prices above are what each model would cost."
        )
        return CostEstimateView(mode=mode, deliveries=len(delivered), prices=price_views, text=text)
    est = pricing.estimate(calls, routing, f.cfg.models, prices, len(delivered))
    recorded = pricing.recorded_mean([c.cost_usd for c in delivered])
    usd = est["usd"]
    n = len(delivered)
    text = f"About ${usd:,.2f} per new product with these models, from the tokens "
    text += "of the last new product" if n == 1 else f"of the last {n} new products"
    if recorded is not None:
        text += f" ({'it' if n == 1 else 'they'} cost ${recorded:,.2f}{'' if n == 1 else ' each'} as recorded)"
    text += ". Other vendors count tokens a little differently, so treat a cross-vendor figure as ±20%."
    if est["unpriced"]:
        text += f" Incomplete: no price for {', '.join(est['unpriced'])} (add it under model_prices)."
    return CostEstimateView(
        mode=mode,
        deliveries=n,
        prices=price_views,
        usd=usd,
        recorded_usd=recorded,
        complete=est["complete"],
        unpriced=est["unpriced"],
        stations=[CostRow(**r) for r in est["stations"]],
        text=text,
    )


@action(
    "get_cost_estimate",
    "What a new product costs with the models in force (ADR-0060): recent new products' tokens per "
    "station, priced by model and vendor from the price book (config, gateway, shipped list prices)",
    "GET",
    "/api/cost-estimate",
)
async def get_cost_estimate(f: Factory) -> CostEstimateView:
    from agent_factory import model_routing as mr

    override = mr.parse_override(f.store.get_meta(mr.META_KEY))
    return await asyncio.to_thread(_cost_estimate, f, override)


@action(
    "estimate_costs",
    "What a new product would cost with proposed model routing (ADR-0060), before saving it: nothing "
    "is changed. The body is the same as a model routing change",
    "POST",
    "/api/cost-estimate",
)
async def estimate_costs(f: Factory, body: ModelRoutingInput) -> CostEstimateView:
    from agent_factory import model_routing as mr

    override = None if body.reset else _proposed_routing(f, body)[0]
    try:
        mr.effective(f.cfg.model_routing, override)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError(f"model routing: {exc}") from exc
    return await asyncio.to_thread(_cost_estimate, f, override)


@action(
    "get_model_routing",
    "Model routing (ADR-0059): the master switch, failover chains per tier, station pins and second "
    "opinions, as configured and as changed by an admin, with the chain each tier uses now",
    "GET",
    "/api/model-routing",
)
def get_model_routing(f: Factory) -> ModelRoutingView:
    return _routing_view(f)


@action(
    "set_model_routing",
    "Change model routing at runtime (admin): turn it on or off, failover, chains, station pins, second "
    "opinions; refused when the result could not run (e.g. a non-Claude model without the gateway). "
    "Applies from the next agent call; `reset` goes back to the config",
    "PUT",
    "/api/model-routing",
)
def set_model_routing(f: Factory, body: ModelRoutingInput) -> ModelRoutingView:
    from agent_factory import model_routing as mr
    from agent_factory.workflow import JUDGMENT_HANDLERS

    who = current_identity()
    if body.reset:
        f.store.set_meta(mr.META_KEY, "")
        log.info("model routing reset to the config by %s", who.user)
        return _routing_view(f)
    proposed, change = _proposed_routing(f, body)
    proposed |= {
        "updated_by": who.user,
        "updated_by_uid": who.uid,
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    gw = f.cfg.model_gateway
    try:
        routing = mr.effective(f.cfg.model_routing, proposed)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError(f"model routing: {exc}") from exc
    if problems := mr.errors(routing, f.cfg.models, gw.provider, gw.allowed_models, JUDGMENT_HANDLERS):
        raise InvalidRequestError("model routing can't run: " + "; ".join(problems))
    f.store.set_meta(mr.META_KEY, json.dumps(proposed))
    log.info("model routing changed by %s: %s", who.user, sorted(change))
    return _routing_view(f)


@action(
    "list_repo_sources",
    "Repository sources: how the factory reaches team repos on each host and org (ADR-0047). "
    "Admins also see each secret reference and whether it resolves (never a value)",
    "GET",
    "/api/repo-sources",
)
async def list_repo_sources(f: Factory) -> RepoSourcesView:
    admin = current_identity().is_admin
    er = f.cfg.existing_repos
    # resolving a reference may reach a secret manager: off the event loop
    views = await asyncio.to_thread(lambda: [_source_view(f, s, admin) for s in f.manager.sources.all()])
    return RepoSourcesView(
        sources=views,
        allowed_hosts=list(er.allowed_hosts),
        token_refs=list(er.source_token_refs) if admin else [],
        editable=admin,
        audit=[h.model_dump(mode="json") for h in f.manager.sources.history(limit=100)] if admin else [],
    )


@action(
    "create_repo_source",
    "Add a repository source (admin): a host, the orgs or users it covers, read or write, and references "
    "to its token and webhook secret, within what the config allows (ADR-0047)",
    "POST",
    "/api/repo-sources",
    status_code=201,
)
def create_repo_source(f: Factory, body: RepoSourceInput) -> RepoSourceView:
    from agent_factory.repo_sources import SourceError

    try:
        src = f.manager.sources.create(body, current_identity().user)
    except SourceError as exc:
        raise _sources_error(exc) from exc
    return _source_view(f, src, True)


@action(
    "update_repo_source",
    "Change an admin-made repository source (admin); refused when it would stop covering a product that uses it",
    "PUT",
    "/api/repo-sources/{source_id}",
)
def update_repo_source(f: Factory, source_id: str, body: RepoSourceInput) -> RepoSourceView:
    from agent_factory.repo_sources import SourceError

    try:
        src = f.manager.sources.update(source_id, body, current_identity().user)
    except SourceError as exc:
        raise _sources_error(exc) from exc
    return _source_view(f, src, True)


@action(
    "delete_repo_source",
    "Delete an admin-made repository source (admin); refused while a live product uses it",
    "DELETE",
    "/api/repo-sources/{source_id}",
)
def delete_repo_source(f: Factory, source_id: str) -> RepoSourcesView:
    from agent_factory.repo_sources import SourceError

    try:
        f.manager.sources.delete(source_id, current_identity().user)
    except SourceError as exc:
        raise _sources_error(exc) from exc
    er = f.cfg.existing_repos
    return RepoSourcesView(
        sources=[_source_view(f, s, True) for s in f.manager.sources.all()],
        allowed_hosts=list(er.allowed_hosts),
        token_refs=list(er.source_token_refs),
        editable=True,
        audit=[h.model_dump(mode="json") for h in f.manager.sources.history(limit=100)],
    )


@action(
    "set_product_repo_source",
    "Move a team repo to another repository source that covers it (admin; ADR-0047): its next clone, "
    "push and pull request reading use that source's token",
    "POST",
    "/api/products/{product_id}/repo-source",
)
def set_product_repo_source(f: Factory, product_id: str, body: ProductSourceInput) -> ProductDetail:
    from agent_factory.repo_sources import SourceError

    product = f.store.get_product(product_id)
    if product is None or product.target != ProductTarget.repo:
        raise FactoryError("product not found (or not a team repo)")
    if any(f.manager.is_active(c.id) for c in f.store.list_changes(product_id)):
        raise FactoryError("a change on this repo is running: move it once it stops")
    before = product.repo_source
    try:
        src = f.manager.sources.move(product, body.source, current_identity().user)
    except SourceError as exc:
        raise _sources_error(exc) from exc
    if product.latest_change_id and before != src.id:
        f.store.add_event(
            product.latest_change_id,
            EventKind.decision,
            f"repository source moved from '{before or 'none'}' to '{src.id}' by {current_identity().user}",
            data={"repo_source": {"from": before, "to": src.id, "by": current_identity().user}},
        )
    return get_product(f, product_id)


@action(
    "get_change_assessment",
    "An existing repo's assessment: stack, readiness signals, findings, risks, test gaps, "
    "recommended changes and a proposed AGENTS.md (ADR-0031)",
    "GET",
    "/api/changes/{change_id}/assessment",
)
def get_change_assessment(f: Factory, change_id: str) -> AssessmentView:
    import json

    from agent_factory import assess

    if not f.store.get_change(change_id):
        raise FactoryError("change not found")
    folder = f.manager.ws.data_dir / "artifacts" / change_id
    file = folder / "assessment.json"
    if not file.is_file():
        raise FactoryError("assessment not found: the report station has not run for this change")
    d = json.loads(file.read_text())
    card = d.get("readiness", {})
    md = folder / "assessment.md"
    return AssessmentView(
        change_id=change_id,
        repo=d.get("repo", {}),
        stack=d.get("stack", {}),
        stack_summary=d.get("stack_summary", ""),
        level=card.get("level", 0),
        points=card.get("points", 0),
        max_points=card.get("max_points", 0),
        signals=card.get("signals", []),
        pillars=card.get("pillars", []),
        findings=assess.group_findings(d.get("findings", [])),
        summary=d.get("summary", ""),
        risks=d.get("risks", []),
        test_gaps=d.get("test_gaps", []),
        recommendations=d.get("recommendations", []),
        assessor_recommendations=d.get("assessor_recommendations", d.get("recommendations", [])),
        issues=d.get("issues", []),
        issue_counts=d.get("issue_counts", {}),
        coverage=d.get("coverage", {}),
        dropped=d.get("dropped", []),
        agents_md=d.get("agents_md", ""),
        markdown=md.read_text() if md.is_file() else "",
        assessed_at=d.get("assessed_at", ""),
        stack_packs=d.get("stack_packs", []),
        pack_signals=d.get("pack_signals", []),
    )


@action(
    "get_change_tools",
    "The change's scan reports (ADR-0034/0035): each scan station's provider, normalised findings and verdict, "
    "in run order",
    "GET",
    "/api/changes/{change_id}/tools",
)
def get_change_tools(f: Factory, change_id: str) -> list[ToolReportView]:
    import json

    if not f.store.get_change(change_id):
        raise FactoryError("change not found")
    folder = f.manager.ws.data_dir / "artifacts" / change_id / "tools"
    if not folder.is_dir():
        return []
    reports = []
    for p in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            reports.append(ToolReportView.model_validate(json.loads(p.read_text())))
        except (OSError, ValueError):
            continue
    return reports


@action("get_product", "Product with its changes and feedback", "GET", "/api/products/{product_id}")
def get_product(f: Factory, product_id: str) -> ProductDetail:
    product = f.store.get_product(product_id)
    if not product:
        raise FactoryError("product not found")
    changes = f.store.list_changes(product_id)
    return ProductDetail(
        product=product, changes=changes, feedback=f.store.list_feedback(product_id), spend=_product_spend(f, changes)
    )


def _product_spend(f: Factory, changes: list[Change]) -> ProductSpend:
    from agent_factory import spend

    columns: dict[str, dict[str, str]] = {}
    for c in changes:
        try:
            columns[c.id] = f.workflows[c.workflow_id or ""].get(c.workflow_version).columns()
        except (WorkflowError, KeyError):
            columns[c.id] = {}  # a lane version no longer installed: its stations show under Other
    calls = [
        (cid, str(v.get("station", "")), float(v.get("cost_usd") or 0.0))
        for cid, _, v in f.store.events_with_key([c.id for c in changes], "agent_call")
        if isinstance(v, dict)
    ]
    return ProductSpend.model_validate(spend.product_spend(calls, columns, {c.id: c.cost_usd for c in changes}))


@action(
    "get_change_entry",
    "What a change of this kind must bring from your own tools (the lane's provided entry artifacts)",
    "GET",
    "/api/products/{product_id}/entry",
)
def get_change_entry(f: Factory, product_id: str, kind: str | None = None) -> ChangeEntryView:
    from agent_factory.engine.handoff import ENGINE_ENTRY
    from agent_factory.engine.pipeline import TARGET_KINDS

    product = f.store.get_product(product_id)
    if not product:
        raise FactoryError("product not found")
    first, later = TARGET_KINDS[product.target]
    kind = kind or (later[0] if f.store.list_changes(product_id) else first)
    wid = f.manager.lane_for(product, kind)
    flow = f.workflows[wid].get()
    takes = [
        ProvidedArtifactInfo(key=r.key, ref=str(r), title=tpl.artifact_title(r.key), example=tpl.example_manifest(r))
        for r in flow.entry_refs()
        if r.key not in ENGINE_ENTRY
    ]
    return ChangeEntryView(workflow_id=wid, kind=kind, takes=takes)


@action(
    "submit_feedback",
    "Ask for a change to a delivered product (feature, bug or upkeep); starts the next iteration. "
    "Without a kind, the engine picks it from the work items: any feature makes a feature, fixes alone upkeep",
    "POST",
    "/api/products/{product_id}/feedback",
    status_code=201,
)
async def submit_feedback(f: Factory, product_id: str, body: FeedbackInput) -> Change:
    _may_steer(f, product_id)
    product = f.store.get_product(product_id)
    if product:
        await _gate(f, product.blueprint, "change")
    return f.manager.feedback(product_id, body.text, body.kind, body.items, body.provided)


# ------------------------------------------------------ product work ledger --
@action(
    "list_work_items",
    "The product's work ledger (ADR-0040): every issue, risk, test gap, recommendation and coverage gap "
    "found across its iterations, with its status and history",
    "GET",
    "/api/products/{product_id}/work-items",
)
def list_work_items(f: Factory, product_id: str) -> list[WorkItem]:
    from agent_factory import ledger

    if not f.store.get_product(product_id):
        raise FactoryError("product not found")
    return sorted(f.store.list_work_items(product_id), key=ledger.sort_key)


@action(
    "next_iteration",
    "What a delivered product's next iteration can address: suggested features, deferred quality work, "
    "security fixes with a released fix and serious UI defects (open work items, best first), and whether "
    "it can start now",
    "GET",
    "/api/products/{product_id}/next-iteration",
)
def next_iteration(f: Factory, product_id: str) -> NextIterationView:
    from agent_factory import ledger

    product = f.store.get_product(product_id)
    if not product:
        raise FactoryError("product not found")
    latest = f.store.get_change(product.latest_change_id) if product.latest_change_id else None
    groups = ledger.next_iteration(f.store.list_work_items(product_id))
    if latest is None:
        return NextIterationView(
            features=groups["features"],
            quality=groups["quality"],
            security=groups["security"],
            ui=groups["ui"],
            incidents=groups["incidents"],
            upkeep=groups["upkeep"],
            can_start=True,
        )
    asked = (latest.change_request or "").strip().split("\n", 1)[0][:300]
    return NextIterationView(
        features=groups["features"],
        quality=groups["quality"],
        security=groups["security"],
        ui=groups["ui"],
        incidents=groups["incidents"],
        upkeep=groups["upkeep"],
        can_start=latest.status in FEEDBACK_OPEN,
        latest_change_id=latest.id,
        latest_status=latest.status,
        latest_iteration=latest.iteration,
        latest_kind=latest.kind,
        latest_request=asked or None,
        latest_outcome=latest.outcome,
        runs_on=_runs_on(f, product),
    )


def _runs_on(f: Factory, product: Product, kind: str = "feature") -> LaneView | None:
    """UX-24: the lane a feature change to this product runs on now, and its active version. The card
    says it before Start, so a person sees an out-of-date or unexpected lane before it runs."""
    try:
        lane = f.manager.lane_for(product, kind)
        svc = f.workflows[lane]
        doc = svc.get()
    except (FactoryError, KeyError, ValueError, LookupError):
        return None
    return LaneView(
        workflow_id=lane,
        name=doc.name,
        version=svc.active_version(),
        factory_default=f.workflows.is_factory(lane),
        kind=kind,
    )


def _strategy_view(f: Factory, product: Product) -> DeployStrategyView:
    from agent_factory import blue_green

    pack = f.cfg.blueprints[product.blueprint].pack_binding if product.blueprint in f.cfg.blueprints else None
    default = pack.deploy_strategy if pack else blue_green.IN_PLACE
    options = list(pack.deploy_strategies) if pack else [blue_green.IN_PLACE]
    strategy, by = blue_green.chosen(product.deploy_strategy, default)
    rel = product.release
    live = rel.color if rel else None
    # the kept colour: blue/green, and another release of this product is behind the live one (the
    # release before a promote, or the one switched away from); the first release has none
    others = (
        [
            c
            for c in sorted(f.store.list_changes(product.id), key=lambda c: c.iteration, reverse=True)
            if c.id != rel.change_id and c.deployed is not None
        ]
        if rel and live and strategy == blue_green.BLUE_GREEN
        else []
    )
    kept = blue_green.other(live) if live and others else None
    hit = next((c for c in others if c.deployed and c.deployed.color == kept), None) or (
        next((c for c in others if rel and c.iteration < rel.iteration), None)
    )
    kept_iteration = hit.iteration if kept and hit else None
    kept_url = None
    if kept:
        deploy_p = f.manager.providers.for_blueprint(product.blueprint).deploy
        try:
            kept_url = deploy_p._origin(f"{blue_green.preview_release(product.slug)}.{deploy_p.domain}")  # type: ignore[attr-defined]
        except AttributeError:
            kept_url = None
    busy = f.manager.busy(product.id) or any(
        f.manager.is_active(c.id) and c.status not in FEEDBACK_OPEN for c in f.store.list_changes(product.id)
    )
    note = (
        "Each new version is tested on the colour users don't reach, then users are switched to it; the other "
        "colour keeps running until the next version, so switching back is instant. Both colours share the "
        "database, and production runs two copies of the app."
        if strategy == blue_green.BLUE_GREEN
        else "Each new version replaces the running one, rolling; a failure is rolled back to the last healthy release."
    )
    return DeployStrategyView.model_validate(
        {"strategy": strategy, "chosen_by": by, "pack_default": default, "options": options,
         "live_color": live, "kept_color": kept, "note": note,
         "live_url": product.app_url, "kept_url": kept_url,
         "live_iteration": rel.iteration if rel else None, "kept_iteration": kept_iteration,
         "can_switch_back": bool(kept) and not busy and not product.archived_at}
    )  # fmt: skip


@action(
    "get_deploy_strategy",
    "How a product's new versions reach its users: in place or blue/green, who chose it, and on blue/green "
    "which colour serves (ADR-0046)",
    "GET",
    "/api/products/{product_id}/deploy-strategy",
)
def get_deploy_strategy(f: Factory, product_id: str) -> DeployStrategyView:
    product = f.store.get_product(product_id)
    if not product:
        raise FactoryError("product not found")
    return _strategy_view(f, product)


@action(
    "switch_back",
    "Switch users back to the kept colour of a blue/green product (the version that served before the last "
    "release), checked read-only on production; a failed check switches them back again",
    "POST",
    "/api/products/{product_id}/switch-back",
)
async def switch_back(f: Factory, product_id: str, body: SwitchBackInput) -> DeployStrategyView:
    _may_steer(f, product_id)
    product = await f.manager.switch_back(product_id, current_identity().user or "anonymous", body.reason)
    return _strategy_view(f, product)


@action(
    "set_deploy_strategy",
    "Choose how a product's new versions reach its users: in-place or blue-green (one its stack pack supports); "
    "none goes back to the pack's default. Takes effect at the next promotion (ADR-0046)",
    "POST",
    "/api/products/{product_id}/deploy-strategy",
)
def set_deploy_strategy(f: Factory, product_id: str, body: DeployStrategyInput) -> DeployStrategyView:
    _may_steer(f, product_id)
    product = f.store.get_product(product_id)
    if not product:
        raise FactoryError("product not found")
    if body.strategy is not None and body.strategy not in _strategy_view(f, product).options:
        raise InvalidRequestError(f"{product.title}'s stack pack doesn't support {body.strategy}")
    product.deploy_strategy = body.strategy
    f.store.save_product(product)
    return _strategy_view(f, product)


def _ready_for_view(f: Factory, product: Product) -> ReadyForView:
    import json

    from agent_factory import ready_for

    owner = ready_for.owner_of(product)
    delivered = sorted(
        (
            c
            for c in f.store.list_changes(product.id)
            if c.status == ChangeStatus.awaiting_feedback and c.kind != ChangeKind.assess
        ),
        key=lambda c: c.created_at,
    )
    if product.target == ProductTarget.repo or product.eval_run_id:
        return ReadyForView(tier="none", owner=owner, owner_set=bool(product.owner))
    if not delivered:
        r = ready_for.assess(ready_for.Inputs(delivered=False, level=None, trace=None, owner=owner, rollback=None))
        return ReadyForView(**r.as_data(), owner=owner, owner_set=bool(product.owner))
    last = delivered[-1]
    bp = f.cfg.blueprints.get(product.blueprint)
    running = ready_for.production(f.store, product, bp.operate if bp else None, f.cfg.operate)
    r = ready_for.assess(
        ready_for.gather(f.store, f.manager.ws.data_dir, product, last, delivered=True, running=running)
    )
    try:
        moved = json.loads((f.manager.ws.data_dir / "artifacts" / last.id / "ready-for.json").read_text()).get("moved")
    except (OSError, ValueError, AttributeError):
        moved = None
    return ReadyForView(
        **r.as_data(),
        owner=owner,
        owner_set=bool(product.owner),
        change_id=last.id,
        iteration=last.iteration,
        moved=moved if isinstance(moved, dict) else None,
    )


@action(
    "get_ready_for",
    "What a product is ready for (demo, pilot or production), worked out from its latest delivery's evidence, "
    "and what the next tier still needs",
    "GET",
    "/api/products/{product_id}/ready-for",
)
def get_ready_for(f: Factory, product_id: str) -> ReadyForView:
    product = f.store.get_product(product_id)
    if not product:
        raise FactoryError("product not found")
    return _ready_for_view(f, product)


@action(
    "set_product_owner",
    "Name a product's owner (admin): the person accountable for its incidents, upkeep and retirement; "
    "a pilot needs one",
    "POST",
    "/api/products/{product_id}/owner",
)
def set_product_owner(f: Factory, product_id: str, body: ProductOwnerInput) -> ReadyForView:
    product = f.store.get_product(product_id)
    if not product:
        raise FactoryError("product not found")
    name = " ".join(body.owner.split())
    if not name:
        raise InvalidRequestError("name the owner")
    before = product.owner or product.created_by
    product.owner = name
    f.store.save_product(product)
    f.store.add_operation(
        OperationRecord(
            id=uuid.uuid4().hex[:12],
            product_id=product.id,
            kind="owner",
            at=datetime.now(UTC),
            ok=True,
            summary=f"owner named: {name}" + (f" (was {before})" if before and before != name else ""),
            by=current_identity().user,
        )  # fmt: skip
    )
    if product.latest_change_id:
        f.store.add_event(
            product.latest_change_id,
            EventKind.decision,
            f"owner named: {name} (by {current_identity().user})",
            data={"owner": {"name": name, "by": current_identity().user}},
        )
    return _ready_for_view(f, product)


# ------------------------------------------------- run and maintain (J4) --
def _live_product(f: Factory, product_id: str) -> Product:
    product = f.store.get_product(product_id)
    if not product:
        raise FactoryError("product not found")
    return product


async def _operate(f: Factory, product_id: str, what: str) -> OperationRecord:
    from agent_factory.engine.operations import OperateError

    product = _live_product(f, product_id)
    ops, by = f.manager.operations, current_identity().user
    try:
        if what == "backup":
            return await ops.backup(product, by)
        if what == "restore":
            return await ops.restore_drill(product, by)
        return await ops.upkeep(product, by)
    except OperateError as exc:
        raise InvalidRequestError(str(exc)) from exc


@action(
    "get_operations",
    "Run and maintain (J4): the product's owner, availability against its target, open incidents, "
    "backups and the last restore drill, upkeep, and what the factory did for it",
    "GET",
    "/api/products/{product_id}/operations",
)
def get_operations(f: Factory, product_id: str) -> OperationsView:
    return f.manager.operations.view(_live_product(f, product_id))


@action(
    "set_availability_target",
    "Tighten the product's availability target (it may not go below its stack's default)",
    "POST",
    "/api/products/{product_id}/availability",
)
def set_availability_target(f: Factory, product_id: str, body: AvailabilityInput) -> OperationsView:
    from agent_factory import operate

    _may_steer(f, product_id)
    product = _live_product(f, product_id)
    bp = f.cfg.blueprints.get(product.blueprint)
    if bp is None or bp.operate is None:
        raise InvalidRequestError("this product's blueprint names no stack pack, so it has no target to tighten")
    a = bp.operate.availability
    default = operate.Target(a.success, a.window_minutes, a.min_samples, a.max_error_rate)
    _, problems = operate.tighten(default, body.success, body.max_error_rate)
    if problems:
        raise InvalidRequestError("; ".join(problems))
    by = current_identity().user
    product.availability = AvailabilityTarget(
        success=body.success, max_error_rate=body.max_error_rate, set_by=by, at=datetime.now(UTC)
    )
    f.store.save_product(product)
    if product.latest_change_id:
        f.store.add_event(
            product.latest_change_id,
            EventKind.decision,
            f"availability target set to {body.success:.2%} of health checks (by {by})",
            station="operate",
            data={"availability_target": product.availability.model_dump(mode="json")},
        )
    return f.manager.operations.view(product)


@action(
    "check_health",
    "Read the live product's health now and judge it against its target: a breach opens an incident, "
    "a window within target closes it (the Operate watch does this on a schedule)",
    "POST",
    "/api/products/{product_id}/health-check",
)
async def check_health(f: Factory, product_id: str) -> OperationsView:
    _may_steer(f, product_id)
    product = _live_product(f, product_id)
    ops = f.manager.operations
    if (why := ops.why_not(product)) is not None:
        raise InvalidRequestError(why)
    await ops.watch(product)
    return ops.view(f.store.get_product(product_id) or product)


@action(
    "respond_to_incident",
    "Restore service now: start the step incident response proposes for the product's open incident (re-apply "
    "the recorded release or restart the app), with the same checks and limits as the factory's own; it runs "
    "in the background and the returned view says `responding` until it ends",
    "POST",
    "/api/products/{product_id}/respond",
)
async def respond_to_incident(f: Factory, product_id: str) -> OperationsView:
    from agent_factory.engine.operations import OperateError

    _may_steer(f, product_id)
    product = _live_product(f, product_id)
    ops = f.manager.operations
    try:
        ops.start_respond(product, current_identity().user)
    except OperateError as exc:
        raise InvalidRequestError(str(exc)) from exc
    return ops.view(f.store.get_product(product_id) or product)


@action(
    "backup_product",
    "Back the product's data up now, with its stack's backup command",
    "POST",
    "/api/products/{product_id}/backup",
)
async def backup_product(f: Factory, product_id: str) -> OperationRecord:
    _may_steer(f, product_id)
    return await _operate(f, product_id, "backup")


@action(
    "run_restore_drill",
    "Prove the newest backup: restore it away from production and compare the data with the backup's fingerprint",
    "POST",
    "/api/products/{product_id}/restore-drill",
)
async def run_restore_drill(f: Factory, product_id: str) -> OperationRecord:
    _may_steer(f, product_id)
    return await _operate(f, product_id, "restore")


@action(
    "check_upkeep",
    "Check the live product for what has aged: scan its image again and compare its dependencies with "
    "their newest releases; findings go to the work ledger",
    "POST",
    "/api/products/{product_id}/upkeep",
)
async def check_upkeep(f: Factory, product_id: str) -> OperationRecord:
    _may_steer(f, product_id)
    return await _operate(f, product_id, "upkeep")


# ------------------------------------------------------ end of life (J5) --
@action(
    "retire_product",
    "Retire a product (it can't be undone): nothing new starts, its data is exported one last time, its "
    "app is removed, its repository archived and a decommission record sealed; a retirement that "
    "stopped continues where it stopped",
    "POST",
    "/api/products/{product_id}/retire",
)
async def retire_product(f: Factory, product_id: str, body: RetireInput) -> Product:
    _may_steer(f, product_id)
    return await f.manager.retirer.retire(
        product_id, current_identity().user, body.reason, body.confirm, body.without_export
    )


@action(
    "get_product_history",
    "The product's full history, from its first request to its decommission: changes with their sealed "
    "evidence, incidents, upkeep, backups, restore drills and its retirement",
    "GET",
    "/api/products/{product_id}/history",
)
def get_product_history(f: Factory, product_id: str) -> ProductHistory:
    return f.manager.retirer.history(_live_product(f, product_id))


@action(
    "get_product_overview",
    "The product page's three answers: is it healthy (the app and its telemetry apart), what changed (the "
    "release and incident timeline, newest first), and the one thing to do next",
    "GET",
    "/api/products/{product_id}/overview",
)
def get_product_overview(f: Factory, product_id: str) -> ProductOverview:
    from agent_factory import overview, timeline

    product = f.store.get_product(product_id)
    if product is None or not overview.scope_ok(product):
        raise FactoryError("product not found")
    changes = f.store.list_changes(product_id)
    ids = [c.id for c in changes]
    version_of = {c.id: c.iteration for c in changes}
    seals: dict[str, str] = {}
    for c in changes:
        seal = evidence.latest_seal(f.store, c.id)
        if seal and seal.get("sha256"):
            seals[c.id] = str(seal["sha256"])
    ops = None
    responses: list[IncidentResponse] = []
    if product.target != ProductTarget.repo and not product.archived_at:
        ops = f.manager.operations.view(product)
        responses = ops.responses
    entries = timeline.of_product(
        f.store.events_with_key(ids, "release"),
        f.store.events_with_key(ids, "rollback"),
        f.store.list_operations(product.id, None, 500),
        version_of,
        seals,
    )
    first, rest = overview.primary(list_attention(f, product_id, include_optional=True))
    health = overview.health(product, ops, responses, version_of)
    return ProductOverview(
        product_id=product.id,
        status=overview.status_line(product, overview.newest(changes), confirmed_live=health.confirmed_live),
        health=health,
        next=first,
        more=rest,
        timeline=entries,
    )


@action(
    "get_estimate",
    "What a new product usually takes, from this factory's own recent deliveries (never a guess)",
    "GET",
    "/api/estimate",
)
async def get_estimate(f: Factory) -> EstimateView:
    from agent_factory import overview
    from agent_factory.outcomes import gather_deliveries

    facts = await asyncio.to_thread(gather_deliveries, f.store, 90)
    return overview.estimate(facts, f.settings.factory_mode)


@action(
    "get_decommission_record",
    "A retired product's sealed decommission record, checked again against its manifest",
    "GET",
    "/api/products/{product_id}/decommission",
)
def get_decommission_record(f: Factory, product_id: str) -> DecommissionView:
    product = _live_product(f, product_id)
    if product.retirement is None or not product.retirement.done:
        raise InvalidRequestError("this product is not retired: it has no decommission record")
    return DecommissionView.model_validate(f.manager.retirer.verify(product))


@action(
    "decide_work_items",
    "Won't do, accept the risk (until a date) or reopen work items; the reason is kept (ADR-0040)",
    "POST",
    "/api/products/{product_id}/work-items/decide",
)
def decide_work_items(f: Factory, product_id: str, body: WorkItemDecisionInput) -> list[WorkItem]:
    from datetime import UTC, datetime

    from agent_factory import ledger

    _may_steer(f, product_id)
    items = f.store.list_work_items(product_id)
    try:
        changed = ledger.decide(
            items,
            body.items,
            body.decision,
            reason=body.reason,
            by=current_identity().user,
            now=datetime.now(UTC),
            until=body.until,
        )
    except ValueError as exc:
        raise InvalidRequestError(str(exc)) from exc
    f.store.save_work_items(changed)
    if body.decision == "accepted_risk":
        _record_base_image_risks(f, product_id, changed, body, datetime.now(UTC))
    return sorted(items, key=ledger.sort_key)


def _record_base_image_risks(
    f: Factory, product_id: str, accepted: list[WorkItem], body: WorkItemDecisionInput, now: Any
) -> None:
    """A base-image risk is decided once for every product on that image (ADR-0045 §3)."""
    from agent_factory import base_images, ledger

    by_image: dict[str, list[tuple[str, str, str]]] = {}
    for it in accepted:
        src = next((s for s in it.sources if s.get("via") == "image scan"), {})
        if (
            it.category != ledger.IMAGE
            or src.get("origin") != "base"
            or not src.get("base_image")
            or not src.get("key")
        ):
            continue
        by_image.setdefault(src["base_image"], []).append((src["key"], src.get("rule", ""), it.id))
    if not by_image:
        return
    risks = base_images.load_risks(f.store)
    for image, found in by_image.items():
        risks = base_images.record(
            risks,
            image,
            [(k, cve) for k, cve, _ in found],
            until=body.until,
            reason=body.reason,
            by=current_identity().user,
            now=now,
            product_id=product_id,
            item_id=",".join(i for _, _, i in found),
        )
    base_images.save_risks(f.store, risks)


@action(
    "get_change_outcome",
    "What a change was asked, what it did and changed, what it gathered, and what a later assessment "
    "verified (ADR-0040)",
    "GET",
    "/api/changes/{change_id}/outcome",
)
def get_change_outcome(f: Factory, change_id: str) -> ChangeOutcome:
    from agent_factory.artifacts import Ledger

    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    folder = f.manager.ws.data_dir / "artifacts" / change_id
    items = [i for i in f.store.list_work_items(change.product_id) if change_id in i.claimed_by]
    pr: dict[str, Any] = {}
    if (folder / "pull-request.json").is_file():
        pr = json.loads((folder / "pull-request.json").read_text())
    gathered = [
        {"artifact": e["artifact"], "station": e["station"], "ref": e.get("ref", "")}
        for e in Ledger(folder).entries()
        if e["station"] != "entry"
    ]
    got = f.store.last_event_data(change_id, "work_ledger")
    found = {k: v for k, v in (got[1] if got else {}).items() if isinstance(v, int)}
    verified = []
    for it in items:
        claimed_at = next((h.at for h in it.history if h.event == "claimed" and h.change_id == change_id), None)
        result = next(
            (h for h in it.history if claimed_at and h.at > claimed_at and h.event in ("fixed", "still-present")),
            None,
        )
        verified.append(
            {
                "item": it.id,
                "title": it.title,
                "result": result.event if result else "not verified yet",
                "by": result.change_id if result else None,
                "note": result.note if result else "",
            }
        )
    return ChangeOutcome(
        change_id=change.id,
        iteration=change.iteration,
        kind=str(change.kind),
        status=str(change.status),
        asked=change.change_request or "",
        items=items,
        done=change.summary or "",
        pr_url=change.pr_url,
        files=list(pr.get("files") or []),
        gathered=gathered,
        found=found,
        verified=verified,
    )


@action("get_change", "Change with station states", "GET", "/api/changes/{change_id}")
def get_change(f: Factory, change_id: str) -> ChangeDetail:
    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    product = f.store.get_product(change.product_id)
    assert product is not None
    return ChangeDetail(
        change=change,
        product=product,
        stations=_station_views(f, change, change.workflow_id or ""),
        risk=_risk_view(f, change),
        actions=pending_actions(
            product,
            change,
            _since_state(f, change),
            _ci_fix(f, change),
            _feedback(f, change),
            seal_problem=evidence.seal_problem(f.store, change.id),
        ),
        ci_fix=_ci_fix_view(f, change),
        feedback_fix=_feedback_view(f, change),
    )


def _feedback(f: Factory, change: Change) -> FeedbackFix | None:
    return f.manager.feedback_offer(change) if change.pr_url else None


def _feedback_view(f: Factory, change: Change) -> FeedbackFixView | None:
    offer = _feedback(f, change)
    if offer is None:
        return None
    answers = [c for c in f.manager.continuations(change) if c.continues and c.continues.reason == "feedback"]
    answered = [
        AnsweredFeedback(feedback=item, response=r, change_id=c.id)
        for c in answers
        if c.continues
        for item in c.continues.feedback
        for r in c.continues.responses
        if r.id == item.id and r.posted
    ]
    return FeedbackFixView(
        offer=offer.offer,
        auto=offer.auto,
        mode="autonomous" if f.manager.feedback_mode(change) == "autonomous" else "ask",
        reason=offer.reason,
        running=offer.running,
        new=list(offer.new),
        outside=list(offer.outside),
        answered=answered,
        fixes=[c.id for c in answers],
    )


def _ci_fix(f: Factory, change: Change) -> CiFix | None:
    return f.manager.ci_fix_offer(change) if change.pr_url else None


def _ci_fix_view(f: Factory, change: Change) -> CiFixView | None:
    offer = _ci_fix(f, change)
    if offer is None:
        return None
    mode = f.manager.ci_fix_mode(change)
    return CiFixView(
        offer=offer.offer,
        auto=offer.auto,
        mode="autonomous" if mode == "autonomous" else "ask",
        reason=offer.reason,
        running=offer.running,
        fixes=[c.id for c in f.manager.continuations(change)],
    )


def _since_state(f: Factory, change: Change) -> datetime:
    """When the change entered its current state (its last status transition)."""
    last = f.store.transitions([change.id]).get(change.id, [])
    return last[-1].ts if last else change.updated_at


@action(
    "list_attention",
    "What every live product is waiting for, most urgent first: the Needs-you panel and header count",
    "GET",
    "/api/attention",
)
def list_attention(f: Factory, product_id: str | None = None, include_optional: bool = False) -> list[AttentionItem]:
    products = [
        o
        for o in f.store.list_products()
        if (not o.archived_at or (o.retirement is not None and not o.retirement.done))
        and not o.eval_run_id
        and (product_id is None or o.id == product_id)
    ]
    items: list[AttentionItem] = []
    for product in products:
        changes = f.store.list_changes(product.id)
        if not changes:
            continue
        latest = max(changes, key=lambda c: c.iteration)
        # Earlier changes can still need a PR action or a failed evidence seal retried.
        problems = evidence.seal_problems(f.store, [c.id for c in changes])
        earlier = [c for c in changes if c.id != latest.id and ((c.pr_url and c.pull_request) or c.id in problems)]
        for change in [latest, *earlier]:
            offer, said = _ci_fix(f, change), _feedback(f, change)
            problem = problems.get(change.id)
            for a in pending_actions(product, change, _since_state(f, change), offer, said, seal_problem=problem):
                if change is not latest and a.kind not in ("fix_ci", "address_feedback", "reseal"):
                    continue
                if a.blocking or include_optional:
                    items.append(
                        AttentionItem(
                            **a.model_dump(),
                            product_id=product.id,
                            product_title=product.title,
                            change_id=change.id,
                            iteration=change.iteration,
                        )
                    )
        # what the product itself waits for, outside any change (J4, J5): incidents, upkeep, retirement
        groups = ledger.next_iteration(f.store.list_work_items(product.id))
        mine = [
            i for i in f.store.list_work_items(product.id) if i.category == ledger.INCIDENT and i.status in ledger.OPEN
        ]
        responses = {r.incident: r for r in f.manager.operations.responses(product, mine)} if mine else {}
        for a in product_actions(
            product, mine, groups["upkeep"], latest.status in FEEDBACK_OPEN, datetime.now(UTC), responses
        ):
            if a.blocking or include_optional:
                items.append(
                    AttentionItem(
                        **a.model_dump(),
                        product_id=product.id,
                        product_title=product.title,
                        change_id=latest.id,
                        iteration=latest.iteration,
                    )
                )
    items.sort(key=lambda i: (not i.blocking, i.owner == "system", i.kind != "incident", i.since))
    return items


def _risk_view(f: Factory, change: Change) -> ChangeRiskView | None:
    got = f.store.last_event_data(change.id, "change_risk")
    data = got[1] if got else None
    if not isinstance(data, dict):
        return None
    hold = change.risk_hold if change.status == ChangeStatus.awaiting_risk_approval else None
    policy = f.cfg.change_risk
    return ChangeRiskView(
        digest=str(data.get("digest", "")),
        files_changed=int(data.get("files_changed", 0)),
        findings=[RiskFindingView.model_validate(x) for x in data.get("findings", [])],
        holds=int(data.get("holds", 0)),
        approved_by=data.get("approved_by"),
        waiting=hold is not None,
        requested_by=hold.requested_by if hold else None,
        break_glass=policy.break_glass,
        self_approval_at=hold.since + timedelta(minutes=policy.cooling_off_minutes) if hold else None,
    )


_SHOT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,120}\.png$")


@action(
    "get_change_screenshots",
    "Route screenshots of the preview and the live app, and the UI review of them (ADR-0044 §4)",
    "GET",
    "/api/changes/{change_id}/screenshots",
)
def get_change_screenshots(f: Factory, change_id: str) -> ScreenshotsView:
    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    folder = f.manager.ws.data_dir / "artifacts" / change_id
    runs = []
    for run in ("preview", "live"):
        d = folder / "screenshots" / run
        files = sorted(p.name for p in d.glob("*.png") if _SHOT.match(p.name)) if d.is_dir() else []
        if files:
            runs.append(ScreenshotRun.model_validate({"run": run, "files": files}))
    review = None
    try:
        raw = json.loads((folder / "ui-review.json").read_text())
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict):
        product = f.store.get_product(change.product_id)
        bp = f.cfg.blueprints.get(product.blueprint) if product else None
        pack = bp.pack_binding if bp is not None else None
        rubric = pack.ui_rubric if pack is not None else None
        criteria = [UiCriterion(id=c.id, title=c.title) for c in rubric.criteria] if rubric else []
        review = UiReviewView.model_validate({**raw, "criteria": criteria})
    return ScreenshotsView(runs=runs, review=review)


@action(
    "get_change_screenshot",
    "One route screenshot (PNG)",
    "GET",
    "/api/changes/{change_id}/screenshots/{run}/{name}",
)
def get_change_screenshot(f: Factory, change_id: str, run: str, name: str) -> Response:
    if not f.store.get_change(change_id):
        raise FactoryError("change not found")
    if run not in ("preview", "live") or not _SHOT.match(name):
        raise FactoryError("screenshot not found")
    p = f.manager.ws.data_dir / "artifacts" / change_id / "screenshots" / run / name
    if not p.is_file() or p.is_symlink():
        raise FactoryError("screenshot not found")
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


@action("list_events", "Append-only event/decision log for a change", "GET", "/api/changes/{change_id}/events")
def list_events(f: Factory, change_id: str, after: int = 0) -> list[Event]:
    return f.store.list_events(change_id, after)


@action("answer_questions", "Answer intake's blocking questions", "POST", "/api/changes/{change_id}/answers")
def answer_questions(f: Factory, change_id: str, body: AnswersInput) -> Change:
    _may_steer_change(f, change_id)
    return f.manager.answer(change_id, body.answers)


@action(
    "switch_stack",
    "Answer a stack conflict by building on another installed stack (before the first build only)",
    "POST",
    "/api/changes/{change_id}/switch-stack",
)
async def switch_stack(f: Factory, change_id: str, body: SwitchStackInput) -> Change:
    _may_steer_change(f, change_id)
    await _gate(f, body.blueprint, "change")
    return await f.manager.switch_stack(change_id, body.blueprint, current_identity().user)


def _stack_cards(f: Factory) -> list[StackCard]:
    """The create form's "What are you building?": one card per blueprint that builds new products."""
    out = []
    for name, bp in f.cfg.blueprints.items():
        if bp.target != "new":
            continue
        pack = bp.pack_binding
        out.append(
            StackCard(
                blueprint=name,
                title=pack.title if pack and pack.title else name,
                summary=(pack.summary if pack else "") or bp.description,
                builds=pack.builds if pack else None,
                technologies=list(bp.stack),
                pack=pack.source if pack else None,
            )
        )
    return out


@action(
    "approve_schema",
    "Approve that a schema change the check couldn't read is compatible with the version kept running for "
    "the blue/green switch back, for this change's exact commits; then resume (ADR-0046)",
    "POST",
    "/api/changes/{change_id}/schema-approval",
)
def approve_schema(f: Factory, change_id: str, body: SchemaApprovalInput) -> Change:
    _may_steer_change(f, change_id)
    return f.manager.approve_schema(change_id, body.note, current_identity().user or "anonymous")


@action("resume_change", "Resume a held, interrupted or paused change", "POST", "/api/changes/{change_id}/resume")
async def resume_change(f: Factory, change_id: str) -> Change:
    _may_steer_change(f, change_id)
    change = f.store.get_change(change_id)
    product = f.store.get_product(change.product_id) if change else None
    if product:
        await _gate(f, product.blueprint, "change")
    return f.manager.resume(change_id)


async def _gate(f: Factory, blueprint: str, what: str) -> None:
    if blueprint in f.cfg.blueprints:
        await f.manager.preflight.gate(blueprint, what)


@action(
    "archive_product",
    "Archive a product: remove its app from the cluster and free its port; history is kept",
    "POST",
    "/api/products/{product_id}/archive",
)
async def archive_product(f: Factory, product_id: str) -> Product:
    _may_steer(f, product_id)
    return await f.manager.archive(product_id, current_identity().user)


def _may_steer_change(f: Factory, change_id: str) -> None:
    change = f.store.get_change(change_id)
    if change:
        _may_steer(f, change.product_id)


def _may_steer(f: Factory, product_id: str) -> None:
    """Steering a product (feedback, answers, resume, cancel, spec decisions, archive, transcripts,
    running and retiring it): the product's creator, its named owner (J4: accountable for its
    incidents, upkeep and retirement; named by their sign-in name) or an admin."""
    who = current_identity()
    product = f.store.get_product(product_id)
    if not product or who.is_admin or not product.created_by:
        return
    # the creator by account id when both ids are known (ADR-0052), else by name; the owner is named by name
    if not (is_person(who, product.created_by, product.created_by_uid) or is_person(who, product.owner, None)):
        raise PermissionError("only the product's creator, its owner or an admin can do this")


@action(
    "get_change_spec",
    "The change's specification: product spec, technical design, API, numbered requirements, "
    "acceptance scenarios, changes and traceability",
    "GET",
    "/api/changes/{change_id}/spec",
)
def get_change_spec(f: Factory, change_id: str) -> SpecView:
    from agent_factory import traceability as tr

    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    product = f.store.get_product(change.product_id)
    wt = f.manager.ws.change_dir(change.id)
    read = lambda rel: (wt / rel).read_text(errors="replace") if (wt / rel).is_file() else ""  # noqa: E731
    flow = f.workflows[change.workflow_id or ""].get(change.workflow_version)
    events = f.store.list_events(change.id)
    changes = next((e.data["spec_changes"] for e in reversed(events) if "spec_changes" in e.data), {})
    trace = next((e.data["traceability"] for e in reversed(events) if "traceability" in e.data), None)
    rev = next((e.data["review"] for e in reversed(events) if isinstance(e.data.get("review"), dict)), None)
    holdout = f.manager.ws.holdout_dir(product.slug) / "scenarios.yaml" if product else None
    prefix = "assumption: "
    assumptions = [e.message[len(prefix) :] for e in events if e.message.startswith(prefix)]
    return SpecView(
        change_id=change.id,
        status=change.status,
        assumptions=assumptions,
        gate=flow.spec_review,
        approved_by=change.spec_approved_by,
        product=read("docs/spec.md"),
        technical=read("docs/design.md"),
        openapi=read("docs/openapi.yaml"),
        requirements=[RequirementView(**r) for r in tr.requirements(wt)],
        acceptance=[ScenarioView(**s) for s in tr.acceptance_scenarios(wt)],
        holdout_count=len(tr.scenarios(holdout)) if holdout else 0,
        changes=changes,
        review_notes=change.review_notes,
        traceability=[TraceRow(**r) for r in (trace if trace is not None else tr.matrix(wt))],
        review=_review_view(rev),
    )


def _review_view(ev: dict[str, Any] | None) -> ReviewView | None:
    if not ev or not ev.get("judgement", {}).get("complete"):
        return None
    report, j = ev.get("report", {}), ev["judgement"]
    return ReviewView(
        passed=bool(j.get("passed")),
        implemented=int(j.get("implemented", 0)),
        total=int(j.get("total", 0)),
        summary=str(report.get("summary", "")),
        requirements=[
            ReviewRequirement(id=str(r.get("id")), status=str(r.get("status")), where=str(r.get("where", "")))
            for r in report.get("requirements", [])
        ],
        findings=[
            ReviewFinding(
                severity=str(f.get("severity", "minor")),
                message=str(f.get("message", "")),
                file=str(f.get("file", "")),
                requirement=str(f.get("requirement", "")),
            )
            for f in report.get("findings", [])
        ],
    )


@action(
    "get_change_calls",
    "Every agent call of the change (station, role, model, turns, duration, cost, tools, denials) "
    "and every guardrail denial (ADR-0022)",
    "GET",
    "/api/changes/{change_id}/calls",
)
def get_change_calls(f: Factory, change_id: str) -> ChangeCallsView:
    if not f.store.get_change(change_id):
        raise FactoryError("change not found")
    calls = [AgentCallView(**v, at=ts) for _, ts, v in f.store.events_with_key([change_id], "agent_call")]
    denials = [DenialView(**v, at=ts) for _, ts, v in f.store.events_with_key([change_id], "denied")]
    return ChangeCallsView(calls=calls, denials=denials)


@action(
    "get_change_evidence",
    "A change's sealed evidence manifest: every file with its SHA-256, re-verified now (changed, missing or added "
    "files are reported)",
    "GET",
    "/api/changes/{change_id}/evidence",
)
def get_change_evidence(f: Factory, change_id: str) -> EvidenceView:
    if not f.store.get_change(change_id):
        raise FactoryError("change not found")
    folder = f.manager.ws.data_dir / "artifacts" / change_id
    seal = evidence.latest_seal(f.store, change_id)
    v = evidence.verify_seal(f.manager.ws.data_dir, change_id, seal)
    problem = evidence.seal_problem(f.store, change_id)
    if not v.sealed or seal is None:
        return EvidenceView(sealed=False, seal_problem=problem)
    try:
        m = json.loads((folder / evidence.MANIFEST).read_text())
    except ValueError:
        m = {}
    files = [EvidenceFile(**x) for x in m.get("files", [])]
    return EvidenceView(
        sealed=True,
        sealed_at=m.get("sealed_at"),
        sha256=seal["sha256"],
        status_at_seal=seal.get("status"),
        commit=(m.get("source") or {}).get("commit"),
        files=files,
        total_bytes=sum(x.bytes for x in files),
        intact=v.intact,
        manifest_ok=v.manifest_ok,
        changed=v.changed,
        missing=v.missing,
        added=v.added,
        signed=v.signed,
        signature_ok=v.signature_ok,
        signed_by=seal.get("signed_by"),
        signature_problem=v.signature_problem or None,
        seal_problem=problem,
    )


@action(
    "get_evidence_key",
    "The factory's evidence signing key (ADR-0050): its fingerprint, public key and allowed_signers line, to "
    "check a downloaded bundle with scripts/verify-evidence or ssh-keygen -Y verify",
    "GET",
    "/api/evidence/key",
)
def get_evidence_key(f: Factory) -> EvidenceKeyView:
    from agent_factory import signing

    try:
        s = signing.signer_for(f.manager.ws.data_dir)
    except signing.SignerUnavailable as exc:
        raise FactoryError(str(exc)) from exc
    if isinstance(s, signing.LocalSigner):
        retired = [signing.fingerprint(b) for b in s.retired()]
        if not s.key_path.is_file():  # reading never makes the key; the first seal does
            return EvidenceKeyView(retired=retired)
        blob = s.public_blob()
    else:  # an extension's signer (ADR-0051, a customer KMS: ADR-0054): its current key, and the others it trusts
        try:
            blob = s.public_blob()
        except Exception as exc:  # noqa: BLE001 — a KMS that can't be reached is reported, never a 500
            raise FactoryError(f"the evidence key can't be read: {str(exc)[:300]}") from exc
        retired = sorted(signing.fingerprint(b) for b in s.trusted() if b != blob)
    return EvidenceKeyView(
        fingerprint=signing.fingerprint(blob),
        public_key=signing.public_line(blob),
        allowed_signers=signing.allowed_signers_line(blob),
        retired=retired,
        kind=str(getattr(s, "kind", "extension")),
        key_ref=getattr(s, "key_ref", None),
    )


@action(
    "get_edition",
    "Which edition is running (core or enterprise), what its licence grants and when it ends, and which "
    "extensions loaded or were refused, with the reason (ADR-0051)",
    "GET",
    "/api/edition",
)
def get_edition(f: Factory) -> EditionView:
    from agent_factory import extensions

    reg = extensions.active()
    return EditionView(
        edition=reg.edition,
        licence=reg.licence_now(),
        extensions=[ExtensionView(**vars(e)) for e in reg.loaded],
        ui_slots=dict(reg.ui_slots),
        audit=[AuditDeliveryView.model_validate(r) for r in reg.audit_status()],
    )


@action(
    "download_change_evidence",
    "Download a change's sealed evidence as a zip (manifest, SHA256SUMS, events, spec, transcripts, review, "
    "traceability, SBOM, provenance); the product's creator or an admin",
    "GET",
    "/api/changes/{change_id}/evidence/bundle",
)
def download_change_evidence(f: Factory, change_id: str) -> Response:
    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    _may_steer(f, change.product_id)  # transcripts hold full tool output (ADR-0022)
    folder = f.manager.ws.data_dir / "artifacts" / change_id
    if not evidence.latest_seal(f.store, change_id) or not (folder / evidence.MANIFEST).is_file():
        raise FactoryError("no sealed evidence yet: it is sealed when the change stops")
    fd, tmp = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    evidence.write_bundle(folder, Path(tmp))
    return FileResponse(
        tmp,
        media_type="application/zip",
        filename=f"evidence-{change_id}.zip",
        background=BackgroundTask(os.unlink, tmp),
    )


@action(
    "reseal_change_evidence",
    "Seal a stopped change's evidence again, after a seal that couldn't be signed (a customer KMS unreachable, a "
    "lapsed licence; ADR-0054); the product's creator, its owner or an admin",
    "POST",
    "/api/changes/{change_id}/evidence/seal",
)
async def reseal_change_evidence(f: Factory, change_id: str) -> EvidenceView:
    _may_steer_change(f, change_id)
    if not f.store.get_change(change_id):
        raise FactoryError("change not found")
    try:
        await f.manager.reseal(change_id)
    except evidence.SealNotSigned as exc:
        raise InvalidRequestError(f"evidence still not sealed: {exc}") from exc
    return get_change_evidence(f, change_id)


@action(
    "get_call_transcript",
    "One agent call's transcript: text, tool calls with inputs, tool results, denials (secrets redacted); "
    "the product's creator or an admin",
    "GET",
    "/api/changes/{change_id}/calls/{name}/transcript",
)
def get_call_transcript(f: Factory, change_id: str, name: str) -> list[dict[str, Any]]:
    from agent_factory.observe import read_transcript

    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    # full tool output (code, command results): the product's creator or an admin (ADR-0022)
    _may_steer(f, change.product_id)
    try:
        return read_transcript(f.manager.ws.data_dir / "artifacts" / change_id, name)
    except (ValueError, FileNotFoundError) as exc:
        raise FactoryError(f"transcript not found: {name}") from exc


@action(
    "approve_spec",
    "Spec review gate: approve the spec; the change continues to implement",
    "POST",
    "/api/changes/{change_id}/spec/approve",
)
async def approve_spec(f: Factory, change_id: str) -> Change:
    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    _may_steer(f, change.product_id)
    product = f.store.get_product(change.product_id)
    if product:
        await _gate(f, product.blueprint, "change")
    return f.manager.approve_spec(change_id, current_identity().user)


@action(
    "approve_risk",
    "Change risk: an admin other than the requester accepts the risky changes, with a reason "
    "(the requester only as break-glass, after the cooling-off delay)",
    "POST",
    "/api/changes/{change_id}/risk/approve",
)
async def approve_risk(f: Factory, change_id: str, body: RiskDecisionInput) -> Change:
    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    product = f.store.get_product(change.product_id)
    if product:
        await _gate(f, product.blueprint, "change")
    return f.manager.approve_risk(change_id, current_identity().user, body.reason, by_uid=current_identity().uid)


@action(
    "send_back_risk",
    "Change risk: don't accept the risky changes; the change goes back to its repair station with the reason",
    "POST",
    "/api/changes/{change_id}/risk/send-back",
)
async def send_back_risk(f: Factory, change_id: str, body: RiskDecisionInput) -> Change:
    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    _may_steer(f, change.product_id)
    return f.manager.send_back_risk(change_id, current_identity().user, body.reason)


@action(
    "request_spec_changes",
    "Spec review gate: send the spec back to intake and design with your notes",
    "POST",
    "/api/changes/{change_id}/spec/changes",
)
async def request_spec_changes(f: Factory, change_id: str, body: SpecReviewInput) -> Change:
    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    _may_steer(f, change.product_id)
    product = f.store.get_product(change.product_id)
    if product:
        await _gate(f, product.blueprint, "change")
    return f.manager.request_spec_changes(change_id, current_identity().user, body.comment)


@action(
    "edit_spec",
    "Spec review gate: edit the product spec or technical design directly",
    "PUT",
    "/api/changes/{change_id}/spec",
)
async def edit_spec(f: Factory, change_id: str, body: SpecEditInput) -> SpecView:
    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    _may_steer(f, change.product_id)
    await f.manager.edit_spec(change_id, current_identity().user, body.product, body.technical)
    return get_change_spec(f, change_id)


@action(
    "set_workflow_settings",
    "Workflow settings in the draft: spec review gate (off | first | always), design decisions "
    "(autonomous | ask, constraints per question), CI fix on the lane's pull requests (ask | autonomous), "
    "feedback on the lane's pull requests (ask | autonomous), "
    "learn from runs, "
    "evaluation gate (off | warn | block)",
    "PATCH",
    "/api/workflows/{workflow_id}/draft/settings",
)
def set_workflow_settings(f: Factory, workflow_id: str, body: WorkflowSettingsInput) -> DraftView:
    draft = f.workflows[workflow_id].draft
    if body.spec_review is not None:
        draft.set_spec_review(body.spec_review)
    if body.decisions is not None or body.decision_constraints is not None:
        draft.set_decisions(body.decisions, body.decision_constraints)
    if body.ci_fix is not None:
        draft.set_ci_fix(body.ci_fix)
    if body.pr_feedback is not None:
        draft.set_pr_feedback(body.pr_feedback)
    if body.learn_from_runs is not None:
        draft.set_learn_from_runs(body.learn_from_runs)
    if body.eval_gate is not None:
        draft.set_eval_gate(body.eval_gate)
    if body.scope is not None or body.entry is not None:
        draft.set_scope(body.scope, body.entry)
    return get_draft(f, workflow_id)


# ------------------------------------------------------ evaluation (ADR-0025) --
@action(
    "put_draft_evals",
    "Replace the draft's evaluation suite: the fixed requests a new version is measured on",
    "PUT",
    "/api/workflows/{workflow_id}/draft/evals",
)
def put_draft_evals(f: Factory, workflow_id: str, body: EvalSuiteInput) -> DraftView:
    f.workflows[workflow_id].draft.set_evals(body.cases)
    return get_draft(f, workflow_id)


@action(
    "list_evals",
    "Evaluations of this workflow's versions, newest first",
    "GET",
    "/api/workflows/{workflow_id}/evals",
)
def list_evals(f: Factory, workflow_id: str) -> list[EvalRun]:
    f.workflows[workflow_id]  # 404 for an unknown workflow
    return f.store.list_evals(workflow_id)


@action(
    "get_eval",
    "One evaluation: per-case results, summaries of candidate and baseline, and the verdict",
    "GET",
    "/api/workflows/{workflow_id}/evals/{eval_id}",
)
def get_eval(f: Factory, workflow_id: str, eval_id: str) -> EvalRun:
    e = f.store.get_eval(eval_id)
    if e is None or e.workflow_id != workflow_id:
        raise FactoryError("evaluation not found")
    return e


@action(
    "start_eval",
    "Run the version's evaluation suite (default: the newest version) against the active version",
    "POST",
    "/api/workflows/{workflow_id}/evals",
    status_code=201,
)
async def start_eval(f: Factory, workflow_id: str, body: StartEvalInput) -> EvalRun:
    from agent_factory import evals

    w = f.workflows[workflow_id]
    version = body.version or max(i.version for i in w.versions())
    await _gate(f, workflow_id, "product")
    return evals.start(f.manager, workflow_id, version, current_identity().user)


@action(
    "cancel_eval",
    "Stop a running evaluation: its changes are cancelled, its products archived, nothing is activated",
    "POST",
    "/api/workflows/{workflow_id}/evals/{eval_id}/cancel",
)
async def cancel_eval(f: Factory, workflow_id: str, eval_id: str) -> EvalRun:
    from agent_factory import evals

    e = get_eval(f, workflow_id, eval_id)
    return await evals.cancel(f.manager, e)


# ------------------------------------------------------ learnings (ADR-0021) --
@action(
    "list_learning_proposals",
    "Lessons suggested after changes that needed help, for an admin to accept or reject",
    "GET",
    "/api/workflows/{workflow_id}/learnings",
)
def list_learning_proposals(f: Factory, workflow_id: str, status: str | None = "pending") -> list[LearningProposal]:
    f.workflows[workflow_id]  # 404 for an unknown workflow
    return f.store.list_proposals(workflow_id, status or None)


def _decide(f: Factory, workflow_id: str, proposal_id: str) -> LearningProposal:
    if not current_identity().is_admin:
        raise PermissionError("only an admin can change what agents are taught")
    p = f.store.get_proposal(proposal_id)
    if not p or p.workflow_id != workflow_id:
        raise FactoryError("learning proposal not found")
    if p.status != "pending":
        raise FactoryError(f"learning proposal already {p.status}")
    return p


@action(
    "accept_learning",
    "Accept a suggested lesson: it is added to the agent's learnings in the workflow draft (publish to use it)",
    "POST",
    "/api/workflows/{workflow_id}/learnings/{proposal_id}/accept",
)
def accept_learning(f: Factory, workflow_id: str, proposal_id: str) -> LearningProposal:
    p = _decide(f, workflow_id, proposal_id)
    f.workflows[workflow_id].draft.add_learning(p.agent, p.lesson)  # WorkflowError (409) when full
    p.status, p.decided_by, p.decided_at = "accepted", current_identity().user, datetime.now(UTC)
    f.store.save_proposal(p)
    return p


@action(
    "reject_learning",
    "Reject a suggested lesson",
    "POST",
    "/api/workflows/{workflow_id}/learnings/{proposal_id}/reject",
)
def reject_learning(f: Factory, workflow_id: str, proposal_id: str) -> LearningProposal:
    p = _decide(f, workflow_id, proposal_id)
    p.status, p.decided_by, p.decided_at = "rejected", current_identity().user, datetime.now(UTC)
    f.store.save_proposal(p)
    return p


@action("get_preflight", "Readiness checks per blueprint (cached; see ADR-0015)", "GET", "/api/preflight")
async def get_preflight(f: Factory) -> list[PreflightView]:
    pf = f.manager.preflight
    return [pf.refresh_local(await pf.blueprint(pl, max_age=float("inf"))) for pl in f.cfg.blueprints]


@action("run_preflight", "Run every readiness check now", "POST", "/api/preflight")
async def run_preflight(f: Factory) -> list[PreflightView]:
    return await f.manager.preflight.all(max_age=0)


@action(
    "accept_change",
    "Accept a delivered iteration: it is what was asked for (J2). Deployed is not accepted until someone says so",
    "POST",
    "/api/changes/{change_id}/accept",
)
async def accept_change(f: Factory, change_id: str, body: AcceptInput) -> Change:
    _may_steer_change(f, change_id)
    return await f.manager.accept(change_id, body.note, current_identity().user or "anonymous")


@action(
    "close_change",
    "Close a change with the reason it ends here: a held one stops as Cancel does; a delivered one stays live, "
    "recorded as not accepted (J2)",
    "POST",
    "/api/changes/{change_id}/close",
)
async def close_change(f: Factory, change_id: str, body: CloseInput) -> Change:
    _may_steer_change(f, change_id)
    return await f.manager.close(change_id, body.reason, current_identity().user or "anonymous")


@action(
    "refresh_pull_request",
    "Read a change's pull request on the team's repo again: CI, reviews, merged or closed (J3)",
    "POST",
    "/api/changes/{change_id}/pull-request/refresh",
)
async def refresh_pull_request(f: Factory, change_id: str) -> Change:
    from agent_factory.engine.pr_watch import PrReadError

    change = f.store.get_change(change_id)
    if change is None:
        raise FactoryError(f"change {change_id} not found")
    if not change.pr_url:
        raise InvalidRequestError("this change opened no pull request")
    try:
        return await f.manager.pr_watcher.refresh(change_id, "refresh")
    except PrReadError as exc:
        raise InvalidRequestError(f"pull request not read: {exc}") from exc


@action(
    "fix_ci",
    "Start a fix for the red CI on a change's pull request: a change that continues the same pull request, "
    "pushing fast-forward to its branch (never forced, never a second pull request) (J3)",
    "POST",
    "/api/changes/{change_id}/ci-fix",
)
async def fix_ci(f: Factory, change_id: str) -> Change:
    _may_steer_change(f, change_id)
    change = f.store.get_change(change_id)
    if change is None:
        raise FactoryError(f"change {change_id} not found")
    product = f.store.get_product(change.product_id)
    if product is not None:
        await _gate(f, product.blueprint, "change")
    return f.manager.fix_ci(change_id, current_identity().user or "anonymous")


@action(
    "address_feedback",
    "Answer the team's feedback on a change's pull request: a change that continues the same pull request, "
    "answering or addressing each piece of feedback and replying to it there (J3)",
    "POST",
    "/api/changes/{change_id}/address-feedback",
)
async def address_feedback(f: Factory, change_id: str) -> Change:
    _may_steer_change(f, change_id)
    change = f.store.get_change(change_id)
    if change is None:
        raise FactoryError(f"change {change_id} not found")
    product = f.store.get_product(change.product_id)
    if product is not None:
        await _gate(f, product.blueprint, "change")
    return f.manager.address_feedback(change_id, current_identity().user or "anonymous")


@action("cancel_change", "Cancel a change", "POST", "/api/changes/{change_id}/cancel")
def cancel_change(f: Factory, change_id: str) -> Change:
    _may_steer_change(f, change_id)
    return f.manager.cancel(change_id)


@action(
    "log_decision",
    "Record a decision or assumption in the change's append-only log",
    "POST",
    "/api/decisions",
    agent_tool=True,
    status_code=201,
)
def log_decision(f: Factory, body: DecisionInput) -> Event:
    if not f.store.get_change(body.change_id):
        raise FactoryError("change not found")
    msg = body.decision + (f" — because {body.rationale}" if body.rationale else "")
    return f.store.add_event(body.change_id, EventKind.decision, msg, station=body.station)


# -------------------------------------------------------------- workflows --
@action("list_workflows", "The org's workflows (ADR-0037)", "GET", "/api/workflows")
def list_workflows(f: Factory) -> list[WorkflowSummary]:
    out = []
    for w in f.workflows:
        doc = w.get()
        out.append(
            WorkflowSummary(
                workflow_id=w.workflow_id,
                name=doc.name,
                works_on=doc.works_on,
                kinds=list(doc.kinds),
                factory_default=f.workflows.is_factory(w.workflow_id),
                blueprints=f.cfg.blueprints_for(doc.works_on),
                products=_assigned(f, w.workflow_id),
                active_version=w.active_version(),
                description=doc.description,
                template=doc.template,
                stations=len(doc.stations),
                agents=len(doc.agents),
                draft_dirty=w.draft.dirty(),
            )
        )
    return out


@action("get_workflow", "The active version of a workflow", "GET", "/api/workflows/{workflow_id}")
def get_workflow(f: Factory, workflow_id: str) -> WorkflowView:
    return _workflow_view(f, workflow_id, f.workflows[workflow_id].active_version())


@action(
    "get_workflow_version",
    "A specific (immutable) workflow version",
    "GET",
    "/api/workflows/{workflow_id}/versions/{version}",
)
def get_workflow_version(f: Factory, workflow_id: str, version: int) -> WorkflowView:
    return _workflow_view(f, workflow_id, version)


@action(
    "list_workflow_versions", "All versions of a workflow, newest first", "GET", "/api/workflows/{workflow_id}/versions"
)
def list_workflow_versions(f: Factory, workflow_id: str) -> list[WorkflowVersionInfo]:
    from agent_factory import evals

    infos = f.workflows[workflow_id].versions()
    states = evals.version_states(f.manager, workflow_id)
    return [i.model_copy(update={"evaluation": states.get(i.version)}) for i in infos]


@action(
    "activate_workflow_version",
    "Make a version active for new changes (changes in flight keep theirs)",
    "POST",
    "/api/workflows/{workflow_id}/versions/{version}/activate",
)
def activate_workflow_version(
    f: Factory, workflow_id: str, version: int, body: ActivateInput | None = None
) -> WorkflowVersionInfo:
    from agent_factory import evals

    f.workflows[workflow_id].get(version)  # 404 first
    evals.gate_activation(
        f.manager, workflow_id, version, current_identity().user, body.override_reason if body else None
    )
    info = f.workflows[workflow_id].activate(version)
    f.workflows[workflow_id].draft.discard_if_published_as(version)
    return info


def _workflow_view(f: Factory, workflow_id: str, version: int) -> WorkflowView:
    w = f.workflows[workflow_id]
    doc = w.get(version)
    info = next(i for i in w.versions() if i.version == version)
    return WorkflowView(
        workflow_id=workflow_id,
        works_on=doc.works_on,
        kinds=list(doc.kinds),
        factory_default=f.workflows.is_factory(workflow_id),
        products=_assigned(f, workflow_id),
        version=version,
        active=info.active,
        note=info.note,
        name=doc.name,
        description=doc.description,
        template=doc.template,
        template_update_available=w.template_update_available(),
        stations=_station_views_for(doc),
        agents=_agent_views(f, doc),
        docs=list(doc.docs.values()),
        warnings=workflow_warnings(doc),
        spec_review=doc.spec_review,
        decisions=doc.decisions,
        decision_constraints=dict(doc.decision_constraints),
        ci_fix=doc.ci_fix,
        pr_feedback=doc.pr_feedback,
        learn_from_runs=doc.learn_from_runs,
        eval_gate=doc.eval_gate,
        evals=doc.evals,
        blueprints=[
            BlueprintUse(
                id=b,
                description=f.cfg.blueprints[b].description,
                target=f.cfg.blueprints[b].target,
                environment=f.cfg.blueprints[b].environment,
                delivery=_bindings(f, b) if f.cfg.blueprints[b].target == "new" else [],
            )
            for b in f.cfg.blueprints_for(doc.works_on)
        ],
    )


def _assigned(f: Factory, workflow_id: str) -> list[str]:
    return sorted(p.slug for p in f.store.list_products() if workflow_id in p.workflows.values())


@action(
    "copy_workflow",
    "Copy a workflow into a new org workflow, with its own versions (ADR-0039)",
    "POST",
    "/api/workflows/{workflow_id}/copy",
)
def copy_workflow(f: Factory, workflow_id: str, body: CopyWorkflowInput) -> WorkflowView:
    who = current_identity().user
    svc = f.workflows.copy(
        workflow_id, body.new_id, f"copied from {workflow_id} by {who}" + (f": {body.note}" if body.note else "")
    )
    return _workflow_view(f, svc.workflow_id, svc.active_version())


@action(
    "restore_factory_workflow",
    "Back to factory default: the shipped lane becomes the active version (ADR-0039)",
    "POST",
    "/api/workflows/{workflow_id}/restore-factory",
)
def restore_factory_workflow(f: Factory, workflow_id: str) -> WorkflowView:
    version = f.workflows.restore_factory(workflow_id)
    f.workflows[workflow_id].draft.discard_if_published_as(version)
    return _workflow_view(f, workflow_id, version)


@action(
    "assign_workflow",
    "Assign an org workflow to a product for the kinds it serves (ADR-0039)",
    "POST",
    "/api/workflows/{workflow_id}/assign",
)
def assign_workflow(f: Factory, workflow_id: str, body: AssignWorkflowInput) -> WorkflowView:
    doc = f.workflows[workflow_id].get()
    if f.workflows.is_factory(workflow_id):
        raise FactoryError("factory default lanes serve every product already: assign an org workflow")
    product = f.store.get_product(body.product_id)
    if product is None:
        raise FactoryError("product not found")
    works_on = target_of(f.cfg.blueprints[product.blueprint].target) if product.blueprint in f.cfg.blueprints else ""
    if works_on != doc.works_on:
        raise InvalidRequestError(f"'{workflow_id}' works on {doc.works_on} products; {product.slug} is {works_on}")
    kinds = body.kinds or list(doc.kinds)
    wrong = [k for k in kinds if k not in doc.kinds]
    if wrong:
        raise InvalidRequestError(f"'{workflow_id}' does not serve {', '.join(wrong)} changes")
    product.workflows = {**product.workflows, **{k: workflow_id for k in kinds}}
    f.store.save_product(product)
    return _workflow_view(f, workflow_id, f.workflows[workflow_id].active_version())


@action(
    "unassign_workflow",
    "Remove a product's assignment: it falls back to the factory default lanes (ADR-0039)",
    "POST",
    "/api/workflows/{workflow_id}/unassign",
)
def unassign_workflow(f: Factory, workflow_id: str, body: UnassignWorkflowInput) -> WorkflowView:
    product = f.store.get_product(body.product_id)
    if product is None:
        raise FactoryError("product not found")
    product.workflows = {k: v for k, v in product.workflows.items() if v != workflow_id}
    f.store.save_product(product)
    return _workflow_view(f, workflow_id, f.workflows[workflow_id].active_version())


def _auth_label(auth: Any) -> str | None:
    if auth.identity:
        return f"identity: {auth.identity}"
    return auth.secret_ref


def _publish_token_available(f: Factory) -> bool:
    """Whether the default blueprint's publish integration has a usable token (never the value)."""
    try:
        pl = next(iter(f.cfg.blueprints))
        publish = f.manager.providers.for_blueprint(pl).publish
    except (StopIteration, Exception):  # noqa: BLE001
        return False
    ref = getattr(getattr(publish, "auth", None), "secret_ref", None)
    return f.manager.secrets.available(ref)[0]


def _bindings(f: Factory, blueprint: str) -> list[DeliveryBinding]:
    ps = f.manager.providers.for_blueprint(blueprint)
    return [
        DeliveryBinding(capability=c, integration=getattr(ps, c).name, provider=getattr(ps, c).kind)
        for c in CAPABILITIES
    ]


def _agent_views(f: Factory, doc: WorkflowDoc) -> list[AgentView]:
    return [
        AgentView(
            spec=a,
            model_resolved=f.cfg.models.resolve(a.model),
            effective_tools=a.effective_tools(),
            observe_only=a.observe_only,
            used_by=doc.stations_using(a.id),
        )
        for a in doc.agents.values()
    ]


def _station_views_for(doc: WorkflowDoc) -> list[StationView]:
    phase_of = doc.phases()
    return [
        StationView(
            id=s.id,
            kind=s.kind,
            role=s.agent,
            handler=s.resolved_handler(),
            label=s.label(),
            phase=phase_of[s.id],
            repair=s.only_on_fail,
            on_fail=s.on_fail,
            next=s.next,
            state="pending",
            attempts=0,
            tool=s.tool,
            fail_on=s.fail_on,
            check=s.check_name() or None if s.resolved_handler() == "scan" else None,
            provider=s.provider,
            type=s.type_id(),
            control=bool(s.floor_controls()),
            custom=s.station_type() is None,
            uses=sorted(s.uses_caps()),
            needs=[station_contract.need_text(n) for n in s.needs_refs()],
            gives=[str(g) for g in s.gives_refs()],
        )
        for s in doc.stations
    ]


# -------------------------------------------------------------- templates --
@action("list_workflow_templates", "Built-in workflow templates", "GET", "/api/workflow-templates")
def list_workflow_templates(f: Factory) -> list[TemplateInfo]:
    return [
        TemplateInfo(
            name=name,
            description=doc.description,
            stations=[s.id for s in doc.stations],
            agents=sorted(doc.agents),
            docs=sorted(doc.docs),
        )
        for name, doc in f.workflows.templates()
    ]


@action(
    "draft_from_template",
    "Start the draft from a built-in template (publish to apply)",
    "POST",
    "/api/workflows/{workflow_id}/draft/from-template",
)
def draft_from_template(f: Factory, workflow_id: str, body: FromTemplateInput) -> DraftView:
    f.workflows[workflow_id].draft.replace_with(f.workflows.template(body.template))
    return get_draft(f, workflow_id)


@action(
    "draft_from_github",
    "Start the draft from a workflow template in a GitHub repo, pinned to a commit",
    "POST",
    "/api/workflows/{workflow_id}/draft/from-github",
)
def draft_from_github(f: Factory, workflow_id: str, body: FromGitHubInput) -> DraftView:
    try:
        fetched = fetch_dir(
            body.repo, body.path, body.ref, f.manager.secrets.resolve_optional(f.cfg.skills_github_token_ref)
        )
    except GitHubError as exc:
        raise WorkflowError(str(exc)) from exc
    try:
        label = f"github:{fetched.repo}/{fetched.path}@{fetched.sha[:12]}"
        doc = f.workflows.load_fetched(fetched.root, label)
    finally:
        fetched.cleanup()
    f.workflows[workflow_id].draft.replace_with(doc)
    return get_draft(f, workflow_id)


# ---------------------------------------------------------- workflow editing --
@action("get_catalog", "Choices for the editor: tool presets, model tiers, installed skills", "GET", "/api/catalog")
def get_catalog(f: Factory) -> CatalogView:
    return CatalogView(
        presets=TOOL_PRESETS,
        observe_only_presets=sorted(OBSERVE_ONLY_PRESETS),
        extra_tools=sorted(SAFE_EXTRA_TOOLS),
        model_tiers={t: f.cfg.models.resolve(t) for t in ("judgment", "default", "fast")},
        skills=list_skills(f),
        handlers={"agent": sorted(AGENT_HANDLERS), "check": sorted(CHECK_HANDLERS)},
        handler_info=HANDLER_INFO,
        phases=[
            PhaseInfo(id=p.id, label=p.title, allows=sorted(p.allows), gives=sorted(p.gives), source=p.source)
            for p in f.workflows.phases.phases
        ],
        capabilities=dict(station_contract.CAPABILITIES),
        scope_presets=[
            ScopePresetInfo(
                id=p.id, title=p.title, hint=p.hint, scope=list(p.scope), entry=list(p.entry), adds=list(p.adds)
            )
            for p in tpl.SCOPE_PRESETS
        ],
        entry_choices=[_entry_view(e) for e in tpl.ENTRY_CHOICES],
        requirements={k: dict(v) for k, v in HANDLER_REQUIREMENTS.items()},
        max_previous_iterations=5,
        max_doc_chars=MAX_DOC_CHARS,
        max_learnings_chars=MAX_LEARNINGS_CHARS,
    )


@action(
    "get_draft",
    "The editable draft of a workflow (created from the active version on first edit)",
    "GET",
    "/api/workflows/{workflow_id}/draft",
)
def get_draft(f: Factory, workflow_id: str) -> DraftView:
    w = f.workflows[workflow_id]
    base, doc, stamp = w.draft.get()
    active = w.active_version()
    return DraftView(
        workflow_id=workflow_id,
        base_version=base,
        active_version=active,
        stale=base != active,
        next_version=max(i.version for i in w.versions()) + 1,
        dirty=w.draft.dirty(),
        updated_at=stamp,
        template=doc.template,
        problems=w.draft.problems(),
        warnings=w.draft.warnings(),
        skill_updates=w.draft.skill_updates(),
        stations=_station_views_for(doc),
        agents=_agent_views(f, doc),
        docs=list(doc.docs.values()),
        spec_review=doc.spec_review,
        decisions=doc.decisions,
        decision_constraints=dict(doc.decision_constraints),
        ci_fix=doc.ci_fix,
        pr_feedback=doc.pr_feedback,
        learn_from_runs=doc.learn_from_runs,
        eval_gate=doc.eval_gate,
        evals=doc.evals,
        works_on=doc.works_on,
        kinds=list(doc.kinds),
        scope=list(doc.scope),
        span=_span(f, doc),
        preset=tpl.preset_of(doc, w.standard(doc.works_on)),
        presets=[p.id for p in tpl.presets_for(doc)],
        evaluable="new" in doc.kinds,
        entry=[_entry_view(e) for e in doc.entry],
    )


def _span(f: Factory, doc: WorkflowDoc) -> list[str]:
    try:
        return doc.scope_phases(f.workflows.phases)
    except (ValueError, KeyError):  # an invalid scope: publish reports it
        return []


def _entry_view(ref: str) -> EntryArtifactView:
    from agent_factory.engine.handoff import ENGINE_ENTRY

    try:
        key = station_contract.parse_ref(ref).key
    except ValueError:
        key = ref
    return EntryArtifactView(
        ref=ref, key=key, title=tpl.artifact_title(key), by="factory" if key in ENGINE_ENTRY else "your tools"
    )


@action(
    "put_draft_agent",
    "Create or update an agent in the draft",
    "PUT",
    "/api/workflows/{workflow_id}/draft/agents/{agent_id}",
)
def put_draft_agent(f: Factory, workflow_id: str, agent_id: str, body: AgentSpec) -> DraftView:
    if body.id != agent_id:
        raise WorkflowError("agent id in the path and body must match (ids cannot be renamed; duplicate instead)")
    f.workflows[workflow_id].draft.upsert_agent(body)
    return get_draft(f, workflow_id)


@action(
    "duplicate_draft_agent",
    "Copy an agent under a new id",
    "POST",
    "/api/workflows/{workflow_id}/draft/agents/{agent_id}/duplicate",
)
def duplicate_draft_agent(f: Factory, workflow_id: str, agent_id: str, body: DuplicateAgentInput) -> DraftView:
    f.workflows[workflow_id].draft.duplicate_agent(agent_id, body.new_id)
    return get_draft(f, workflow_id)


@action(
    "delete_draft_agent",
    "Delete an agent that no station uses",
    "DELETE",
    "/api/workflows/{workflow_id}/draft/agents/{agent_id}",
)
def delete_draft_agent(f: Factory, workflow_id: str, agent_id: str) -> DraftView:
    f.workflows[workflow_id].draft.delete_agent(agent_id)
    return get_draft(f, workflow_id)


@action(
    "set_station_agent",
    "Choose which agent runs an agent station",
    "PUT",
    "/api/workflows/{workflow_id}/draft/stations/{station_id}/agent",
)
def set_station_agent(f: Factory, workflow_id: str, station_id: str, body: StationAgentInput) -> DraftView:
    f.workflows[workflow_id].draft.set_station_agent(station_id, body.agent)
    return get_draft(f, workflow_id)


@action(
    "add_draft_station",
    "Add a station to the draft's lane (agent station or deterministic check)",
    "POST",
    "/api/workflows/{workflow_id}/draft/stations",
)
def add_draft_station(f: Factory, workflow_id: str, body: AddStationInput) -> DraftView:
    data = body.model_dump(exclude={"position"})
    f.workflows[workflow_id].draft.add_station(WorkflowStation(**data), body.position)
    return get_draft(f, workflow_id)


@action(
    "update_draft_station",
    "Change a station's routes, repair flag, handler or agent (only the sent fields)",
    "PATCH",
    "/api/workflows/{workflow_id}/draft/stations/{station_id}",
)
def update_draft_station(f: Factory, workflow_id: str, station_id: str, body: UpdateStationInput) -> DraftView:
    patch = {k: getattr(body, k) for k in body.model_fields_set}
    f.workflows[workflow_id].draft.update_station(station_id, patch)
    return get_draft(f, workflow_id)


@action(
    "delete_draft_station",
    "Remove a station; routes pointing at it are cleared",
    "DELETE",
    "/api/workflows/{workflow_id}/draft/stations/{station_id}",
)
def delete_draft_station(f: Factory, workflow_id: str, station_id: str) -> DraftView:
    f.workflows[workflow_id].draft.remove_station(station_id)
    return get_draft(f, workflow_id)


# ------------------------------------------------------ builder (ADR-0039 1c) --
@action(
    "get_draft_templates",
    "What each phase box's Add station offers, with what adding each one now would break",
    "GET",
    "/api/workflows/{workflow_id}/draft/templates",
)
def get_draft_templates(f: Factory, workflow_id: str) -> DraftTemplatesView:
    w = f.workflows[workflow_id]
    _, doc, _ = w.draft.get()
    order = f.workflows.phases.ids
    before = w.validate(doc)
    present = {s.type_id() for s in doc.stations} | {
        f"scan:{s.check_name()}" for s in doc.stations if s.resolved_handler() == "scan"
    }
    out: dict[str, list[StationTemplateView]] = {}
    for phase in order:
        views = []
        for t in f.workflows.station_templates.values():
            if not tpl.offered(t, phase, doc):
                continue
            title, hint = t.title_for(doc.works_on)
            tid = t.station.get("type")
            views.append(
                StationTemplateView(
                    id=t.id,
                    title=title,
                    hint=hint,
                    kind=t.kind,
                    source=t.source,
                    control=t.control,
                    present=t.id in present or (t.id.startswith("type:") and tid in present),
                    adds_problems=tpl.added_problems(
                        doc, t, phase, order, w.validate, before, f.workflows.agent_library
                    ),
                )
            )
        out[phase] = views
    return DraftTemplatesView(phases=out)


@action(
    "add_draft_station_from_template",
    "Add a station from a template at the end of a phase box",
    "POST",
    "/api/workflows/{workflow_id}/draft/stations/from-template",
)
def add_draft_station_from_template(f: Factory, workflow_id: str, body: AddFromTemplateInput) -> DraftView:
    template = f.workflows.station_templates.get(body.template)
    if template is None:
        raise WorkflowError(f"unknown station template '{body.template}'")
    f.workflows[workflow_id].draft.add_template(template, body.phase, body.id, f.workflows.agent_library)
    return get_draft(f, workflow_id)


@action(
    "apply_draft_preset",
    "Scope the draft's lane to a preset: stations outside it are removed, its missing controls added",
    "POST",
    "/api/workflows/{workflow_id}/draft/preset",
)
def apply_draft_preset(f: Factory, workflow_id: str, body: PresetInput) -> PresetAppliedView:
    result = f.workflows[workflow_id].draft.apply_preset(
        body.preset, f.workflows.station_templates, f.workflows.agent_library
    )
    return PresetAppliedView(draft=get_draft(f, workflow_id), removed=result.removed, added=result.added)


@action(
    "reorder_draft_stations",
    "Set the lane order (every station id exactly once)",
    "PUT",
    "/api/workflows/{workflow_id}/draft/stations/order",
)
def reorder_draft_stations(f: Factory, workflow_id: str, body: ReorderStationsInput) -> DraftView:
    f.workflows[workflow_id].draft.reorder_stations(body.order)
    return get_draft(f, workflow_id)


@action(
    "put_draft_doc", "Create or update a reference document", "PUT", "/api/workflows/{workflow_id}/draft/docs/{doc_id}"
)
def put_draft_doc(f: Factory, workflow_id: str, doc_id: str, body: RefDoc) -> DraftView:
    if body.id != doc_id:
        raise WorkflowError("doc id in the path and body must match")
    f.workflows[workflow_id].draft.upsert_doc(body)
    return get_draft(f, workflow_id)


@action(
    "delete_draft_doc",
    "Delete a reference document no agent uses",
    "DELETE",
    "/api/workflows/{workflow_id}/draft/docs/{doc_id}",
)
def delete_draft_doc(f: Factory, workflow_id: str, doc_id: str) -> DraftView:
    f.workflows[workflow_id].draft.delete_doc(doc_id)
    return get_draft(f, workflow_id)


@action(
    "publish_draft",
    "Validate the draft and publish it as the next active version",
    "POST",
    "/api/workflows/{workflow_id}/draft/publish",
    status_code=201,
)
async def publish_draft(f: Factory, workflow_id: str, body: PublishInput) -> WorkflowVersionInfo:
    """With an evaluation gate (ADR-0025) the new version is evaluated against the active
    one: `block` keeps it a candidate until it passes; `warn` activates it and reports."""
    from agent_factory import evals
    from agent_factory.engine.preflight import PreflightFailed

    w = f.workflows[workflow_id]
    base, doc, _ = w.draft.get()
    # evaluations build new products: without a new-product blueprint there is nothing to evaluate on
    gate = doc.eval_gate if doc.evals and f.cfg.eval_blueprint(doc.works_on) else "off"
    before = w.active_version()
    if gate != "off" and base == before and settings_only(w.get(before), doc):
        # who decides, whether a person reviews, learning: no agent prompt or station changes, and the
        # evaluations answer every question themselves, so they would measure nothing (ADR-0045)
        gate = "off"
    who = current_identity().user
    info = w.draft.publish(f"{body.note} (by {who})", activate=gate != "block")
    if gate == "off":
        return info
    try:
        await _gate(f, workflow_id, "product")
        e = evals.start(f.manager, workflow_id, info.version, who, trigger="publish", baseline=before)
        note = f"evaluation {e.id} running against version {before}"
    except (FactoryError, PreflightFailed) as exc:
        note = f"evaluation not started: {exc}"
        evals.record_not_started(f.manager, workflow_id, info.version, who, str(exc))
    return info.model_copy(update={"evaluation": note})


SETTINGS_ONLY = {
    "spec_review",
    "decisions",
    "decision_constraints",
    "ci_fix",
    "pr_feedback",
    "learn_from_runs",
    "eval_gate",
    "evals",
}


def settings_only(active: Any, draft: Any) -> bool:
    """True when a draft differs from the active version only in lane settings that no evaluation
    measures: who answers the design questions, the spec review gate, who starts a CI fix or an answer to
    feedback, learning and the gate itself."""
    a, d = active.model_dump(exclude=SETTINGS_ONLY), draft.model_dump(exclude=SETTINGS_ONLY)
    return a == d


@action("discard_draft", "Throw the draft away", "DELETE", "/api/workflows/{workflow_id}/draft")
def discard_draft(f: Factory, workflow_id: str) -> DraftView:
    f.workflows[workflow_id].draft.discard()
    return get_draft(f, workflow_id)


# ------------------------------------------------------------- integrations --
@action(
    "get_delivery",
    "Delivery integrations and environments, with a live readiness check of each integration",
    "GET",
    "/api/integrations",
)
async def get_delivery(f: Factory) -> DeliveryView:
    providers = f.manager.providers
    envs = f.cfg.environments
    # readiness comes from the preflight checks (cached; POST /api/preflight re-runs them)
    checks: dict[str, ReadinessView] = {}
    for view in await get_preflight(f):
        for c in view.checks:
            if c.integration:
                checks[c.integration] = ReadinessView(state=c.state, reasons=c.reasons)
    integrations = []
    for name, p in providers.integrations.items():
        ready = checks.get(name) or ReadinessView(state="unknown", reasons=["not used by any blueprint"])
        integrations.append(
            IntegrationView(
                id=name,
                provider=p.kind,
                capabilities=sorted(p.capabilities),
                settings=dict(f.cfg.integrations[name].settings),
                auth=_auth_label(f.cfg.integrations[name].auth),
                readiness=ready,
                used_by=[e for e, env in envs.items() if name in env.model_dump().values()],
            )
        )
    environments = [
        EnvironmentView(
            name=e,
            bindings=env.model_dump(),
            blueprints=[pl for pl, cfg in f.cfg.blueprints.items() if cfg.environment == e and cfg.target == "new"],
        )
        for e, env in envs.items()
    ]
    return DeliveryView(integrations=integrations, environments=environments)


# ------------------------------------------------------------------ skills --
@action("list_skills", "Skills agents can use: built-in and imported from GitHub", "GET", "/api/skills")
def list_skills(f: Factory) -> list[SkillInfo]:
    lib = f.workflows.library
    imported = [_skill_info(r) for r in lib.imported()] if lib else []
    return _installed_skills(f.workflows.skills_dir) + imported


def _skill_info(r: SkillRecord) -> SkillInfo:
    return SkillInfo(
        name=r.name,
        description=r.description[:300],
        source="github",
        repo=r.repo,
        path=r.path,
        ref=r.ref,
        sha=r.sha,
        scripts=r.scripts,
        installed_at=r.installed_at,
    )


def _library(f: Factory) -> SkillLibrary:
    if f.workflows.library is None:
        raise SkillError("skill imports are not enabled")
    return f.workflows.library


def _fetch_skill(f: Factory, repo: str, path: str, ref: str) -> Fetched:
    try:
        return fetch_dir(repo, path, ref, f.manager.secrets.resolve_optional(f.cfg.skills_github_token_ref))
    except GitHubError as exc:
        raise SkillError(str(exc)) from exc


@action(
    "preview_skill",
    "Fetch a skill folder from GitHub for review: files, scripts, diff to the installed commit",
    "POST",
    "/api/skills/preview",
)
def preview_skill(f: Factory, body: SkillSourceInput) -> SkillPreview:
    fetched = _fetch_skill(f, body.repo, body.path, body.ref)
    try:
        return _library(f).preview(fetched)
    finally:
        fetched.cleanup()


@action(
    "install_skill",
    "Install (or update to) the reviewed commit of a GitHub skill",
    "POST",
    "/api/skills/install",
)
def install_skill(f: Factory, body: InstallSkillInput) -> SkillInfo:
    fetched = _fetch_skill(f, body.repo, body.path, body.sha)  # exactly the reviewed commit
    try:
        fetched.ref = body.ref  # remember what to follow for update checks
        rec = _library(f).install(fetched, body.accept_scripts)
    finally:
        fetched.cleanup()
    return _skill_info(rec)


@action("get_skill", "An imported skill: files, installed commits and users", "GET", "/api/skills/{name}")
def get_skill(f: Factory, name: str) -> SkillDetail:
    lib = _library(f)
    rec = lib.get(name)
    return SkillDetail(
        skill=_skill_info(rec),
        files=rec.files,
        versions=[
            SkillVersionInfo(sha=v.sha, ref=v.ref, installed_at=v.installed_at, current=v.sha == rec.sha)
            for v in lib.versions(name)
        ],
        used_by=f.workflows.skill_users(name),
    )


@action(
    "check_skill_update",
    "Fetch the latest commit of the skill's ref and diff it against the installed one",
    "POST",
    "/api/skills/{name}/check-update",
)
def check_skill_update(f: Factory, name: str) -> SkillPreview:
    rec = _library(f).get(name)
    return preview_skill(f, SkillSourceInput(repo=rec.repo, path=rec.path, ref=rec.ref))


@action(
    "remove_skill",
    "Remove an imported skill from the picker (blocked while a workflow uses it)",
    "DELETE",
    "/api/skills/{name}",
)
def remove_skill(f: Factory, name: str) -> list[SkillInfo]:
    users = f.workflows.skill_users(name)
    if users:
        raise SkillError(f"skill '{name}' is used by workflows {users}; remove it from their agents and publish first")
    _library(f).remove(name)
    return list_skills(f)


def _installed_skills(skills_dir: Path) -> list[SkillInfo]:
    out = []
    for skill in sorted(skills_dir.glob("*/SKILL.md")):
        text = skill.read_text()
        m = re.search(r"^description:\s*(?:>-?\s*\n)?(.+?)(?:\n[a-z_-]+:|\n---)", text, re.DOTALL | re.MULTILINE)
        desc = " ".join(m.group(1).split()) if m else ""
        name = skill.parent.name
        out.append(SkillInfo(name=name, description=desc[:300]))
    return out


# --------------------------------------------------------------- adapters --
def endpoint_for(spec: ActionSpec, f: Factory) -> Callable[..., Any]:
    """Wrap an action as a FastAPI endpoint: same function, factory injected."""
    sig = inspect.signature(spec.fn)
    params = list(sig.parameters.values())[1:]  # drop `f`

    async def endpoint(**kwargs: Any) -> Any:
        # async so actions run on the event loop (they may schedule engine tasks)
        result = spec.fn(f, **kwargs)
        return await result if inspect.isawaitable(result) else result

    endpoint.__signature__ = sig.replace(parameters=params)  # type: ignore[attr-defined]
    endpoint.__name__ = spec.name
    endpoint.__doc__ = spec.description
    return endpoint


def agent_tools_server(f: Factory) -> Any:
    """Expose agent_tool actions as an in-process MCP server for the Agent SDK."""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    tools = []
    for spec in REGISTRY.values():
        if not spec.agent_tool:
            continue
        body_model: type[BaseModel] = inspect.signature(spec.fn).parameters["body"].annotation
        if isinstance(body_model, str):
            body_model = globals()[body_model]

        def make(spec: ActionSpec = spec, model: type[BaseModel] = body_model) -> Any:
            @tool(spec.name, spec.description, model.model_json_schema())
            async def handler(args: dict[str, Any]) -> dict[str, Any]:
                try:
                    out = spec.fn(f, body=model.model_validate(args))
                    text = out.model_dump_json() if isinstance(out, BaseModel) else str(out)
                    return {"content": [{"type": "text", "text": text}]}
                except Exception as exc:  # noqa: BLE001
                    return {"content": [{"type": "text", "text": f"error: {exc}"}], "is_error": True}

            return handler

        tools.append(make())
    return create_sdk_mcp_server(name="factory", version="1.0.0", tools=tools)


from agent_factory import decision_actions as _decision_actions  # noqa: E402, F401 - registers its actions


# ------------------------------------------------------------- report packs (phase D) --
@action(
    "list_report_packs",
    "The reports this edition can render from sealed evidence (the compliance pack in the enterprise edition; "
    "none in core)",
    "GET",
    "/api/report-packs",
)
def list_report_packs(f: Factory) -> list[ReportPackView]:
    from agent_factory import extensions

    return [ReportPackView(id=str(p.id), title=str(p.title)) for p in extensions.active().report_packs]


@action(
    "download_change_report",
    "Render a report pack (e.g. compliance) from a change's sealed evidence, after verifying the seal's hashes and "
    "signature; a zip of the report files. Never written into the evidence folder; the product's creator, its "
    "owner or an admin",
    "GET",
    "/api/changes/{change_id}/reports/{pack_id}",
)
def download_change_report(f: Factory, change_id: str, pack_id: str) -> Response:
    import zipfile

    from agent_factory import extensions

    change = f.store.get_change(change_id)
    if not change:
        raise FactoryError("change not found")
    _may_steer(f, change.product_id)
    pack = next((p for p in extensions.active().report_packs if str(p.id) == pack_id), None)
    if pack is None:
        raise InvalidRequestError(f"no report pack {pack_id!r} in this edition")
    seal = evidence.latest_seal(f.store, change_id)
    if seal is None:
        raise InvalidRequestError("no sealed evidence yet: it is sealed when the change stops")
    data_dir = f.manager.ws.data_dir
    folder = data_dir / "artifacts" / change_id
    with tempfile.TemporaryDirectory(prefix="report-") as tmp:
        import shutil

        from agent_factory import signing

        snapshot = Path(tmp) / "evidence"
        if not folder.is_dir() or folder.is_symlink():
            raise InvalidRequestError("the sealed evidence folder is unavailable")
        shutil.copytree(
            folder, snapshot, ignore=lambda src, names: [name for name in names if (Path(src) / name).is_symlink()]
        )
        verified = evidence.verify(snapshot, seal.get("sha256"), seal.get("signed_by"), signing.trusted_keys(data_dir))
        if not verified.intact:
            raise InvalidRequestError("the sealed evidence doesn't verify: a report is never built from it")
        if not verified.signed:
            (snapshot / evidence.SIGNATURE).unlink(missing_ok=True)
        try:
            files = pack.render(snapshot)
        except PermissionError as exc:  # the licence lapsed while running
            raise InvalidRequestError(str(exc)) from exc
    fd, out = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in sorted(files.items()):
            if "/" in name or name.startswith("."):
                continue  # a pack names flat files only
            z.writestr(name, data)
        z.writestr("evidence-manifest.sha256", f"{seal['sha256']}\n")
    return FileResponse(
        out,
        media_type="application/zip",
        filename=f"{pack_id}-{change_id}.zip",
        background=BackgroundTask(os.unlink, out),
    )


@action(
    "get_factory_settings",
    "What the factory is set to (UI-44), for its admins: approved fields only, where each value came from (the "
    "shipped default or config.local.yaml), and for credentials only whether they are configured",
    "GET",
    "/api/factory-settings",
)
def get_factory_settings(f: Factory) -> FactorySettingsView:
    from agent_factory import settings_view
    from agent_factory.telemetry import factory_id

    if not current_identity().is_admin:  # also refused by the identity middleware in gateway mode
        raise PermissionError("admin role required")
    local = f.cfg.local_overrides
    sections = settings_view.view(f.cfg, local, lambda ref: f.manager.secrets.available(ref)[0])
    return FactorySettingsView(
        factory_id=factory_id(f.store),
        sections=[SettingSection.model_validate(s) for s in sections],
        local_override=bool(local),
    )


@action(
    "get_scope",
    "Which factory this request is about (UI plan, 'Factory scope'): decided by the server, never by the browser. "
    "The UI keys its caches to it and clears them when it changes",
    "GET",
    "/api/scope",
)
def get_scope(f: Factory) -> dict[str, str]:
    from agent_factory.telemetry import factory_id

    return {"factory_id": factory_id(f.store)}


# ------------------------------------------------------------- telemetry (O4–O6) --
def _telemetry_view(f: Factory, product: Product) -> TelemetryView:
    from agent_factory.telemetry import backends, egress

    t = product.telemetry or TelemetrySettings()
    apis = {m.api for m in egress.MECHANISMS.values() if m.api}
    p = egress.plan(t, apis, f.cfg.telemetry.supported_for_production)
    if t.mode == "off":
        status, enforced = "Telemetry is off: nothing leaves the product's namespace", "not_set_up"
    elif not p.ok:
        status, enforced = f"Not deployable as set: {p.refusal}", "not_set_up"
    else:
        where = "a debug exporter (nothing leaves)" if t.mode == "bundled" and not t.endpoint else (t.endpoint or "")
        enforced = p.tier if p.tier != "none" else "enforced"
        status = f"{'Bundled collector' if t.mode == 'bundled' else 'Your collector'} → {where}"
        if p.tier == "unenforced":
            status += " · telemetry egress not enforced"
        elif p.tier == "preview":
            status += " · egress enforcement in preview"
        test = product.telemetry_test
        if test is not None:
            status += f" · last test: {test.stage.replace('_', ' ')}"
    return TelemetryView(
        settings=t,
        mechanisms=[m for m in egress.MECHANISMS],
        backends=list(backends.BACKENDS),
        status=status,
        enforced=enforced,  # type: ignore[arg-type]
        last_test=product.telemetry_test,
        last_real_data_at=product.telemetry_real_data_at,
    )


@action(
    "get_telemetry",
    "Where the product's logs, metrics and traces go (telemetry O6): its settings (references only), the "
    "mechanisms and backends offered, the status line, the last Test connection and the last real data",
    "GET",
    "/api/products/{product_id}/telemetry",
)
def get_telemetry(f: Factory, product_id: str) -> TelemetryView:
    return _telemetry_view(f, _live_product(f, product_id))


@action(
    "set_telemetry",
    "Set where the product's telemetry goes (off, your collector, or a bundled one) and how its egress is "
    "enforced; it takes effect at the next deploy, which proves the egress live",
    "PUT",
    "/api/products/{product_id}/telemetry",
)
def set_telemetry(f: Factory, product_id: str, body: TelemetryInput) -> TelemetryView:
    from agent_factory.telemetry import egress

    _may_steer(f, product_id)
    product = _live_product(f, product_id)
    by = current_identity().user
    t = TelemetrySettings(**body.model_dump(), set_by=by, at=datetime.now(UTC))
    # every check that doesn't depend on the cluster: which APIs it serves is read at deploy (fail closed there)
    p = egress.plan(t, {m.api for m in egress.MECHANISMS.values() if m.api}, f.cfg.telemetry.supported_for_production)
    if not p.ok:
        raise InvalidRequestError(p.refusal)
    product.telemetry = t
    product.telemetry_test = None  # a new setting has not been tested
    f.store.save_product(product)
    if product.latest_change_id:
        f.store.add_event(
            product.latest_change_id,
            EventKind.decision,
            f"telemetry set to {t.mode} by {by}; it takes effect at the next deploy",
            station="operate",
            data={"telemetry": {"mode": t.mode, "mechanism": t.egress.enforcement, "tier": p.tier}},
        )
    return _telemetry_view(f, product)


@action(
    "test_telemetry",
    "Test connection (telemetry O6): send a test record the way the app does and follow it hop by hop; "
    "'Verified at destination' only when the backend's own query finds it for this factory and product",
    "POST",
    "/api/products/{product_id}/telemetry/test",
)
async def test_telemetry(f: Factory, product_id: str) -> TelemetryView:
    from agent_factory.telemetry import backends, connection, factory_id

    _may_steer(f, product_id)
    product = _live_product(f, product_id)
    ops = f.manager.operations
    ctx = ops.ctx(product, quiet=True)
    deploy = ctx.providers.deploy
    image = f.cfg.telemetry.probe_image
    t = product.telemetry

    async def send(script: str) -> tuple[int, str]:
        if not image or not hasattr(deploy, "kube"):
            return 1, "no pinned probe image (telemetry.probe_image), or a deploy target without kubectl"
        name = f"af-telemetry-test-{uuid.uuid4().hex[:8]}"
        overrides = {
            "spec": {
                "automountServiceAccountToken": False,
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": 65534,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "containers": [
                    {
                        "name": name,
                        "image": image,
                        "command": ["sh", "-c", script],
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]},
                        },
                    }
                ],
            }
        }
        args = (
            f"run {name} --image={image} --restart=Never --rm -i --quiet --labels=agent-factory.io/probe=app "
            f"--overrides={json.dumps(json.dumps(overrides))[1:-1]!r} --pod-running-timeout=90s"
        )
        res = await deploy.kube(ctx, args, "telemetry test connection", timeout=150)
        return (0 if res.ok else 1), res.whole() if res.ok else res.output[-2000:]

    adapter = None
    if t is not None and t.backend and t.read_endpoint and t.read_credentials_ref:
        cred = ctx.secret(t.read_credentials_ref, "telemetry read token", "telemetry-readback")
        if cred:
            adapter = backends.make(t.backend, t.read_endpoint, cred)
    evidence = None
    if product.release is not None:
        path = f.manager.ws.data_dir / "artifacts" / product.release.change_id / "telemetry-egress.json"
        if path.is_file():
            try:
                evidence = json.loads(path.read_text())
            except ValueError:
                evidence = None
    fid = factory_id(f.store)
    result = await connection.run(
        t,
        apis=set(),
        production=f.cfg.telemetry.supported_for_production,
        egress_evidence=evidence,
        factory_id=fid,
        product_id=product.id,
        service=product.slug,
        product_release=product.slug[:50],
        ns=deploy.identity(ctx)["namespace"] if hasattr(deploy, "identity") else "",
        send=send,
        backend=adapter,
        sleep=asyncio.sleep,
    )
    product.telemetry_test = result
    if adapter is not None and adapter.isolation is not None:
        product.telemetry_real_data_at = await adapter.last_real(fid, product.id) or product.telemetry_real_data_at
    f.store.save_product(product)
    return _telemetry_view(f, product)


@action(
    "list_old_counter_products",
    "Telemetry O5: live products whose request readings still come from the legacy http_requests_total "
    "series; retiring that counter waits until this list is empty",
    "GET",
    "/api/operations/old-counter",
)
def list_old_counter_products(f: Factory) -> list[str]:
    from agent_factory import operate

    out = []
    for product in f.store.list_products():
        if product.archived_at or product.retirement is not None:
            continue
        if operate.on_old_counter(f.store.list_health_samples(product.id)):
            out.append(product.slug)
    return sorted(out)
