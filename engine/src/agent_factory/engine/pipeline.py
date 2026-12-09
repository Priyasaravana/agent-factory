"""The workflow controller: a deterministic state machine that moves a change through
the configured stations. LLMs work *inside* stations; they never choose the
route. Every transition is persisted, so any run can be resumed or audited.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from agent_factory import blue_green, failures, ledger, pr_loop, rollback, telemetry, validation, waiting
from agent_factory.agents.runner import AgentRunner
from agent_factory.config import Blueprint, FactoryConfig
from agent_factory.engine import handoff
from agent_factory.engine.stations import STATIONS, StationContext, StationResult, Stop, restore_last_healthy
from agent_factory.engine.workflows import WorkflowRegistry
from agent_factory.engine.workspace import Workspace
from agent_factory.executor import Executor
from agent_factory.failures import failure_fingerprint
from agent_factory.gateway import DirectGateway, ModelGateway
from agent_factory.models import (
    AVAILABLE_KINDS,
    AVAILABLE_TARGETS,
    RESUMABLE,
    TARGET_KINDS,
    TERMINAL,
    Change,
    ChangeKind,
    ChangeSource,
    ChangeStatus,
    CreateProductInput,
    EventKind,
    OnboardRepoInput,
    Outcome,
    Pause,
    PrContinuation,
    Product,
    ProductTarget,
    RiskApproval,
    RiskHold,
    RoutedFailure,
    SchemaApproval,
    StationOutcome,
    Validation,
    WorkItem,
)
from agent_factory.providers import Providers
from agent_factory.secret_refs import SecretResolver
from agent_factory.settings import Settings
from agent_factory.state.base import StateStore
from agent_factory.workflow import WorkflowDoc, target_of

if TYPE_CHECKING:
    from agent_factory.sandbox import SandboxManager


class FactoryError(Exception):
    """A request the factory refuses (surfaced as HTTP 409/404)."""


class InvalidRequestError(FactoryError):
    """A request that can never succeed as sent, e.g. a kind of change or target that is
    not available yet (ADR-0030, HTTP 422)."""


class RefusedError(FactoryError):
    """Work the factory never builds: an acceptable-use rule matched (ADR-0027, HTTP 422)."""


# a change in one of these states has stopped: feedback may start the next iteration
# how a hold says production could not be put back on its last healthy release (ADR-0046)
log = logging.getLogger(__name__)
# the seal a cancel or a close starts (`cancel`); shutdown lets it finish rather than cancel it (ADR-0054)
SEAL_TASK = "seal-"
SEAL_SHUTDOWN_SECONDS = 30.0
RESTORE_FAILED = "production was NOT restored to its last healthy release: production needs a person"
FEEDBACK_OPEN = {ChangeStatus.awaiting_feedback, ChangeStatus.held, ChangeStatus.failed, ChangeStatus.cancelled}


def _station_with(flow: WorkflowDoc, handler: str) -> str | None:
    """The first station of the lane that runs `handler`."""
    return next((st.id for st in flow.stations if st.resolved_handler() == handler), None)


def _now() -> datetime:
    return datetime.now(UTC)


def _requester_uid(requested_by: str | None, product: Product) -> str | None:
    """The account id to record beside a change's requester (ADR-0052): the caller's when they are the requester,
    the creator's when the factory starts a change on the creator's behalf, else none (a system requester)."""
    from agent_factory.identity import current_identity

    who = current_identity()
    if requested_by is None or requested_by == who.user:
        return who.uid or None
    if requested_by == product.created_by:
        return product.created_by_uid
    return None


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s or "app")[:40].strip("-")


class ChangeManager:
    def __init__(
        self,
        cfg: FactoryConfig,
        settings: Settings,
        store: StateStore,
        ws: Workspace,
        ex: Executor,
        agents: AgentRunner,
        workflows: WorkflowRegistry,
        providers: Providers | None = None,
        secrets: SecretResolver | None = None,
        sandbox: SandboxManager | None = None,
        gateway: ModelGateway | None = None,
    ) -> None:
        self.cfg, self.settings, self.store = cfg, settings, store
        self.gateway: ModelGateway = gateway or DirectGateway()  # where agents reach the model (ADR-0036)
        self.workflows = workflows
        self.providers = providers or Providers(cfg)
        self.secrets = secrets or SecretResolver(settings)
        self.ws, self.ex, self.agents = ws, ex, agents
        self.sandbox = sandbox  # runs agent-written code (verify) and agent sessions
        from agent_factory.engine.preflight import Preflight

        self.preflight = Preflight(self)  # readiness checks + order gate (ADR-0015)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._evidence_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # a person's production operation on a product (switch back): nothing else starts on that
        # product until it ends (review of #164). product id -> what is happening, for the refusal
        self._product_ops: dict[str, tuple[str, asyncio.Event]] = {}
        from agent_factory.hostclock import SuspendWatcher

        self.host_watcher = SuspendWatcher(self.host_suspended)
        from agent_factory.engine.pr_watch import PrWatcher

        self.pr_watcher = PrWatcher(self)  # follows changes' pull requests on team repos (J3)
        from agent_factory.engine.sources import RepoSources

        self.sources = RepoSources(cfg, store, self.secrets)  # how team repos are reached (ADR-0047)
        from agent_factory.engine.operations import Operations

        self.operations = Operations(self)  # runs and maintains delivered products (J4)
        from agent_factory.engine.retirement import Retirer

        self.retirer = Retirer(self)  # end of life: freeze, export, undeploy, archive, sealed record (J5)
        self._sem = asyncio.Semaphore(cfg.factory.max_concurrent_changes)

    # ------------------------------------------------------------ queries --
    def active_count(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())

    def is_active(self, change_id: str) -> bool:
        t = self._tasks.get(change_id)
        lock = self._evidence_locks.get(change_id)
        return bool((t and not t.done()) or (lock and lock.locked()))

    def host_suspended(self, start: datetime, end: datetime) -> None:
        """The factory host slept (hostclock.py): record it, and tell every active run."""
        from agent_factory.hostclock import human

        self.store.add_host_pause(start, end)
        secs = (end - start).total_seconds()
        for change_id, task in list(self._tasks.items()):
            if task.done() or not self.store.get_change(change_id):
                continue  # finished, or not a change (evaluation and seal tasks)
            self.store.add_event(
                change_id,
                EventKind.decision,
                f"factory host was asleep for {human(secs)} (the computer slept or Docker was paused): "
                "nothing ran, and this time is not counted as agent time",
                data={"host_suspended": {"start": start.isoformat(), "end": end.isoformat(), "seconds": secs}},
            )

    async def shutdown(self) -> None:
        """Stop in-flight changes; they are marked interrupted on next startup. A seal already under way (after a
        cancel or a close) is let finish, within SEAL_SHUTDOWN_SECONDS: the seal publishes atomically at its end
        (ADR-0054), so cancelling it would leave the earlier seal without the stop that a person just recorded."""
        tasks = [t for t in self._tasks.values() if not t.done()]
        seals = [t for t in tasks if t.get_name().startswith(SEAL_TASK)]
        for t in tasks:
            if t not in seals:
                t.cancel()
        if seals:
            _, late = await asyncio.wait(seals, timeout=SEAL_SHUTDOWN_SECONDS)
            from agent_factory.evidence import SEAL_FAILED

            for t in late:
                t.cancel()  # publishing is synchronous, so a cancelled seal leaves the earlier one whole
                change_id = t.get_name().removeprefix(SEAL_TASK)
                reason = "the factory stopped before the evidence was sealed"
                log.warning("evidence seal for %s did not finish before shutdown", change_id)
                self.store.add_event(
                    change_id,
                    EventKind.decision,
                    f"evidence not sealed: {reason}",
                    data={SEAL_FAILED: {"reason": reason, "signer": "shutdown"}},
                )  # so the change offers Seal again (`evidence.seal_problem`)
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ products ---
    def screen(self, text: str, what: str) -> None:
        """Refuse abuse apps before anything is built (ADR-0027). Every refusal is
        appended to `audit/refusals.jsonl` with the matched rule; nothing else is stored."""
        import json

        from agent_factory import risk
        from agent_factory.identity import current_identity

        extra = [risk.AupRule(r.id, r.title, r.pattern, r.unless) for r in self.cfg.change_risk.acceptable_use]
        refusal = risk.screen_request(text, extra)
        if refusal is None:
            return
        audit = self.ws.data_dir / "audit"
        audit.mkdir(parents=True, exist_ok=True)
        entry = {
            "at": _now().isoformat(),
            "by": current_identity().user,
            "what": what,
            "rule": refusal.rule,
            "title": refusal.title,
            "matched": refusal.matched,
        }
        with (audit / "refusals.jsonl").open("a") as fh:
            fh.write(json.dumps(entry) + "\n")
        raise RefusedError(refusal.message())

    def create_product(self, data: CreateProductInput) -> Product:
        line = self.cfg.blueprints.get(data.blueprint)
        if not line:
            raise FactoryError(f"unknown blueprint '{data.blueprint}'")
        if data.target not in AVAILABLE_TARGETS:
            raise InvalidRequestError(f"target '{data.target}' is not available yet")
        if data.target != ProductTarget.new or line.target != "new":
            raise InvalidRequestError(
                "an existing repository is onboarded with its URL (POST /api/repos), not built from a blueprint"
            )
        self.screen(f"{data.title}\n{data.requirements}", "product")
        slug = self._free_slug(slugify(data.title))
        node_port = host_port = None
        if self.uses_node_ports(data.blueprint):
            free = self.usable_node_ports(data.blueprint)
            if not free:
                raise FactoryError("no free app port: archive a product you no longer need (see config node_ports)")
            node_port = free[0]
            host_port = self.settings.app_host_port_base + line.node_ports.index(node_port)
        product = Product(
            id=uuid.uuid4().hex[:12],
            title=data.title,
            requirements=data.requirements,
            blueprint=data.blueprint,
            slug=slug,
            requirements_format=data.requirements_format,
            target=data.target,
            created_at=_now(),
            node_port=node_port,
            host_port=host_port,
            pack=line.pack_binding.source if line.pack_binding else None,
        )
        return self.store.create_product(product)

    def _free_slug(self, base: str) -> str:
        taken = {o.slug for o in self.store.list_products()}
        slug, n = base, 2
        while slug in taken:
            slug, n = f"{base}-{n}", n + 1
        return slug

    def onboard_repo(self, data: OnboardRepoInput) -> Product:
        """An existing repository becomes a product with target `repo` (ADR-0031). Nothing
        is cloned yet: the first change (an assessment) clones it read-only."""
        from agent_factory.repo_sources import SourceError

        bp = self.cfg.existing_repos.blueprint
        line = self.cfg.blueprints.get(bp)
        if not line or line.target != "repo":
            raise FactoryError(f"existing_repos.blueprint '{bp}' is not a blueprint with target: repo")
        try:
            ref, source = self.sources.for_url(data.repo_url, data.source)
        except SourceError as exc:
            raise InvalidRequestError(str(exc)) from exc
        same = [
            p
            for p in self.store.list_products()
            if p.target == ProductTarget.repo
            and not p.archived_at
            and (p.repo_url or "").lower() == ref.web_url.lower()
        ]
        if same:
            raise FactoryError(f"{ref.slug} is already onboarded as '{same[0].title}': assess it again from there")
        title = data.title or ref.slug
        self.screen(f"{title}\n{data.notes or ''}", "repo")
        product = Product(
            id=uuid.uuid4().hex[:12],
            title=title,
            requirements=data.notes or f"Assess {ref.web_url}",
            blueprint=bp,
            target=ProductTarget.repo,
            slug=self._free_slug(slugify(f"{ref.owner}-{ref.name}")),
            created_at=_now(),
            repo_url=ref.web_url,
            repo_ref=data.branch,
            repo_source=source.id,
        )
        return self.store.create_product(product)

    def free_node_ports(self, blueprint: str) -> list[int]:
        """App ports not held by a live (non-archived) order of this blueprint."""
        line = self.cfg.blueprints[blueprint]
        used = {o.node_port for o in self.store.list_products() if not o.archived_at}
        return [p for p in line.node_ports if p not in used]

    def uses_node_ports(self, blueprint: str) -> bool:
        """Local kind needs one node port per app; an ingress-based target does not (ADR-0026);
        an existing repo deploys nothing (ADR-0031)."""
        if self.cfg.blueprints[blueprint].target == "repo":
            return False
        deploy = self.providers.for_blueprint(blueprint).deploy
        return bool(getattr(deploy, "uses_node_ports", True))

    def usable_node_ports(self, blueprint: str) -> list[int]:
        """Free app ports that the local cluster actually maps (older clusters map fewer)."""
        mapped = self.preflight.mapped_node_ports
        return [p for p in self.free_node_ports(blueprint) if mapped is None or p in mapped]

    async def switch_back(self, product_id: str, by: str, reason: str) -> Product:
        """A person switches users back to the kept colour (asked by Saravana 2026-11-06): the colour
        that served before the last blue/green release is still running, so this is the instant way
        back. Same path as promote: the release with both colours, users sent to the kept one, then
        the read-only checks on production; if they fail, users go straight back to the colour they
        were on and nothing is recorded as healthy. Done, the kept colour's change is the product's
        healthy release and the switch is a verified rollback (Ready for counts it). Never while a
        change to the product runs."""
        product = self.store.get_product(product_id)
        if product is None:
            raise FactoryError("product not found")
        if product.archived_at:
            raise InvalidRequestError("the product is archived: nothing runs")
        self._refuse_while_busy(product.id)
        changes = self.store.list_changes(product.id)
        if any(self.is_active(c.id) and c.status not in FEEDBACK_OPEN for c in changes):
            raise InvalidRequestError("a change to this product is in progress: wait for it, or cancel it, first")
        # held from here until the release is saved, with no await before it: another switch back, a new
        # iteration, an archive or a resume can't start in between (review of #164)
        done = asyncio.Event()
        self._product_ops[product.id] = ("users are being switched back", done)
        try:
            return await self._switch_back(product, changes, by, reason)
        finally:
            self._product_ops.pop(product.id, None)
            done.set()

    async def _switch_back(self, product: Product, changes: list[Change], by: str, reason: str) -> Product:
        if product.release is None:
            raise InvalidRequestError("nothing has been released yet")
        reason = " ".join(reason.split())
        live_change = self.store.get_change(product.release.change_id) or (changes[0] if changes else None)
        if live_change is None:
            raise InvalidRequestError("nothing has been released yet")
        providers = self.providers.for_blueprint(product.blueprint)
        deploy_p = providers.deploy
        if not callable(getattr(deploy_p, "layout", None)) or not callable(getattr(deploy_p, "deploy_colors", None)):
            raise InvalidRequestError("this product's deploy target doesn't run two colours")
        flow = self.workflows[live_change.workflow_id or ""].get(live_change.workflow_version)
        ctx = StationContext(
            self.cfg, self.settings, self.store, self.ws, self.ex, self.agents, product, live_change,
            self.ws.change_dir(live_change.id), "switch-back", flow,
        )  # fmt: skip
        ctx.providers = providers
        ctx.secrets = self.secrets
        if self.sandbox is not None:
            # the read-only checks run where a station's do: in a sandbox, through the egress proxy (the
            # way users' traffic arrives); without it they ran in the engine's container, where the app's
            # host is its own loopback (Plant watering, 2026-11-06: "couldn't connect" in 10 ms)
            ctx.untrusted_ex = self.sandbox.executor(live_change.id, "switch-back", ctx.pack_egress)
        try:
            return await self._switch_colours(ctx, product, changes, live_change, deploy_p, by, reason)
        finally:
            if self.sandbox is not None:
                await self.sandbox.remove_change(live_change.id)  # the delivered change's sandbox is gone again

    async def _switch_colours(  # noqa: PLR0913 - the switch back's working set
        self,
        ctx: StationContext,
        product: Product,
        changes: list[Change],
        live_change: Change,
        deploy_p: Any,
        by: str,
        reason: str,
    ) -> Product:
        current, problem = await deploy_p.layout(ctx)  # type: ignore[attr-defined]
        if problem or current is None:
            raise InvalidRequestError(
                f"can't tell what production runs, so nothing is switched: {problem or 'nothing'}"
            )
        if current.strategy != blue_green.BLUE_GREEN:
            raise InvalidRequestError("production runs in place: there is no kept colour to switch back to")
        kept = blue_green.other(current.live)
        image = current.images.get(kept)
        if not image:
            raise InvalidRequestError(f"no {kept} release is kept: the first blue/green release has nothing behind it")
        kept_change = next(
            (
                c
                for c in sorted(changes, key=lambda c: c.iteration, reverse=True)
                if c.id != live_change.id and c.deployed is not None and c.deployed.image == image
            ),
            None,
        )
        who = f"iteration {kept_change.iteration}" if kept_change else image
        self.store.add_event(
            live_change.id,
            EventKind.decision,
            f"switching users back from {current.live} to {kept} ({who}), asked by {by}"
            + (f": {reason}" if reason else ""),
            station="switch-back",
            data={"switch_back": {"from": current.live, "to": kept, "image": image, "by": by, "reason": reason}},
        )
        switched = await deploy_p.deploy_colors(ctx, kept, current.images, check=kept)  # type: ignore[attr-defined]
        if not switched.ok:
            # the release may have moved users before its check failed: put them back where they were,
            # as the failed-check path below does (review of #164)
            undo = await deploy_p.deploy_colors(ctx, current.live, current.images, check=current.live)  # type: ignore[attr-defined]
            back = (
                f"users are on {current.live} again"
                if undo.ok
                else f"putting users back on {current.live} ALSO failed: check production now"
            )
            self.store.add_event(
                live_change.id,
                EventKind.decision,
                f"switch back to {kept} failed ({switched.summary}): {back}",
                station="switch-back",
                data={
                    "rollback": {"ok": False, "manual": True, "detail": switched.detail[-1500:]},
                    "switch": {"to": current.live, "ok": undo.ok},
                },
            )
            raise FactoryError(f"switch back to {kept} failed ({switched.summary}): {back}")
        from agent_factory.engine.stations import _read_only_checks

        if failed := await _read_only_checks(ctx, f"production after switching back to {kept}"):
            undo = await deploy_p.deploy_colors(ctx, current.live, current.images, check=current.live)  # type: ignore[attr-defined]
            back = (
                f"users are on {current.live} again"
                if undo.ok
                else f"switching users back to {current.live} ALSO failed"
            )
            self.store.add_event(
                live_change.id,
                EventKind.decision,
                f"{kept} failed its checks after the switch back ({failed.summary}): {back}",
                station="switch-back",
                data={"rollback": {"ok": False, "manual": True}, "switch": {"to": current.live, "ok": undo.ok}},
            )
            raise FactoryError(f"{kept} failed its checks after the switch back: {back}")
        revision, digest = switched.data.get("revision"), switched.data.get("digest")
        before = product.release
        if before is None:  # checked before the switch; the type checker can't see across the call
            raise InvalidRequestError("nothing has been released yet")
        product.release = before.model_copy(
            update={
                "change_id": kept_change.id if kept_change else before.change_id,
                "iteration": kept_change.iteration if kept_change else before.iteration,
                "image": image,
                "revision": revision if isinstance(revision, int) else None,
                "digest": digest if isinstance(digest, str) else None,
                "color": kept,
                "at": _now(),
            }
        )
        self.store.save_product(product)
        done = {
            "ok": True, "manual": True, "by": by, "reason": reason, "from": current.live, "to": kept,
            "image": image, "revision": product.release.revision, "digest": product.release.digest,
        }  # fmt: skip
        for c in {live_change.id, *([kept_change.id] if kept_change else [])}:
            self.store.add_event(
                c, EventKind.decision,
                f"users switched back from {current.live} to {kept} ({who}) by {by}; production checks passed. "
                f"{current.live} keeps running until the next release",
                station="switch-back", data={"rollback": done},
            )  # fmt: skip
        return product

    async def archive(self, product_id: str, by: str) -> Product:
        """Remove the product's app from its deploy target and free its port. The
        product repo, runs, events and feedback are kept; no new iterations."""
        product = self.store.get_product(product_id)
        if not product:
            raise FactoryError("product not found")
        if product.archived_at:
            return product
        self._refuse_while_busy(product.id)
        changes = self.store.list_changes(product.id)
        # a stopped run may still be finishing post-run work (retro, evidence seal);
        # that never blocks the next iteration
        if any(self.is_active(r.id) and r.status not in FEEDBACK_OPEN for r in changes):
            raise FactoryError("a change to this product is in progress: cancel it first")
        latest = (
            self.store.get_change(product.latest_change_id)
            if product.latest_change_id
            else (changes[0] if changes else None)
        )
        if latest is not None and product.target == ProductTarget.repo:
            if self.sandbox is not None:
                for r in changes:
                    await self.sandbox.remove_change(r.id)
            self.store.add_event(
                latest.id,
                EventKind.decision,
                f"product archived by {by}: an existing repo, nothing was deployed",
                station="archive",
                data={"archived_by": by},
            )
        elif latest is not None:
            for c in changes:  # the temporary environments first (ADR-0046 slice 2)
                if validation.live(c) is not None and not await self.remove_validation(c, product):
                    raise FactoryError(
                        f"archive stopped: the temporary environment of iteration {c.iteration} could not be removed"
                    )
            ctx = StationContext(
                self.cfg,
                self.settings,
                self.store,
                self.ws,
                self.ex,
                self.agents,
                product,
                latest,
                self.ws.change_dir(latest.id),
                "archive",
                self.workflows[latest.workflow_id or ""].get(latest.workflow_version),
            )
            ctx.providers = self.providers.for_blueprint(product.blueprint)
            res = await ctx.providers.deploy.undeploy(ctx)
            if not res.ok:
                raise FactoryError(f"archive stopped: {res.summary}\n{res.detail}")
            if self.sandbox is not None:
                for r in changes:
                    await self.sandbox.remove_change(r.id)
            self.store.add_event(
                latest.id,
                EventKind.decision,
                f"product archived by {by}: {res.summary}"
                + (f"; app port {product.host_port} freed" if product.host_port else ""),
                station="archive",
                data={"archived_by": by, "app_url": product.app_url},
            )
        product.archived_at, product.archived_by = _now(), by
        if product.target != ProductTarget.repo:
            product.app_url = None
        self.store.save_product(product)
        return product

    def start_change(
        self,
        product: Product,
        change_request: str | None = None,
        version: int | None = None,
        *,
        workflow_id: str | None = None,
        kind: ChangeKind | None = None,
        source: ChangeSource = ChangeSource.ui,
        requested_by: str | None = None,
        requested_by_uid: str | None = None,
        provided: dict[str, dict[str, Any]] | None = None,
        continues: PrContinuation | None = None,
    ) -> Change:
        """Start a change to a product (ADR-0030). The kind defaults to `new` for the
        first change and `feature` after it; the requester to the signed-in user. `provided`:
        entry artifacts from the org's own tools, by key (ADR-0039 §5). `continues`: a CI fix that
        continues another change's pull request (`fix_ci`, J3). `requested_by_uid`: the requester's account id
        when the factory starts a change on someone's behalf (a continuation started by itself), else worked out
        from the caller (`_requester_uid`)."""
        from agent_factory.identity import current_identity

        if product.retirement is not None:
            raise FactoryError(
                "this product is retired: nothing new starts on it"
                if product.retirement.done
                else "this product is being retired: nothing new starts on it"
            )
        if product.archived_at:
            raise FactoryError("this product is archived: create a new product instead")
        self._refuse_while_busy(product.id)
        changes = self.store.list_changes(product.id)
        # a stopped run may still be finishing post-run work (retro, evidence seal);
        # that never blocks the next iteration
        if any(self.is_active(r.id) and r.status not in FEEDBACK_OPEN for r in changes):
            raise FactoryError("a change to this product is already in progress")
        first, later = TARGET_KINDS[product.target]
        kind = kind or (later[0] if changes else first)
        if kind not in AVAILABLE_KINDS:
            raise InvalidRequestError(f"'{kind}' changes are not available yet")
        allowed = later if changes else (first,)
        if kind not in allowed:
            raise InvalidRequestError(
                f"a {'later' if changes else 'first'} change to this product can be: {', '.join(allowed)}"
            )
        now = _now()
        wid = workflow_id or self.lane_for(product, kind)
        version = version or self.workflows[wid].active_version()
        flow = self.workflows[wid].get(version)
        works_on = self._target(product.blueprint)
        if not flow.serves(works_on, kind):
            raise InvalidRequestError(f"workflow '{wid}' does not run {kind} changes on {works_on} products")
        plan = flow.plan()
        if not plan.stations:
            raise InvalidRequestError(f"workflow '{wid}' runs no station")
        wanted = {r.key for r in flow.entry_refs()} - handoff.ENGINE_ENTRY
        if unwanted := sorted(set(provided or {}) - wanted):
            raise InvalidRequestError(
                f"this lane doesn't start from {', '.join(unwanted)}"
                + (f" (it takes {', '.join(sorted(wanted))})" if wanted else "")
            )
        if problems := handoff.provided_problems(flow.entry_refs(), dict(provided or {})):
            raise InvalidRequestError("this change can't start yet: " + "; ".join(problems))
        change = Change(
            id=uuid.uuid4().hex[:12],
            product_id=product.id,
            iteration=len(changes) + 1,
            status=ChangeStatus.queued,
            workflow_id=wid,
            workflow_version=version,
            current_station=plan.stations[0],
            change_request=change_request,
            kind=kind,
            source=source,
            requested_by=requested_by or current_identity().user,
            requested_by_uid=requested_by_uid or _requester_uid(requested_by, product),
            provided=dict(provided or {}),
            continues=continues,
            created_at=now,
            updated_at=now,
        )
        self.store.create_change(change)
        product.latest_change_id, product.latest_status = change.id, change.status
        self.store.save_product(product)
        self.store.add_event(change.id, EventKind.status, f"change queued (iteration {change.iteration})")
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"work item: {change.kind} from {change.source}, asked by {change.requested_by}",
            data={"work_item": {"kind": change.kind, "source": change.source, "requested_by": change.requested_by}},
        )
        env = self.providers.for_blueprint(product.blueprint)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"delivery environment: {env.environment} — "
            + ", ".join(f"{cap}: {who}" for cap, who in env.describe().items()),
            data={"environment": env.environment, **env.describe()},
        )
        self._schedule(change.id)
        return change

    # ----------------------------------------------------- human actions ---
    def answer(self, change_id: str, answers: list[str], by: str = "human") -> Change:
        self._refuse_while_busy(self._get(change_id).product_id)
        change = self._get(change_id)
        if change.status != ChangeStatus.needs_input:
            raise FactoryError("change is not waiting for answers")
        change.answers = answers
        change.switch_to = []  # answering keeps the stack
        change.status = ChangeStatus.queued
        self.store.save_change(change)
        self.store.add_event(
            change.id, EventKind.decision, f"{by} answered intake questions", data={"answers": answers}
        )
        self._schedule(change.id)
        return change

    async def switch_stack(self, change_id: str, blueprint: str, by: str) -> Change:
        """Answer a stack conflict by building the product on another installed stack (ADR-0041
        §2). Only before the first build: the product's first change, waiting at intake, and its
        repo still only the template. The scaffold is discarded; intake runs again on the new stack."""
        change = self._get(change_id)
        if change.status != ChangeStatus.needs_input or self.is_active(change_id):
            raise FactoryError("change is not waiting for answers")
        if blueprint not in change.switch_to:
            offered = ", ".join(change.switch_to) or "none"
            raise InvalidRequestError(f"'{blueprint}' is not a stack this change may switch to (offered: {offered})")
        product = self.store.get_product(change.product_id)
        if not product:
            raise FactoryError("product not found")
        changes = self.store.list_changes(product.id)
        if len(changes) != 1 or not await self.ws.only_scaffold(product.slug):
            change.switch_to = []
            self.store.save_change(change)
            raise InvalidRequestError("the product has been built already: its stack can no longer switch")
        line = self.cfg.blueprints[blueprint]
        before, before_pack = product.blueprint, product.pack
        node_port, host_port = product.node_port, product.host_port
        if not self.uses_node_ports(blueprint):
            node_port = host_port = None
        elif node_port not in line.node_ports:
            free = self.usable_node_ports(blueprint)
            if not free:
                raise FactoryError("no free app port for that stack: archive a product you no longer need")
            node_port = free[0]
            host_port = self.settings.app_host_port_base + line.node_ports.index(node_port)
        await self.ws.discard_scaffold(product.slug, [change.id])
        product.blueprint, product.node_port, product.host_port = blueprint, node_port, host_port
        product.pack = line.pack_binding.source if line.pack_binding else None
        self.store.save_product(product)
        change.questions, change.answers, change.switch_to = [], [], []
        change.summary = None
        change.status = ChangeStatus.queued
        self.store.save_change(change)
        self._sync_product(change, product)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"{by} switched the stack from {before} to {blueprint}; intake runs again",
            data={
                "stack_switch": {
                    "from": before,
                    "to": blueprint,
                    "from_pack": before_pack,
                    "pack": product.pack,
                    "by": by,
                }
            },
        )
        if self.cfg.blueprints[before].environment != line.environment:
            env = self.providers.for_blueprint(blueprint)
            self.store.add_event(
                change.id,
                EventKind.decision,
                f"delivery environment: {env.environment} — "
                + ", ".join(f"{cap}: {who}" for cap, who in env.describe().items()),
                data={"environment": env.environment, **env.describe()},
            )
        self._schedule(change.id)
        return change

    def resume(self, change_id: str) -> Change:
        change = self._get(change_id)
        self._refuse_while_busy(change.product_id)
        if change.status not in RESUMABLE or self.is_active(change_id):
            raise FactoryError(f"change in status '{change.status}' cannot be resumed")
        if change.required_action is not None:
            if not self._action_done(change):  # resuming would only hold again (Guestbook, 2026-10-19)
                raise FactoryError(f"not yet: {change.required_action.text}")
            change.required_action = None
        change.attempts = {}  # a human resume authorises a fresh budget
        change.loops = 0
        change.hold_class = None
        change.last_routed = None  # a person looked: the same failure gets one more repair
        change.auto_resumed = {}  # and the factory may resume it after a restart again
        change.status = ChangeStatus.queued
        self.store.save_change(change)
        self.store.add_event(change.id, EventKind.decision, "change resumed by human", station=change.current_station)
        self._schedule(change.id)
        return change

    def resume_after_restart(self, change_id: str) -> bool:
        """Recover policy auto (J4): a change the restart interrupted goes on at its station, with
        the budgets it had (a person's resume gives fresh ones; a restart doesn't). State is
        durable and stations can be run again, so nothing is lost. Not resumed: policy manual, a
        hold a person must unblock, or `max_auto` restarts in a row at the same station (a station
        that takes the engine down must not loop). Then it waits for a person, and says why."""
        policy = self.cfg.policies.recover
        change = self._get(change_id)
        if policy.mode != "auto" or change.status != ChangeStatus.interrupted or self.is_active(change_id):
            return False
        station = change.current_station or ""
        if change.required_action is not None or self.busy(change.product_id):
            return False
        done = change.auto_resumed.get(station, 0)
        if done >= policy.max_auto:
            self.store.add_event(
                change.id,
                EventKind.decision,
                f"not resumed automatically: the factory restarted {done + 1} times in a row while this change "
                f"was at {station or 'its first station'}; a person resumes it after reading why",
                station=change.current_station,
                data={"auto_resumed": done, "max_auto": policy.max_auto},
            )
            return False
        change.auto_resumed[station] = done + 1
        change.status = ChangeStatus.queued
        self.store.save_change(change)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"resumed after the factory restarted, at {station or 'its first station'} "
            f"({done + 1} of {policy.max_auto} automatic resumes there)",
            station=change.current_station,
            data={"auto_resumed": done + 1, "max_auto": policy.max_auto},
        )
        self._schedule(change.id)
        return True

    # ------------------------------------------------------- spec review ---
    def _awaiting_spec(self, change_id: str) -> Change:
        change = self._get(change_id)
        if change.status != ChangeStatus.awaiting_approval:
            raise FactoryError(f"change is '{change.status}', not waiting for spec review")
        return change

    def approve_spec(self, change_id: str, by: str) -> Change:
        change = self._awaiting_spec(change_id)
        if change.decisions_pending and (problems := self.decision_problems(change)):
            raise FactoryError("answer every design decision first: " + "; ".join(problems))
        change.spec_approved_by = by
        change.status = ChangeStatus.queued
        change.summary = None
        self.store.save_change(change)
        self._sync_product(change)
        self.store.add_event(change.id, EventKind.decision, f"spec approved by {by}", data={"approved_by": by})
        self._schedule(change.id)
        return change

    def request_spec_changes(self, change_id: str, by: str, comment: str) -> Change:
        """Back to intake with the reviewer's notes; design follows, then the gate again."""
        change = self._awaiting_spec(change_id)
        flow = self.workflows[change.workflow_id or ""].get(change.workflow_version)
        plan = flow.plan()
        first = plan.stations[0]
        change.review_notes.append(f"{comment} (by {by})")
        for sid in plan.stations:
            change.attempts.pop(sid, None)
            if flow.station(sid).resolved_handler() == "design":
                break
        change.current_station = first
        change.status = ChangeStatus.queued
        change.summary = None
        self.store.save_change(change)
        self._sync_product(change)
        self.store.add_event(
            change.id, EventKind.decision, f"spec changes requested by {by}: {comment}", data={"requested_by": by}
        )
        self._schedule(change.id)
        return change

    async def edit_spec(self, change_id: str, by: str, product: str | None, technical: str | None) -> Change:
        change = self._awaiting_spec(change_id)
        wt = self.ws.change_dir(change.id)
        changed = []
        for rel, text in (("docs/spec.md", product), ("docs/design.md", technical)):
            if text is not None and text != ((wt / rel).read_text() if (wt / rel).exists() else None):
                (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                (wt / rel).write_text(text)
                changed.append(rel)
        if changed:
            await self.ws.commit_all(wt, f"docs: spec edited in review by {by}")
            self.store.add_event(
                change.id, EventKind.decision, f"spec edited by {by}: {', '.join(changed)}", data={"files": changed}
            )
        return change

    # ------------------------------------------------- design decisions ---
    def _design_context(self, change: Change) -> tuple[Any, Any, Path]:
        """The change's lane, its product's decision catalogue (None: the pack asks no questions)
        and its worktree (ADR-0044 §1)."""
        product = self.store.get_product(change.product_id)
        flow = self.workflows[change.workflow_id or ""].get(change.workflow_version)
        bp = self.cfg.blueprints.get(product.blueprint) if product else None
        pack = bp.pack_binding if bp else None
        return flow, (pack.decisions if pack else None), self.ws.change_dir(change.id)

    def decision_problems(self, change: Change) -> list[str]:
        from agent_factory.engine.design_station import sheet_errors

        flow, cat, wt = self._design_context(change)
        return sheet_errors(wt, cat, flow, "ask")

    async def align(
        self,
        change_id: str,
        by: str,
        answers: list[Any],
        open_answers: list[tuple[str, str]],
        message: str,
    ) -> Change:
        """The person's input on the review page, sent to the architect together (ADR-0044 §1): their
        design choices and answers to open questions are saved in the sheet first (judged as a whole,
        within the lane's constraints), then the architect gets one alignment turn with all of it plus
        their comments and questions. The change comes back to the review page with its reply."""
        from agent_factory import decisions
        from agent_factory.engine.design_station import needs_sheet, open_questions
        from agent_factory.models import DiscussTurn

        if self._get(change_id).discuss_pending:
            raise FactoryError("the architect is still answering your last message")
        change = self._awaiting_spec(change_id)
        flow, cat, wt = self._design_context(change)
        design = next((s.id for s in flow.stations if s.resolved_handler() == "design"), None)
        if design is None:
            raise FactoryError("this lane has no design station to align with")
        text = message.strip()
        lines: list[str] = []
        saved: dict[str, Any] = {}
        if answers or open_answers:
            if not needs_sheet(wt, cat):
                raise InvalidRequestError("this change has no design questions or open questions to answer")
            path = wt / decisions.SHEET
            sheet, errors = decisions.parse_sheet(path.read_text() if path.is_file() else None)
            if sheet is None:
                raise FactoryError("; ".join(errors))
            known = {q.id for q in cat.questions} if cat else set()
            if unknown := sorted({a.question for a in answers} - known):
                raise InvalidRequestError(f"not design questions of this stack: {', '.join(unknown)}")
            asked = open_questions(wt)
            if unknown := sorted({qid for qid, _ in open_answers} - {q["id"] for q in asked}):
                raise InvalidRequestError(f"not open questions of this change: {', '.join(unknown)}")
            new = decisions.apply_answers(sheet, answers, by)
            new, answered = decisions.apply_open_answers(new, open_answers, by)
            if problems := decisions.judge(cat, new, flow.decision_constraints, "ask", asked):
                raise InvalidRequestError("; ".join(problems))
            chosen = decisions.diff(sheet, new)["changed"]
            for qid in chosen:
                a = new.answer(qid)
                assert a is not None  # noqa: S101
                q = cat.question(qid) if cat else None
                option = q.option(a.choice) if q else None
                what = a.other if a.choice == decisions.OTHER else (option.title if option else a.choice)
                lines.append(f"- Decision {qid}: {what}" + (f" (reason: {a.reason})" if a.reason else ""))
            for qid in answered:
                oq = new.open_answer(qid)
                assert oq is not None  # noqa: S101
                lines.append(f"- Open question {qid} ({oq.question}): {oq.answer}")
            if chosen or answered:
                path.write_text(decisions.dump_sheet(new))
                for rel, body in decisions.render_adrs(cat, new).items():
                    (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                    (wt / rel).write_text(body)
                await self.ws.commit_all(wt, f"docs: design decisions answered by {by}")
                saved = {"decisions": chosen, "open_questions": answered}
        if not lines and not text:
            raise InvalidRequestError("nothing to send: change a decision, answer a question or write a message")
        body = ("I decided:\n" + "\n".join(lines) if lines else "") + (("\n\n" if lines else "") + text if text else "")
        change.discussion.append(DiscussTurn(role="person", by=by, text=body, at=datetime.now(UTC)))
        change.discuss_pending = body
        change.attempts.pop(design, None)  # an alignment turn is not a retry of the design
        change.current_station = design
        change.status = ChangeStatus.queued
        self.store.save_change(change)
        self._sync_product(change)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"{by} sent their input to the architect"
            + (f" (decided {', '.join(saved['decisions'] + saved['open_questions'])})" if saved else ""),
            data={"alignment": {"by": by, **saved, "message": bool(text)}},
        )
        self._schedule(change.id)
        return change

    # ------------------------------------------------------- change risk ---
    def _awaiting_risk(self, change_id: str) -> tuple[Change, RiskHold]:
        change = self._get(change_id)
        if change.status != ChangeStatus.awaiting_risk_approval or change.risk_hold is None:
            raise FactoryError(f"change is '{change.status}', not waiting for a change-risk approval")
        return change, change.risk_hold

    def approve_risk(
        self, change_id: str, by: str, reason: str, now: datetime | None = None, by_uid: str = ""
    ) -> Change:
        """A second admin accepts the risky changes with a reason (ADR-0027). The
        requester may approve their own only as break-glass: allowed by config, after
        the cooling-off delay, and flagged in the evidence."""
        change, hold = self._awaiting_risk(change_id)
        policy = self.cfg.change_risk
        now = now or _now()
        # the requester's own approval, by name or by account id (ADR-0052): either one makes it their own, so a
        # rename never turns a self-approval into a second person's
        # A hold persisted before the requester was recorded on it named the product's creator, so the change's
        # own requester is checked too: either record makes the approval the approver's own.
        own = any(
            (bool(name) and by == name) or (bool(uid) and bool(by_uid) and by_uid == uid)
            for name, uid in (
                (hold.requested_by, hold.requested_by_uid),
                (change.requested_by, change.requested_by_uid),
            )
        )
        if own:
            if not policy.break_glass:
                raise FactoryError("you asked for this change, so another admin must approve it (break-glass is off)")
            ready = hold.since + timedelta(minutes=policy.cooling_off_minutes)
            if now < ready:
                wait = int((ready - now).total_seconds() // 60) + 1
                raise FactoryError(
                    f"you asked for this change: another admin can approve it now, or you can approve it "
                    f"yourself as break-glass in {wait} minute(s) (cooling-off {policy.cooling_off_minutes} min)"
                )
        approval = RiskApproval(digest=hold.digest, by=by, reason=reason.strip(), at=now, break_glass=own)
        change.risk_approvals.append(approval)
        change.risk_hold = None
        change.last_failure = None  # the findings were accepted, not handed to a repair station
        change.status = ChangeStatus.queued
        change.summary = None
        self.store.save_change(change)
        self._sync_product(change)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"risky changes approved by {by}" + (" (break-glass)" if own else "") + f": {approval.reason}",
            station=hold.station,
            data={"risk_approval": approval.model_dump(mode="json")},
        )
        self._schedule(change.id)
        return change

    def send_back_risk(self, change_id: str, by: str, reason: str) -> Change:
        """The risky changes are not accepted: back to the station's repair route with
        the findings and the reason, or cancelled when there is none."""
        change, hold = self._awaiting_risk(change_id)
        flow = self.workflows[change.workflow_id or ""].get(change.workflow_version)
        target = flow.station(hold.station).on_fail
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"risky changes sent back by {by}: {reason.strip()}",
            station=hold.station,
            data={"risk_sent_back": {"by": by, "reason": reason.strip(), "digest": hold.digest}},
        )
        change.risk_hold = None
        if not target:
            self.store.save_change(change)
            return self.cancel(change.id)
        change.last_failure = (
            f"An admin did not accept these risky changes: {reason.strip()}\n"
            f"Remove them, or make the change without them.\n\n{change.last_failure or ''}"
        ).strip()
        change.current_station = target
        change.status = ChangeStatus.queued
        change.summary = None
        self.store.save_change(change)
        self._sync_product(change)
        self._schedule(change.id)
        return change

    def cancel(self, change_id: str) -> Change:
        change = self._get(change_id)
        task = self._tasks.get(change_id)
        if task and not task.done():
            task.cancel()
        if self.sandbox is not None:
            asyncio.get_running_loop().create_task(self.sandbox.remove_change(change_id))
        change.status = ChangeStatus.cancelled
        self.store.save_change(change)
        self._sync_product(change)
        self.store.add_event(change.id, EventKind.status, "change cancelled by human")
        self._tasks[change_id] = asyncio.get_running_loop().create_task(
            self._seal_after_cancel(change_id, task), name=f"{SEAL_TASK}{change_id}"
        )
        return change

    async def accept(self, change_id: str, note: str, by: str) -> Change:
        """A person accepts a delivered iteration (J2, UX-14): it is what was asked for. Deployed is not
        accepted until someone says so. Recorded once, in the event log and the re-sealed evidence."""
        change = self._get(change_id)
        if change.outcome is not None:
            raise InvalidRequestError(f"already {change.outcome.state} by {change.outcome.by}")
        if change.status != ChangeStatus.awaiting_feedback or change.kind == ChangeKind.assess:
            raise InvalidRequestError("only a delivered iteration can be accepted")
        note = " ".join(note.split())
        change.outcome = Outcome(state="accepted", by=by, at=datetime.now(UTC), note=note)
        self.store.save_change(change)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"iteration {change.iteration} accepted by {by}" + (f": {note}" if note else ""),
            data={"outcome": change.outcome.model_dump(mode="json")},
        )
        await self._reseal(change)
        return change

    async def close(self, change_id: str, reason: str, by: str) -> Change:
        """A person closes a change with the reason it ends here (J2): a held one stops the way Cancel
        does (production settles to its last healthy release if it was left serving this change's);
        a delivered one stays live and is recorded as not accepted. A running change is cancelled
        first, never closed under its own feet."""
        change = self._get(change_id)
        if change.outcome is not None:
            raise InvalidRequestError(f"already {change.outcome.state} by {change.outcome.by}")
        if change.status in (ChangeStatus.queued, ChangeStatus.running):
            raise InvalidRequestError("it is still running: cancel it first, then close it with the reason")
        reason = " ".join(reason.split())
        if len(reason) < 3:
            raise InvalidRequestError("say why it ends here")
        before = str(change.status)
        change.outcome = Outcome(state="closed", by=by, at=datetime.now(UTC), note=reason, status_before=before)
        self.store.save_change(change)
        live = change.status == ChangeStatus.awaiting_feedback
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"closed by {by} ({before}): {reason}" + (" · delivered, not accepted; it stays live" if live else ""),
            data={"outcome": change.outcome.model_dump(mode="json")},
        )
        if change.status in TERMINAL:
            await self._reseal(change)
            return change
        return self.cancel(change.id)  # stops it, settles production, seals with the reason in

    async def _reseal(self, change: Change) -> None:
        product = self.store.get_product(change.product_id)
        if product is not None:
            await self._seal(change, product)

    def feedback(
        self,
        product_id: str,
        text: str,
        kind: ChangeKind | None = ChangeKind.feature,
        items: list[str] | None = None,
        provided: dict[str, dict[str, Any]] | None = None,
        source: ChangeSource = ChangeSource.ui,
        requested_by: str | None = None,
    ) -> Change:
        """A change to a delivered product (ADR-0030): a feature, a bug fix or upkeep; an
        existing repo is assessed again (ADR-0031). `items` are work items from the product's
        ledger the change addresses (ADR-0040): spelled out in the request, then in progress.
        No `kind`: the engine picks it from the items (`ledger.pick_kind`, roadmap J2)."""
        product = self.store.get_product(product_id)
        if not product:
            raise FactoryError("product not found")
        later = TARGET_KINDS[product.target][1]
        picked = kind is None
        if kind is None:
            wanted = set(items or [])
            kind = ChangeKind(ledger.pick_kind([i for i in self.store.list_work_items(product_id) if i.id in wanted]))
        if kind not in later:
            raise InvalidRequestError(f"this product's next change can be: {', '.join(later)} (not '{kind}')")
        latest = self.store.get_change(product.latest_change_id) if product.latest_change_id else None
        if latest and latest.status not in FEEDBACK_OPEN:
            raise FactoryError(f"latest change is '{latest.status}'; feedback opens after delivery")
        self.screen(text, f"feedback on {product_id}")
        chosen: list[WorkItem] = []
        if items:
            if kind == ChangeKind.assess:
                raise InvalidRequestError("an assessment doesn't address work items; it verifies them")
            ledger_items = self.store.list_work_items(product_id)
            try:  # checked on copies first: nothing starts if an item can't be claimed
                ledger.claim(
                    [i.model_copy(deep=True) for i in ledger_items],
                    items,
                    change_id="-",
                    iteration=0,
                    now=datetime.now(UTC),
                    by=None,
                )
            except ValueError as exc:
                raise InvalidRequestError(str(exc)) from exc
            chosen = [i for i in ledger_items if i.id in set(items)]
            text = ledger.request_text(text, chosen)
        self.store.add_feedback(product_id, latest.id if latest else None, text)
        change = self.start_change(
            product, change_request=text, kind=kind, provided=provided, source=source, requested_by=requested_by
        )
        self.store.add_event(
            change.id,
            EventKind.feedback,
            text,
            data={"kind": kind, "kind_by": "engine" if picked else "person", "work_items": list(items or [])},
        )
        if chosen:
            claimed = ledger.claim(
                chosen,
                items or [],
                change_id=change.id,
                iteration=change.iteration,
                now=datetime.now(UTC),
                by=change.requested_by,
            )
            self.store.save_work_items(claimed)
            change = self._get(change.id)
            change.work_items = [i.id for i in claimed]
            self.store.save_change(change)
        return change

    # ---------------------------------------------------- red CI on a PR (J3 slice 2) --
    def continuations(self, change: Change) -> list[Change]:
        """The CI fixes that continued `change`'s pull request, oldest first."""
        return sorted(
            (
                c
                for c in self.store.list_changes(change.product_id)
                if c.continues is not None and c.continues.change_id == change.id
            ),
            key=lambda c: c.iteration,
        )

    def ci_fix_mode(self, change: Change) -> str:
        """The CI fix setting of the lane the change ran, as that lane is now (its active version): a
        person who sets a lane to autonomous expects the next red CI on its open PRs to be fixed."""
        try:
            reg = self.workflows[change.workflow_id or ""]
            return reg.get(reg.active_version()).ci_fix
        except Exception:  # noqa: BLE001 - a lane gone or unreadable: a person decides
            return "ask"

    def ci_fix_offer(self, change: Change) -> pr_loop.CiFix | None:
        """Whether a fix for the red CI on `change`'s pull request may start now (`pr_loop.ci_fix`, pure).
        None: the change opened no pull request."""
        from agent_factory.engine.pr_watch import PrWatcher

        ref = pr_loop.parse_pr_url(change.pr_url)
        if ref is None:
            return None
        return pr_loop.ci_fix(
            change.pull_request,
            self._fix_records(change),
            followed=PrWatcher.is_followed(change),
            slug=ref.slug,
            mode=self.ci_fix_mode(change),
            max_auto=self.cfg.existing_repos.ci_fix_auto_rounds,
        )

    def _fix_records(self, change: Change) -> list[pr_loop.FixRecord]:
        """Every change that continued `change`'s pull request (a CI fix or an answer to feedback), as the
        pure rules see them."""
        return [
            pr_loop.FixRecord(
                change_id=c.id,
                from_sha=c.continues.from_sha,
                open=c.status not in TERMINAL,
                auto=c.continues.auto,
                pushed=bool(c.continues.pushed_sha),
                kind=c.continues.reason,
                feedback=frozenset(f.id for f in c.continues.feedback),
                answered=frozenset(r.id for r in c.continues.responses if r.posted),
            )
            for c in self.continuations(change)
            if c.continues is not None
        ]

    # ------------------------------------------- the team's feedback on a PR (J3 slice 3) --
    def feedback_mode(self, change: Change) -> str:
        """The feedback setting of the lane the change ran, as that lane is now (its active version)."""
        try:
            reg = self.workflows[change.workflow_id or ""]
            return reg.get(reg.active_version()).pr_feedback
        except Exception:  # noqa: BLE001 - a lane gone or unreadable: a person decides
            return "ask"

    def feedback_offer(self, change: Change) -> pr_loop.FeedbackFix | None:
        """Whether a change answering the team's feedback on `change`'s pull request may start now
        (`pr_loop.feedback_fix`, pure). None: the change opened no pull request."""
        from agent_factory.engine.pr_watch import PrWatcher

        ref = pr_loop.parse_pr_url(change.pr_url)
        if ref is None:
            return None
        return pr_loop.feedback_fix(
            change.pull_request,
            self._fix_records(change),
            followed=PrWatcher.is_followed(change),
            slug=ref.slug,
            mode=self.feedback_mode(change),
            max_auto=self.cfg.existing_repos.feedback_auto_rounds,
        )

    def address_feedback(self, change_id: str, by: str | None, *, auto: bool = False) -> Change:
        """Start a change that answers or addresses the team's new feedback on `change_id`'s pull request
        (J3 slice 3): it works on the PR's branch from its head commit, gives each piece of feedback one
        response (a code change, a reply, or a reasoned decline), pushes fast-forward to the same branch
        when it changed code, and replies on the PR (in each inline comment's thread). A member starts it,
        or the PR loop does when the lane's feedback setting is autonomous; started by itself, it is asked
        for by the original requester, so its risk approval stays with someone else (ADR-0027)."""
        original = self._get(change_id)
        product = self.store.get_product(original.product_id)
        if product is None or product.target != ProductTarget.repo:
            raise InvalidRequestError("only a change to a team's repository has a pull request to answer on")
        offer = self.feedback_offer(original)
        if offer is None or not offer.offer:
            raise InvalidRequestError(f"no feedback to answer: {offer.reason if offer else 'no pull request'}")
        if auto and not offer.auto:
            raise InvalidRequestError(f"not started by itself: {offer.reason}")
        pr = original.pull_request
        assert pr is not None
        items = list(offer.new)
        cont = PrContinuation(
            change_id=original.id,
            pr_url=pr.url,
            number=pr.number,
            branch=pr.head_ref,
            from_sha=pr.head_sha,
            auto=auto,
            reason="feedback",
            feedback=items,
        )
        requester = (original.requested_by or by) if auto else by
        requester_uid = original.requested_by_uid if auto and original.requested_by else None
        change = self.start_change(
            product,
            change_request=pr_loop.feedback_request(pr, items, original.id),
            kind=original.kind,
            source=ChangeSource.review,
            requested_by=requester,
            requested_by_uid=requester_uid,
            workflow_id=original.workflow_id,
            continues=cont,
        )
        who = "started by itself (the lane's feedback setting is autonomous)" if auto else f"started by {by}"
        n = len(items)
        what = (
            f"feedback answered {who}: change {change.id} takes {n} piece{'s' if n > 1 else ''} of feedback on "
            f"pull request #{pr.number}"
        )
        data = {
            "pr_feedback": {
                "fix": change.id,
                "number": pr.number,
                "from": pr.head_sha,
                "ids": [f.id for f in items],
                "auto": auto,
            }
        }
        self.store.add_event(original.id, EventKind.decision, what, data=data)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"continues pull request #{pr.number} of change {original.id} to answer {n} piece"
            f"{'s' if n > 1 else ''} of feedback from {pr.head_sha[:7]} on {pr.head_ref}; {who}",
            data=data,
        )
        return change

    def fix_ci(self, change_id: str, by: str | None, *, auto: bool = False) -> Change:
        """Start a change that fixes the red CI on `change_id`'s pull request and continues that PR (J3):
        it works on the PR's branch from the failing head commit, pushes fast-forward to the same branch
        and never opens a second PR. A member starts it (`auto` False), or the PR loop does when the
        lane's CI fix is autonomous. The fix runs the same lane and kind as the change it continues; a
        lane started by itself is asked for by the original requester, so its risk approval stays with
        someone else (ADR-0027)."""
        original = self._get(change_id)
        product = self.store.get_product(original.product_id)
        if product is None or product.target != ProductTarget.repo:
            raise InvalidRequestError("only a change to a team's repository has a pull request to fix")
        offer = self.ci_fix_offer(original)
        if offer is None or not offer.offer:
            raise InvalidRequestError(f"no CI fix to start: {offer.reason if offer else 'no pull request'}")
        if auto and not offer.auto:
            raise InvalidRequestError(f"not started by itself: {offer.reason}")
        pr = original.pull_request
        assert pr is not None
        cont = PrContinuation(
            change_id=original.id,
            pr_url=pr.url,
            number=pr.number,
            branch=pr.head_ref,
            from_sha=pr.head_sha,
            failing=list(pr.failing),
            auto=auto,
        )
        requester = (original.requested_by or by) if auto else by
        requester_uid = original.requested_by_uid if auto and original.requested_by else None
        change = self.start_change(
            product,
            change_request=pr_loop.fix_request(pr, original.id),
            kind=original.kind,
            source=ChangeSource.ci,
            requested_by=requester,
            requested_by_uid=requester_uid,
            workflow_id=original.workflow_id,
            continues=cont,
        )
        who = "started by itself (the lane's CI fix is autonomous)" if auto else f"started by {by}"
        what = f"CI fix {who}: change {change.id} continues pull request #{pr.number} on {pr.head_ref}"
        data = {"ci_fix": {**cont.model_dump(mode="json"), "fix": change.id}}
        self.store.add_event(original.id, EventKind.decision, what, data=data)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"continues pull request #{pr.number} of change {original.id}: from {pr.head_sha[:7]} on "
            f"{pr.head_ref}, pushed fast-forward to the same branch (no new pull request); {who}",
            data=data,
        )
        return change

    def inherit_pr_outcome(self, fix: Change) -> Change:
        """A CI fix takes the outcome of the pull request it continued (merged or abandoned), once it has
        stopped and the change that opened the PR has one. Called when the PR's outcome lands (for fixes
        already stopped) and when each fix stops (for one still running or held then), so none is skipped.
        A fix that already has its own outcome (a person closed it) keeps it. The caller seals."""
        cont = fix.continues
        if cont is None or fix.outcome is not None or fix.status not in TERMINAL:
            return fix
        original = self.store.get_change(cont.change_id)
        if original is None or original.outcome is None:
            return fix
        fix = self._get(fix.id)
        fix.outcome = original.outcome.model_copy(
            update={
                "note": f"through pull request #{cont.number} of change {original.id}: {original.outcome.note}",
                "status_before": str(fix.status),
            }
        )
        self.store.save_change(fix)
        self.store.add_event(
            fix.id,
            EventKind.decision,
            f"pull request #{cont.number} {original.outcome.state} (continued by this fix)",
            data={"outcome": fix.outcome.model_dump(mode="json")},
        )
        return fix

    def _follow_again(self, change: Change) -> None:
        """A delivered CI fix or answer to feedback reached the PR (pushed, or replied): the change that opened
        it reads it again now, instead of
        waiting for the next poll or webhook."""
        cont = change.continues
        answered = any(r.posted for r in cont.responses) if cont else False
        if cont is None or not (cont.pushed_sha or answered) or self.settings.factory_mode != "live":
            return

        async def read() -> None:
            try:
                await self.pr_watcher.refresh(cont.change_id, "refresh")
            except Exception as exc:  # noqa: BLE001 - the next poll reads it anyway
                self.store.add_event(cont.change_id, EventKind.log, f"pull request not read after the fix: {exc}")

        task = asyncio.get_running_loop().create_task(read(), name=f"pr-after-fix-{change.id}")
        self.pr_watcher.background.add(task)  # type: ignore[arg-type]
        task.add_done_callback(self.pr_watcher.background.discard)  # type: ignore[arg-type]

    def recover_on_startup(self) -> list[str]:
        """Builder `factory-recover` rule: never silently restart; mark and let a
        human resume, unless the recover policy is explicitly auto."""
        touched = []
        for change in self.store.changes_with_status({ChangeStatus.running, ChangeStatus.queued}):
            change.status = ChangeStatus.interrupted
            self.store.save_change(change)
            self._sync_product(change)
            self.store.add_event(
                change.id, EventKind.status, "engine restarted: change interrupted", station=change.current_station
            )
            touched.append(change.id)
            product = self.store.get_product(change.product_id)
            if product and rollback.serving_unaccepted(change, product):
                continue  # settle_interrupted restores production first, then resumes (ADR-0046)
            self.resume_after_restart(change.id)
        for change in self.store.changes_with_status({ChangeStatus.paused_limits}):
            self._wake_later(change)
        return touched

    def env_check(
        self, blueprint: str, grant: frozenset[str] | None
    ) -> Callable[[bool], Awaitable[tuple[list[str], list[str]]]] | None:
        """After a command fails: the product's environment checked again (preflight, never cached), limited
        to what the station depends on (`failures.needed_checks`). Each delivery environment brings its own
        checks through its integrations. None in dry-run, where nothing real can be down."""
        if self.settings.factory_mode != "live":
            return None

        async def check(untrusted: bool) -> tuple[list[str], list[str]]:
            view = await self.preflight.blueprint(blueprint, max_age=0)
            env = self.providers.for_blueprint(blueprint)
            areas = {cap: getattr(env, cap).name for cap in ("registry", "deploy", "scan", "publish")}
            return failures.env_problems(view.checks, failures.needed_checks(grant, untrusted, areas))

        return check

    # -------------------------------------------------------- internals ----
    def _get(self, change_id: str) -> Change:
        change = self.store.get_change(change_id)
        if not change:
            raise FactoryError("change not found")
        return change

    def _schedule(self, change_id: str) -> None:
        self._tasks[change_id] = asyncio.create_task(self._execute(change_id), name=f"run-{change_id}")

    def _sync_product(self, change: Change, product: Product | None = None) -> None:
        product = product or self.store.get_product(change.product_id)
        if product and product.latest_change_id == change.id:
            product.latest_status = change.status
            self.store.save_product(product)

    def _wake_later(self, change: Change) -> None:
        async def wake() -> None:
            delay = max(5.0, ((change.resume_at or _now()) - _now()).total_seconds())
            await asyncio.sleep(delay)
            current = self.store.get_change(change.id)
            if current and current.status == ChangeStatus.paused_limits:
                current.status = ChangeStatus.queued
                self.store.save_change(current)
                p = current.pause
                why = (
                    "retrying after the provider's rate limiting"
                    if p and p.kind == "throttle"
                    else "usage window reset"
                    if p is None or p.known
                    else "usage limit: retrying at the estimated time"
                )
                self.store.add_event(change.id, EventKind.status, f"{why}: resuming {current.current_station or ''}")
                self._schedule(change.id)

        asyncio.create_task(wake())

    def _refuse_while_busy(self, product_id: str) -> None:
        """A person starting or resuming work while users are being switched is told so; nothing is
        created. Runs started any other way (a wake after a pause) wait instead (`_execute`)."""
        if op := self._product_ops.get(product_id):
            raise InvalidRequestError(f"{op[0]} on this product right now: try again when it finishes")

    def busy(self, product_id: str) -> bool:
        """A person's production operation (switch back) holds the product."""
        return product_id in self._product_ops

    async def _execute(self, change_id: str) -> None:
        cancelled = False
        product_id = self._get(change_id).product_id
        while op := self._product_ops.get(product_id):  # a switch back in progress finishes first
            await op[1].wait()
        async with self._sem:
            change = self._get(change_id)
            product = self.store.get_product(change.product_id)
            assert product is not None
            try:
                try:
                    if product.retirement is not None:
                        # a change that was waiting (held, paused, interrupted) when the product began
                        # retiring never runs: nothing reaches a retired product's cluster or repository
                        change.status = ChangeStatus.cancelled
                        change.summary = "not run: the product " + (
                            "is retired" if product.retirement.done else "is being retired"
                        )
                        self.store.add_event(change.id, EventKind.status, change.summary)
                    else:
                        # one trace per change, every run of it (telemetry plan §5)
                        with telemetry.traces.change_span(self.store, telemetry.factory_id(self.store), change):
                            await self._drive(change, product)
                except Exception as exc:  # noqa: BLE001 - engine faults become a visible failure
                    trace = traceback.format_exc()[-4000:]
                    change.status = ChangeStatus.failed
                    change.summary = f"engine error: {exc}"
                    change.last_failure = f"engine error: {exc}\n{trace}"
                    self.store.add_event(change.id, EventKind.status, change.summary, data={"traceback": trace})
                if change.status != ChangeStatus.awaiting_feedback:
                    # however the change stopped, an engine error included, production must not be
                    # left on its unaccepted release (ADR-0046)
                    await self._settle_safely(change, product)
                # and its temporary environment goes, whatever the outcome (ADR-0046 slice 2), except
                # for a pause: the change resumes the paused station against it (UX-18). Production is
                # settled above all the same; a restart's sweep still removes a paused one.
                if change.status != ChangeStatus.paused_limits:
                    await self.remove_validation(change, product)
            except asyncio.CancelledError:
                cancelled = True  # cancel() already persisted the cancelled status
                raise
            finally:
                if not cancelled:
                    self.store.save_change(change)
                    self.store.save_product(product)
                    self._sync_product(change, product)
        # after the slot is released: learning never delays or fails a delivery (ADR-0021)
        if not cancelled and change.status == ChangeStatus.awaiting_feedback:
            await self._retro(change, product)
            await self._suggest(change, product)
        if not cancelled:
            change = self.inherit_pr_outcome(change)
            await self._seal(change, product)
            self._after_stop(change, product)

    def _after_stop(self, change: Change, product: Product) -> None:
        """The product's work ledger (ADR-0040) and evaluation runs (ADR-0025) learn how the
        change ended; neither ever fails the change."""
        try:
            self._update_ledger(self._get(change.id), product)
        except Exception as exc:  # noqa: BLE001
            self.store.add_event(change.id, EventKind.log, f"work ledger update failed: {type(exc).__name__}: {exc}")
        if change.status == ChangeStatus.awaiting_feedback:
            self._follow_again(self._get(change.id))
        if not product.eval_run_id:
            return
        from agent_factory.evals import on_change_stopped

        try:
            on_change_stopped(self, self._get(change.id), self.store.get_product(product.id) or product)
        except Exception as exc:  # noqa: BLE001
            self.store.add_event(change.id, EventKind.log, f"evaluation update failed: {type(exc).__name__}: {exc}")

    def _update_ledger(self, change: Change, product: Product) -> None:
        """A delivered assessment is folded into the ledger; a change that addressed items
        leaves them in progress (delivered) or returns them to open (failed, cancelled)."""
        if change.status not in TERMINAL or product.eval_run_id:
            return
        now = datetime.now(UTC)
        items = self.store.list_work_items(product.id)
        if change.kind == ChangeKind.assess and change.status == ChangeStatus.awaiting_feedback:
            import json

            file = self.ws.data_dir / "artifacts" / change.id / "assessment.json"
            if not file.is_file():
                return
            delivered = [
                c.id
                for c in self.store.list_changes(product.id)
                if c.id != change.id
                and c.status == ChangeStatus.awaiting_feedback
                and c.kind != ChangeKind.assess
                and c.created_at < change.created_at
            ]
            before = {i.id: i.status for i in items}
            items = ledger.reconcile(
                product.id,
                items,
                json.loads(file.read_text()),
                change_id=change.id,
                iteration=change.iteration,
                now=now,
                delivered=delivered,
            )
            self.store.save_work_items(items)
            new = sum(1 for i in items if i.id not in before)
            fixed = sum(1 for i in items if i.status == "fixed" and before.get(i.id) not in (None, "fixed"))
            back = sum(1 for i in items if i.status == "open" and before.get(i.id) in ("fixed", "in_progress"))
            self.store.add_event(
                change.id,
                EventKind.decision,
                f"work ledger: {new} new, {fixed} fixed, {back} still present or back, "
                f"{sum(1 for i in items if i.status in ('open', 'in_progress'))} open in all",
                data={"work_ledger": {"new": new, "fixed": fixed, "reopened": back, **ledger.counts(items)}},
            )
        else:
            if change.work_items:
                changed = ledger.release(
                    items, change_id=change.id, status=str(change.status), now=now, pr_url=change.pr_url
                )
                self.store.save_work_items(changed)
            if change.status == ChangeStatus.awaiting_feedback:
                self._fold_ui_review(change, product, self.store.list_work_items(product.id), now)

    def _fold_ui_review(self, change: Change, product: Product, items: list[WorkItem], now: datetime) -> None:
        """A delivered change's serious UI-review defects become open work items, offered on the next
        iteration's card; a later review that looked at the same screen and no longer reports one fixes
        it (UX-04). Only at delivery: a change that never shipped says nothing about what people use."""
        import json

        file = self.ws.data_dir / "artifacts" / change.id / "ui-review.json"
        try:
            review = json.loads(file.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(review, dict):
            return
        changed, stats = ledger.fold_ui_review(
            product.id, items, review, change_id=change.id, iteration=change.iteration, now=now
        )
        if not changed:
            return
        self.store.save_work_items(changed)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"UI review: {stats['new']} serious defect(s) new on the work ledger, {stats['seen']} seen again, "
            f"{stats['fixed']} fixed, {stats['reopened']} back",
            station="handover",
            data={"work_ledger": {"ui": stats, "items": [i.id for i in changed]}},
        )

    def _evidence_lock(self, change_id: str) -> asyncio.Lock:
        lock = self._evidence_locks.get(change_id)
        if lock is None:
            lock = asyncio.Lock()
            self._evidence_locks[change_id] = lock
        return lock

    async def _seal(self, change: Change, product: Product) -> None:
        """Seal the change's evidence at every stop (ADR-0023); never fails the change."""
        from agent_factory.evidence import SealNotSigned, seal

        try:
            async with self._evidence_lock(change.id):
                current = self.store.get_change(change.id)
                if current is not None:
                    await seal(self, current, product)
        except SealNotSigned:  # already on the change's record, with the reason; "Seal again" is offered
            return
        except Exception as exc:  # noqa: BLE001 - a failed seal is visible, never raised into the change
            self.store.add_event(change.id, EventKind.log, f"evidence seal failed: {type(exc).__name__}: {exc}")

    async def reseal(self, change_id: str) -> None:
        """Seal a stopped change's evidence again: after a seal that couldn't be signed (ADR-0054), once the cause
        is fixed. Raises SealNotSigned (already recorded) when it still can't be signed."""
        from agent_factory.evidence import seal, seal_problem

        async with self._evidence_lock(change_id):
            change = self.store.get_change(change_id)
            product = self.store.get_product(change.product_id) if change else None
            if change is None or product is None:
                raise FactoryError(f"change {change_id} not found")
            task = self._tasks.get(change_id)
            if change.status in (ChangeStatus.queued, ChangeStatus.running) or (task is not None and not task.done()):
                raise InvalidRequestError("the change is still running: its evidence is sealed when it stops")
            if seal_problem(self.store, change_id) is not None:
                await seal(self, change, product)

    async def _seal_after_cancel(self, change_id: str, task: asyncio.Task[None] | None) -> None:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)  # let the station stop first
        change = self.store.get_change(change_id)
        product = self.store.get_product(change.product_id) if change else None
        if change and product:
            await self._settle_safely(change, product)
            await self.remove_validation(change, product)
            self.store.save_change(change)
            change = self.inherit_pr_outcome(change)
            await self._seal(change, product)
            self._after_stop(change, product)

    def _save_after_delivery(self, change: Change) -> None:
        """Save work that runs after the change is delivered (the retro's and the suggestions' model
        spend) on top of what a person recorded meanwhile: `change` was loaded before delivery, and a
        person may have accepted or closed it since (PR #158 review). Their outcome is kept, never
        overwritten with the stale None. No await between the read and the write, so nothing else on
        the engine's loop can save in between."""
        stored = self.store.get_change(change.id)
        if stored is not None and stored.outcome is not None:
            change.outcome = stored.outcome
        self.store.save_change(change)

    async def _retro(self, change: Change, product: Product) -> None:
        from agent_factory.retro import run_retro

        cost = change.cost_usd
        try:
            with telemetry.traces.change_span(self.store, telemetry.factory_id(self.store), change, "retro"):
                await run_retro(self, change, product)
        except Exception as exc:  # noqa: BLE001 - a failed retro is logged, never raised into the change
            self.store.add_event(change.id, EventKind.log, f"retro failed: {type(exc).__name__}: {exc}")
        if change.cost_usd != cost:
            self._save_after_delivery(change)  # the retro's model spend belongs to this change

    async def _suggest(self, change: Change, product: Product) -> None:
        """The next features of a delivered product (roadmap J2), on its work ledger. Like the retro,
        after the delivery: it never delays or fails it."""
        from agent_factory.suggest import run_suggestions

        cost = change.cost_usd
        try:
            with telemetry.traces.change_span(self.store, telemetry.factory_id(self.store), change, "suggest"):
                await run_suggestions(self, change, product)
        except Exception as exc:  # noqa: BLE001 - a failed suggestion is logged, never raised into the change
            self.store.add_event(change.id, EventKind.log, f"next features failed: {type(exc).__name__}: {exc}")
        if change.cost_usd != cost:
            self._save_after_delivery(change)  # the agents' model spend belongs to this change

    def _record_pack(self, change: Change, blueprint: Blueprint) -> None:
        """Which stack pack this change builds with, once per change (ADR-0041 §7)."""
        pack = blueprint.pack_binding
        if pack is None:
            return
        recorded = self.store.events_with_key([change.id], "stack_pack")
        if recorded and recorded[-1][2].get("id") == pack.id:
            return  # once per change, and again only after a stack switch (ADR-0041 §2)
        changed = f"; config overrides {', '.join(sorted(pack.overrides))}" if pack.overrides else ""
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"stack pack {pack.source} (sha256 {pack.sha256[:12]}){changed}",
            data={"stack_pack": pack.evidence()},
        )

    async def _drive(self, change: Change, product: Product) -> None:
        change.status = ChangeStatus.running
        self.store.save_change(change)
        self._sync_product(change, product)
        blueprint = self.cfg.blueprints[product.blueprint]
        # pinned: later workflow edits never affect this change
        flow = self.workflows[change.workflow_id or ""].get(change.workflow_version)
        if blueprint.target == "repo":
            if not self.ws.change_dir(change.id).exists():
                from agent_factory.repo_sources import SourceError

                first = change.current_station or flow.forward_stations()[0].id
                try:
                    ref, source = self.sources.for_product(product, change.id)
                except SourceError as exc:
                    return self._hold(change, first, "no repository source reaches this repo", str(exc))
                # a private repo is read with the source's token, in the environment only (ADR-0047 §4);
                # a token that doesn't resolve leaves a public repo readable anonymously
                token = self.sources.resolve(source.token_ref)
                refused = ""
                try:
                    try:
                        branch, base = await self.ws.sync_repo(
                            product.slug,
                            ref.url,
                            product.repo_ref,
                            self.cfg.existing_repos.clone_timeout_seconds,
                            token=token,
                        )
                    except RuntimeError as exc:
                        if not token:
                            raise
                        # a token without access to this repo (another org, expired): a public repo is
                        # still readable anonymously; said in the event, so a wrong token is visible
                        refused, token = str(exc).splitlines()[-1][:300], None
                        branch, base = await self.ws.sync_repo(
                            product.slug, ref.url, product.repo_ref, self.cfg.existing_repos.clone_timeout_seconds
                        )
                except RuntimeError as exc:
                    why = str(exc) + (f"\n\nWith the token of source '{source.id}': {refused}" if refused else "")
                    if not token and not refused:
                        # names the source, never its reference: change details are visible to members
                        why += (
                            f"\n\nNo token was used: source '{source.id}' "
                            + ("has a token that doesn't resolve" if source.token_ref else "has no token")
                            + ". If the repo is private, an admin checks it on Integrations → Repository sources."
                        )
                    return self._hold(change, first, "the repository could not be read", why)
                if product.repo_ref != branch:
                    product.repo_ref = branch
                    self.store.save_product(product)
                self.store.add_event(
                    change.id,
                    EventKind.decision,
                    f"cloned {product.repo_url} ({branch}) read-only via source '{source.id}'"
                    + (" with its token" if token else "")
                    + (f" (its token was refused, read anonymously: {refused})" if refused else ""),
                    data={
                        "repo": {"url": product.repo_url, "branch": branch},
                        "repo_source": {"id": source.id, "with_token": bool(token)},
                    },
                )
            if change.continues is not None:  # a CI fix starts on the PR's branch, at the failing commit (J3)
                fixed = await self._continuation_worktree(change, product, flow)
                if fixed is None:
                    return None
                worktree = fixed
            else:
                worktree = await self.ws.create_worktree(product.slug, change.id, f"origin/{product.repo_ref}")
        else:
            owner = str(getattr(self.cfg.policies.publish, "owner", "") or "")
            await self.ws.ensure_product_repo(product.slug, blueprint.template or "", owner)
            worktree = await self.ws.create_worktree(product.slug, change.id)
            self._record_pack(change, blueprint)
        # The budget is for this run of the change: it starts now, and again whenever a person
        # approves, answers or resumes it. Time spent waiting for a person never counts against
        # the agents (a change that waited longer than the budget could otherwise never run again).
        budget = self.cfg.budgets.change_wall_clock_minutes
        # agent time (ADR-0043 §3): the monotonic clock stops while the host sleeps, as Outcomes does
        deadline = time.monotonic() + budget * 60

        plan = flow.plan()
        if change.current_station:  # the plan and entry artifacts, once per change (ADR-0037 §2, §4)
            entry_ctx = StationContext(
                self.cfg,
                self.settings,
                self.store,
                self.ws,
                self.ex,
                self.agents,
                product,
                change,
                worktree,
                change.current_station,
                flow,
            )
            entry_ctx.providers = self.providers.for_blueprint(product.blueprint)
            if not handoff.ledger_for(entry_ctx).has_entry():
                handoff.write_plan(entry_ctx, plan)
                skipped = ", ".join(f"{sid} ({why})" for sid, why in plan.skipped)
                self.store.add_event(
                    change.id,
                    EventKind.decision,
                    f"lane {change.workflow_id}: {len(plan.stations)} stations"
                    + (f"; skipped: {skipped}" if skipped else ""),
                    data={"plan": plan.model_dump()},
                )
            if rejected := await handoff.record_entry(entry_ctx):
                return self._hold(change, change.current_station, "entry artifact rejected", "\n".join(rejected))

        while change.current_station:
            sid = change.current_station
            station = flow.station(sid)
            handler = station.handler_for(plan.target) or station.resolved_handler()
            if validation.needs_redeploy(handler, change) and (again := _station_with(flow, "deploy")):
                # its temporary environment was removed when the change stopped: never test production
                # instead; deploy a fresh one first (ADR-0046 slice 2)
                change.current_station = again
                # deploy passed before; doing it again because the environment was removed when the
                # change stopped (a pause, a hold, a restart) is not one of its attempts (UX-19)
                change.attempts[again] = max(0, change.attempts.get(again, 0) - 1)
                self.store.save_change(change)
                self.store.add_event(
                    change.id,
                    EventKind.decision,
                    f"the temporary environment was removed when the change stopped: {again} deploys a new one "
                    f"before {sid} (not counted as a {again} attempt)",
                    station=sid,
                )
                continue
            if time.monotonic() > deadline and change.status != ChangeStatus.needs_input:
                why = f"this run used its {budget}-minute time budget; resume to give it another"
                return self._hold(change, sid, why)
            change.attempts[sid] = change.attempts.get(sid, 0) + 1
            if change.attempts[sid] > self.cfg.budgets.max_attempts_per_station:
                return self._hold(change, sid, f"station '{sid}' exceeded its attempt budget")
            self.store.save_change(change)
            self.store.add_event(
                change.id, EventKind.station_started, f"{sid} started (attempt {change.attempts[sid]})", station=sid
            )

            ctx = StationContext(
                self.cfg, self.settings, self.store, self.ws, self.ex, self.agents, product, change, worktree, sid, flow
            )
            ctx.providers = self.providers.for_blueprint(product.blueprint)
            if self.sandbox is not None:
                ctx.untrusted_ex = self.sandbox.executor(change.id, sid, ctx.pack_egress)
            ctx.secrets = self.secrets
            ctx.deadline = deadline
            ctx.grant = flow.grant(sid, self.workflows.phases)  # the capability boundary (ADR-0039 §4)
            ctx.env_check = self.env_check(product.blueprint, ctx.grant)
            if handler in validation.VALIDATE_HANDLERS:
                ctx.slot = self._validation_slot(ctx, flow, plan, handler)
            if self.workflows.library:
                ctx.skill_pins = self.workflows.library.effective_pins(flow)
                ctx.imported_plugin = self.workflows.library.materialise(ctx.skill_pins)
            if missing := handoff.missing_needs(ctx):  # the station contract's inputs (ADR-0037)
                change.attempts[sid] -= 1
                return self._hold(change, sid, f"missing input artifact(s): {', '.join(missing)}")
            started = time.monotonic()
            with telemetry.traces.station_span(sid, handler, change.attempts[sid]) as span:
                try:
                    result = await STATIONS[handler](ctx)
                except asyncio.CancelledError:
                    telemetry.traces.set_outcome(span, "cancelled")
                    telemetry.METRICS.station(handler, "cancelled", time.monotonic() - started)
                    raise
                except Exception as exc:  # noqa: BLE001
                    result = StationResult(
                        StationOutcome.failed, f"station crashed: {exc}", traceback.format_exc()[-3000:]
                    )
                stop = ctx.stop if result.outcome != StationOutcome.passed else None
                if result.outcome == StationOutcome.passed and (bad := await handoff.record_gives(ctx, result.summary)):
                    # An output that fails its schema fails its station (ADR-0037 §2).
                    result = StationResult(
                        StationOutcome.failed,
                        f"{sid} gave an invalid artifact",
                        "Artifact check failed:\n" + "\n".join(bad),
                    )
                outcome = str(StationOutcome.held if stop is not None else result.outcome)
                telemetry.traces.set_outcome(span, outcome)
            telemetry.METRICS.station(handler, outcome, time.monotonic() - started)
            if stop is not None:
                return self._hold_stop(change, sid, stop, result)
            self.store.add_event(
                change.id,
                EventKind.station_finished,
                f"{sid}: {result.outcome} — {result.summary}",
                station=sid,
                data={"outcome": result.outcome},
            )

            if result.outcome == StationOutcome.passed and handler in ("acceptance", "promote", "handover"):
                if unrecorded := self._record_release(change, product, sid):
                    change.hold_class = "infra"
                    return self._hold(change, sid, unrecorded)

            if result.outcome == StationOutcome.passed:
                if change.pause and change.pause.station in (None, sid):
                    # the paused step got through: the throttle backoff starts again from the first step.
                    # A prerequisite on the way back (a redeploy) doesn't end the streak
                    change.pause = None
                if sid in flow.repair_targets() or station.only_on_fail:
                    change.last_failure = None  # the station that consumed the evidence succeeded
                if change.rework_requirements and station.resolved_handler() == "design":
                    # an alignment turn agreed a change to the requirements (ADR-0044 §1): intake updates
                    # the spec with it, design runs again, and the change comes back to the review page
                    note, change.rework_requirements = change.rework_requirements, None
                    change.review_notes.append(note)
                    for s_id in plan.stations:
                        change.attempts.pop(s_id, None)
                        if s_id == sid:
                            break
                    change.current_station = plan.stations[0]
                    self.store.save_change(change)
                    self.store.add_event(
                        change.id, EventKind.decision, f"requirements change agreed in alignment: {note}", station=sid
                    )
                    continue
                nxt = flow.next_in(plan, sid)
                change.auto_resumed.pop(sid, None)  # the station finished: restarts there no longer count
                change.current_station = nxt
                if nxt is None:
                    change.status = ChangeStatus.awaiting_feedback
                    change.summary = result.summary
                    self.store.add_event(change.id, EventKind.status, "delivered — feedback gate open", station=sid)
                elif (
                    station.resolved_handler() == "design"
                    and (flow.spec_gate_applies(change.iteration) or change.decisions_pending)
                    and not change.spec_approved_by
                ):
                    # one review page for the spec gate and the decision sheet (ADR-0017, ADR-0044 §1)
                    spec = flow.spec_gate_applies(change.iteration)
                    what = " and ".join(
                        w for w, on in (("spec", spec), ("design decisions", change.decisions_pending)) if on
                    )
                    change.status = ChangeStatus.awaiting_approval
                    change.summary = f"{what} ready for your review"
                    self.store.save_change(change)
                    self.store.add_event(
                        change.id,
                        EventKind.status,
                        f"review gate: waiting for a person to approve the {what} before build",
                        station=sid,
                    )
                    return None
                self.store.save_change(change)
                continue

            if result.outcome == StationOutcome.failed and (
                last := rollback.target(handler, change, product, ctx.providers.environment)
            ):
                # production goes back to the last healthy release before anyone repairs (ADR-0046);
                # deploy collected its diagnostics already, acceptance did not
                ok, note = await restore_last_healthy(ctx, last, diagnose=handler not in ("deploy", "promote"))
                evidence = (result.failure_evidence or result.summary) + note
                if not ok:
                    change.hold_class = "infra"
                    self.store.save_change(change)
                    return self._hold(
                        change,
                        sid,
                        f"{result.summary}; {RESTORE_FAILED} (iteration {last.iteration})",
                        evidence,
                    )
                result = replace(result, failure_evidence=evidence)

            if result.outcome == StationOutcome.failed:
                change.loops += 1
                target = station.on_fail
                if not target:
                    return self._hold(change, sid, f"{result.summary} (no repair route)", result.failure_evidence)
                if not plan.runs(target):
                    return self._hold(
                        change,
                        sid,
                        f"{result.summary} (its repair route '{target}' is not in this lane)",
                        result.failure_evidence,
                    )
                if change.loops > self.cfg.budgets.max_loops_per_change:
                    return self._hold(change, sid, "fix-loop budget exhausted", result.failure_evidence)
                evidence = result.failure_evidence or result.summary
                routed = RoutedFailure(
                    station=sid, fingerprint=failure_fingerprint(evidence), tree=await self.ws.tree_id(worktree)
                )
                if change.last_routed is not None and change.last_routed.repeated_by(routed):
                    return self._hold_no_progress(change, sid, target, evidence)
                change.last_routed = routed
                change.last_failure = evidence
                change.current_station = target
                self.store.add_event(
                    change.id,
                    EventKind.decision,
                    f"routing failure from {sid} to {target}",
                    station=sid,
                    data={"routed": {"from": sid, "to": target, "evidence": change.last_failure[-3000:]}},
                )
                self.store.save_change(change)
                continue

            if result.outcome == StationOutcome.needs_input:
                change.status = ChangeStatus.needs_input
                change.questions = result.questions
                change.switch_to = result.switch_to
                change.answers = []
                change.attempts[sid] -= 1
                change.summary = "waiting for your answers"
                return None

            if result.outcome == StationOutcome.needs_approval:
                change.attempts[sid] -= 1  # waiting for a person is not an attempt
                change.status = ChangeStatus.awaiting_risk_approval
                # the hold names the change's requester, not the product's creator: a follow-up change asked
                # for by another admin is theirs, so they never count as its independent approver (ADR-0027)
                change.risk_hold = RiskHold(
                    digest=result.approval_digest or "",
                    station=sid,
                    since=_now(),
                    findings=result.approval_findings,
                    requested_by=change.requested_by,
                    requested_by_uid=change.requested_by_uid,
                )
                change.last_failure = result.failure_evidence
                change.summary = result.summary
                self.store.save_change(change)
                self.store.add_event(
                    change.id, EventKind.status, "change risk: waiting for an admin to approve", station=sid
                )
                return None

            if result.outcome == StationOutcome.paused_limits:
                change.attempts[sid] -= 1  # a pause is not an attempt (UX-19)
                limit = result.limit or waiting.Limit("quota")
                before = change.pause.throttles if change.pause and change.pause.kind == "throttle" else 0
                plan_ = waiting.plan_pause(limit, result.resets_at, _now(), before)
                change.pause = Pause(
                    kind=plan_.kind,
                    resume_at=plan_.resume_at,
                    known=plan_.known,
                    throttles=plan_.throttles,
                    window=plan_.window,
                    station=sid,
                )
                if plan_.give_up:
                    change.hold_class = "infra"
                    return self._hold(change, sid, plan_.summary())
                change.status = ChangeStatus.paused_limits
                change.resume_at = plan_.resume_at
                change.summary = plan_.summary()
                self.store.add_event(
                    change.id,
                    EventKind.status,
                    change.summary,
                    station=sid,
                    data={"pause": change.pause.model_dump(mode="json")},
                )
                self.store.save_change(change)
                self._wake_later(change)
                return None

            if result.required is not None:  # a person's decision, with the action named (ADR-0043 §4)
                change.required_action = result.required
                change.hold_class = "decision"
                self.store.add_event(
                    change.id,
                    EventKind.decision,
                    f"waiting for a person: {result.required.text}",
                    station=sid,
                    data={"required_action": result.required.model_dump()},
                )
            return self._hold(change, sid, result.summary, result.failure_evidence)
        return None

    async def _continuation_worktree(self, change: Change, product: Product, flow: WorkflowDoc) -> Path | None:
        """A CI fix's worktree: the PR's branch fetched read-only, checked out at the commit whose CI
        failed. A branch that can't be read, or that moved since the fix was offered, holds the change
        (None) rather than fixing a commit nobody tested."""
        from agent_factory.repo_sources import SourceError

        cont = change.continues
        assert cont is not None
        first = change.current_station or flow.forward_stations()[0].id
        if self.ws.change_dir(change.id).exists():
            return self.ws.change_dir(change.id)  # resume: keep its own worktree
        if not pr_loop.valid_branch(cont.branch):
            self._hold(change, first, f"not a branch the factory pushes to: {cont.branch!r}")
            return None
        try:  # the product's repository source, as for any read of the repo (ADR-0047)
            ref, source = self.sources.for_product(product, change.id)
        except SourceError as exc:
            self._hold(change, first, "no repository source reaches this repo", str(exc))
            return None
        token = self.sources.resolve(source.token_ref)  # environment only; anonymous if it doesn't resolve
        try:
            await self.ws.sync_repo(
                product.slug, ref.url, cont.branch, self.cfg.existing_repos.clone_timeout_seconds, token=token
            )
        except RuntimeError as exc:
            self._hold(change, first, "the pull request's branch could not be read", str(exc))
            return None
        head = await self.ws.git(f"rev-parse origin/{cont.branch}", self.ws.product_dir(product.slug))
        now = (head.lines() or [""])[-1] if head.ok else ""
        if now != cont.from_sha:
            self.store.add_event(
                cont.change_id, EventKind.log, f"change {change.id}: the pull request's branch moved, nothing done"
            )
            self._hold(
                change,
                first,
                f"the pull request's branch moved since the fix was offered ({cont.from_sha[:7]} → {now[:7] or '?'}): "
                "close this change; the pull request is read again and a new fix is offered if CI still fails",
            )
            return None
        return await self.ws.create_worktree(product.slug, change.id, cont.from_sha)

    def lane_for(self, product: Product, kind: str) -> str:
        """The workflow a change runs (ADR-0039): the org workflow assigned to the product for this
        kind, unless the org uses factory defaults; else the factory default lane for the kind of
        work. Requesters never choose."""
        works_on = self._target(product.blueprint)
        assigned = product.workflows.get(str(kind))
        if assigned and not self.cfg.use_factory_defaults and assigned in self.workflows.ids():
            return assigned
        lane = self.workflows.default_lane(works_on, str(kind))
        if lane is None:
            raise InvalidRequestError(f"no factory lane runs {kind} changes on {works_on} products")
        return lane

    def _target(self, blueprint: str) -> str:
        return target_of(self.cfg.blueprints[blueprint].target) if blueprint in self.cfg.blueprints else "factory"

    def _action_done(self, change: Change) -> bool:
        need = change.required_action
        if need is None:
            return True
        if need.kind == "accept_risk":
            now = _now()
            items = {i.id: i for i in self.store.list_work_items(change.product_id)}
            return all(
                (it := items.get(i)) is not None
                and it.status == "accepted_risk"
                and (it.accepted_until is None or it.accepted_until > now)
                for i in need.items
            )
        if need.kind == "colors_in_place":
            # decided by Saravana 2026-11-04 (review of #151): a person may fix the cause elsewhere (the idle
            # colour's address, the chart); Resume runs the blue/green checks again: they pass, it carries on
            # blue/green; they fail, it holds again, production untouched. In place stays a separate choice.
            return True
        if need.kind == "foreign_egress":
            # telemetry O4: the deploy reads the namespace and cluster again on resume; the object is still
            # there and still widens: it holds again, never deleting what the factory doesn't own
            return True
        if need.kind == "lane_without_promote":
            # the change keeps its lane version, so only releasing it in place gets past this; a person who
            # restored the lane closes this change and asks again (decided by Saravana 2026-11-05)
            return not self._blue_green(change)
        if need.kind in ("approve_schema", "schema_in_place"):  # ADR-0046 slice 4
            if not self._blue_green(change):
                return True  # set to in place: promotion no longer keeps the old version running
            ok = change.schema_approval
            return need.kind == "approve_schema" and ok is not None and [ok.from_commit, ok.to_commit] == need.commits
        return False

    def _blue_green(self, change: Change) -> bool:
        """The change's product promotes blue/green, by its own choice or its pack's default."""
        from agent_factory import blue_green

        product = self.store.get_product(change.product_id)
        if product is None:
            return False
        bp = self.cfg.blueprints.get(product.blueprint)
        pack = bp.pack_binding if bp is not None else None
        strategy, _ = blue_green.chosen(product.deploy_strategy, pack.deploy_strategy if pack else None)
        return strategy == blue_green.BLUE_GREEN

    def approve_schema(self, change_id: str, note: str, by: str) -> Change:
        """A person approves that a schema change the check couldn't read is compatible with the
        version kept running for the switch back (ADR-0046 slice 4): for this change's exact pair of
        commits, recorded with who, when, why and what the check couldn't read."""
        change = self._get(change_id)
        need = change.required_action
        if change.status != ChangeStatus.held or need is None or need.kind != "approve_schema":
            raise InvalidRequestError("this change isn't waiting for a schema approval")
        change.schema_approval = SchemaApproval(
            by=by,
            at=_now(),
            from_commit=need.commits[0],
            to_commit=need.commits[1],
            note=note.strip(),
            unsure=need.unsure,
        )
        self.store.save_change(change)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"schema compatibility approved by {by} for {need.commits[0]}→{need.commits[1]}: {note.strip()}",
            station=change.current_station,
            data={"schema_approval": change.schema_approval.model_dump(mode="json")},
        )
        return change

    def _validation_slot(self, ctx: StationContext, flow: WorkflowDoc, plan: Any, handler: str) -> str | None:
        """Where a validating station acts (ADR-0046 slice 2): the change's temporary release while it
        exists; at deploy, a new one when the target and the lane allow it, recorded on the change
        before the cluster is touched (so a crash leaves nothing the sweep can't find); else None:
        in place, and the event log says why, once per change."""
        change, product = ctx.change, ctx.product
        if name := validation.slot(handler, change):
            return name
        if handler != "deploy":
            return None
        deploy_p = ctx.providers.deploy
        lane = [flow.station(s).handler_for(plan.target) or flow.station(s).resolved_handler() for s in plan.stations]
        if why := validation.in_place_reason(deploy_p, lane):
            if not self.store.events_with_key([change.id], "validated_in_place"):
                self.store.add_event(
                    change.id,
                    EventKind.decision,
                    f"validating in place: {why}; a failure rolls production back to its last healthy release",
                    station=ctx.station_id,
                    data={"validated_in_place": why},
                )
            return None
        ctx.slot = validation.release_name(product.slug, change.id)
        ident = deploy_p.identity(ctx) if callable(getattr(deploy_p, "identity", None)) else {}  # type: ignore[attr-defined]
        change.validation = Validation(
            environment=ctx.providers.environment,
            target=deploy_p.name,
            cluster=str(ident.get("cluster", "")),
            namespace=str(ident.get("namespace", "")),
            helm_release=ctx.slot,
            url=deploy_p.public_url(ctx),
            at=_now(),
        )
        self.store.save_change(change)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"validating in a temporary environment: release {ctx.slot} at {change.validation.url}; production "
            "is not touched until promote",
            station=ctx.station_id,
            data={"validation": change.validation.model_dump(mode="json")},
        )
        return ctx.slot

    async def remove_validation(self, change: Change, product: Product) -> bool:
        """Remove the change's temporary environment, if it has one (ADR-0046 slice 2): when the change
        stops, whatever the outcome, on archive, and in the start-up sweep. Never raises and never
        touches production: only a release the change recorded as its own, under a name that isn't
        the product's, on a target that has temporary releases. Returns False if one is left behind
        (the next sweep or the archive tries again)."""
        v = validation.live(change)
        if v is None:
            return True
        try:
            providers = self.providers.for_blueprint(product.blueprint)
            deploy_p = providers.deploy
            flow = self.workflows[change.workflow_id or ""].get(change.workflow_version)
            ctx = StationContext(
                self.cfg, self.settings, self.store, self.ws, self.ex, self.agents, product, change,
                self.ws.change_dir(change.id), "cleanup", flow,
            )  # fmt: skip
            ctx.providers = providers
            ctx.secrets = self.secrets
            ctx.slot = v.helm_release
            # where the target points now for that name, against where the environment was recorded:
            # the configuration may have moved (cluster, context, namespace), and deleting then would
            # remove a same-named release elsewhere and leave the real one orphaned
            now = (
                deploy_p.identity(ctx)  # type: ignore[attr-defined]
                if getattr(deploy_p, "validates_separately", False) and callable(getattr(deploy_p, "identity", None))
                else None
            )
            if refuse := validation.removal_problems(v, product.slug, now):
                ok, summary, detail = False, "refused: " + "; ".join(refuse), ""
            else:
                res = await deploy_p.undeploy(ctx)
                ok, summary, detail = res.ok, res.summary, res.detail
        except Exception as exc:  # noqa: BLE001 - recorded; the sweep or the archive tries again
            ok, summary, detail = False, f"removing it raised {type(exc).__name__}: {exc}", ""
        if ok:
            change.validation = v.model_copy(update={"removed_at": _now()})
            self.store.save_change(change)
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"temporary environment {v.helm_release} removed: {summary}"
            if ok
            else f"temporary environment {v.helm_release} NOT removed ({summary}); archive and the next start-up "
            "try again",
            station="cleanup",
            data={"validation_removed": {"ok": ok, "release": v.helm_release, "detail": detail[-1500:]}},
        )
        return ok

    async def sweep_validation(self) -> list[str]:
        """At start-up: remove every temporary environment a change left behind (a crash, a failed
        removal), except those of changes running again already. Returns the change ids it removed."""
        removed = []
        for product in self.store.list_products():
            for change in self.store.list_changes(product.id):
                if validation.live(change) is None or self.is_active(change.id):
                    continue
                if await self.remove_validation(change, product):
                    removed.append(change.id)
        return removed

    async def secure_app_namespaces(self) -> tuple[list[str], list[str]]:
        """At start-up: every app already running on the local cluster gets its namespace's egress policy
        now, not at its next deploy (ADR-0048; review of #182: an upgrade must not leave delivered apps
        without the control). Returns (namespaces secured, namespaces that could not be). A cluster target
        needs its own kubeconfig for each step, so its namespaces get the policy at their next deploy. The same
        pass gives each namespace the Pod Security baseline floor where it enforces nothing yet (S-05)."""
        from agent_factory.providers.app_network import egress_steps
        from agent_factory.providers.local import namespace
        from agent_factory.providers.pod_security import floor_step

        secured: list[str] = []
        failed: list[str] = []
        if self.settings.factory_mode != "live":
            return secured, failed
        for product in self.store.list_products():
            blueprint = self.cfg.blueprints.get(product.blueprint)
            if product.archived_at or not product.app_url or blueprint is None or blueprint.target != "new":
                continue
            if getattr(self.providers.for_blueprint(product.blueprint).deploy, "kind", "") != "local":
                continue
            ns = namespace(product)
            # the egress policy (S-02, unless the blueprint opens egress) and the Pod Security floor (S-05)
            steps = egress_steps("kubectl", ns, "restricted") if blueprint.app_egress == "restricted" else []
            res = await self.ex.run("set -e; " + "; ".join([*steps, floor_step("kubectl", ns)]), timeout=120)
            (secured if res.ok else failed).append(ns)
        return secured, failed

    def _record_release(self, change: Change, product: Product, sid: str) -> str | None:
        """This change's release passed acceptance (or handover, in a lane without acceptance): it is
        the product's healthy release now, saved at once so no later failure (a merge, a publish, a
        crash) leaves an accepted release untracked (ADR-0046). Returns why it can't be recorded."""
        if not rollback.serving_unaccepted(change, product) or change.deployed is None:
            return None
        if not rollback.can_restore(self.providers.for_blueprint(product.blueprint).deploy):
            return None  # a target that can't restore releases records none (the deploy said so)
        if problems := rollback.record_problems(change.deployed):
            return f"the release can't be recorded as healthy: {'; '.join(problems)}"
        product.release = change.deployed
        self.store.save_product(product)
        self.store.save_change(change)
        rel = product.release
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"healthy release recorded: iteration {rel.iteration}, {rel.image}, revision {rel.revision}, {rel.digest}"
            + (f", serving as {rel.color}" if rel.color else ""),
            station=sid,
            data={"release": rel.model_dump(mode="json")},
        )
        self.operations.mirror_soon(product, f"iteration {rel.iteration} delivered")  # issue #236
        return None

    async def settle_production(self, change: Change, product: Product) -> None:
        """A change stopped short of delivery (held, failed, paused, waiting, cancelled, interrupted)
        while its own, unaccepted release may be serving: restore the product's last healthy release,
        diagnostics first (ADR-0046). On success a resume redeploys (the change goes back to its
        deploy station). If it can't be restored, the change holds as infra: production needs a
        person. A first delivery has nothing to restore, and says so."""
        product = self.store.get_product(product.id) or product
        if not rollback.serving_unaccepted(change, product):
            return
        if product.archived_at:
            # the app was removed (archived or retired): restoring a release would bring it back
            self.store.add_event(
                change.id,
                EventKind.decision,
                "production is not restored: the product's app was removed, so nothing serves",
                data={"rollback": {"ok": None, "reason": "app removed"}},
            )
            return
        last = product.release
        if last is None:
            self.store.add_event(
                change.id,
                EventKind.decision,
                f"production may be serving iteration {change.iteration}'s unaccepted release: there is no "
                "healthy release on record to restore (a first delivery)",
                data={"rollback": {"ok": None, "reason": "no healthy release on record"}},
            )
            return
        if self._restore_already_failed(change):
            return  # a person is already needed; trying again unattended could make it worse
        flow = self.workflows[change.workflow_id or ""].get(change.workflow_version)
        ctx = StationContext(
            self.cfg, self.settings, self.store, self.ws, self.ex, self.agents, product, change,
            self.ws.change_dir(change.id), "rollback", flow,
        )  # fmt: skip
        ctx.providers = self.providers.for_blueprint(product.blueprint)
        ctx.secrets = self.secrets
        if last.environment != ctx.providers.environment:
            ok, note = False, f"the healthy release runs in '{last.environment}', not '{ctx.providers.environment}'"
        else:
            ok, note = await restore_last_healthy(ctx, last, diagnose=True)
        if ok:
            deploy_station = next((st.id for st in flow.stations if st.resolved_handler() == "deploy"), None)
            if deploy_station and change.status not in TERMINAL:
                change.current_station = deploy_station  # resume redeploys: production has the old release
            self.store.add_event(
                change.id,
                EventKind.status,
                f"production restored to iteration {last.iteration} after the change stopped"
                + (
                    f"; resume redeploys from {deploy_station}"
                    if deploy_station and change.status not in TERMINAL
                    else ""
                ),
                data={"rollback": {"ok": True, "to": last.model_dump(mode="json")}},
            )
        else:
            change.hold_class = "infra"
            if change.status not in (ChangeStatus.cancelled, ChangeStatus.failed):
                change.status = ChangeStatus.held
            change.summary = f"{change.summary or 'stopped'}; {RESTORE_FAILED} (iteration {last.iteration})"
            change.last_failure = (change.last_failure or "") + note
            self.store.add_event(
                change.id, EventKind.status, change.summary, data={"evidence": note[-3000:], "rollback": {"ok": False}}
            )
        self.store.save_change(change)
        self._sync_product(change)

    async def _settle_safely(self, change: Change, product: Product) -> None:
        """`settle_production`, where a fault in the restore itself is recorded, never raised: the
        change keeps its own failure evidence, and production's state is reported as unknown."""
        try:
            await self.settle_production(change, product)
        except Exception as exc:  # noqa: BLE001
            change.hold_class = "infra"
            if change.status not in (ChangeStatus.cancelled, ChangeStatus.failed):
                change.status = ChangeStatus.held
            note = f"restoring production raised {type(exc).__name__}: {exc}; production state unknown, needs a person"
            change.summary = f"{change.summary or 'stopped'}; {note}"
            self.store.add_event(
                change.id,
                EventKind.status,
                change.summary,
                data={"traceback": traceback.format_exc()[-4000:], "rollback": {"ok": False}},
            )

    def _restore_already_failed(self, change: Change) -> bool:
        """The last restore attempt for this change failed: a person must look before another."""
        import json

        file = self.ws.data_dir / "artifacts" / change.id / "rollbacks.json"
        try:
            entries = json.loads(file.read_text()) if file.is_file() else []
        except json.JSONDecodeError:
            return False
        return bool(entries) and isinstance(entries, list) and entries[-1].get("ok") is False

    async def settle_interrupted(self, change_ids: list[str]) -> None:
        """After a restart (`recover_on_startup`): changes interrupted while their unaccepted release
        may serve get production restored first, then resume if the recover policy is auto."""
        for change_id in change_ids:
            change = self.store.get_change(change_id)
            product = self.store.get_product(change.product_id) if change else None
            if not change or not product or not rollback.serving_unaccepted(change, product):
                continue
            try:
                await self.settle_production(change, product)
            except Exception as exc:  # noqa: BLE001 - recorded; the change stays interrupted for a person
                self.store.add_event(change.id, EventKind.log, f"production check failed: {type(exc).__name__}: {exc}")
                continue
            change = self._get(change_id)
            if change.status == ChangeStatus.interrupted:
                self.resume_after_restart(change_id)

    def _hold_stop(self, change: Change, sid: str, stop: Stop, result: StationResult) -> None:
        self.store.add_event(
            change.id,
            EventKind.station_finished,
            f"{sid}: held — {stop.why}",
            station=sid,
            data={"outcome": StationOutcome.held, "failure": {"class": str(stop.cls), "rule": stop.rule}},
        )
        change.hold_class = str(stop.cls)
        change.attempts[sid] = max(0, change.attempts.get(sid, 1) - 1)  # the factory's failure, not an attempt
        evidence = "\n".join(x for x in (stop.evidence, result.failure_evidence or "") if x)
        return self._hold(change, sid, stop.why, evidence)

    def _hold_no_progress(self, change: Change, sid: str, target: str, evidence: str) -> None:
        """The same failure came back and the repair in between changed no code (ADR-0043 follow-up):
        routing it again would loop until a budget runs out, so hold with the cause instead. What
        the repair agent said goes with the evidence: it often names the cause ("the failure is an
        environment problem", Book lending 2026-10-25)."""
        said = next(
            (
                e.message
                for e in reversed(self.store.list_events(change.id))
                if e.station == target and e.kind == EventKind.agent
            ),
            "",
        )
        self.store.add_event(
            change.id,
            EventKind.decision,
            f"no progress: {sid} failed the same way again and {target} changed no code",
            station=sid,
            data={"no_progress": {**(change.last_routed.model_dump() if change.last_routed else {}), "repair": target}},
        )
        change.hold_class = "work"
        why = (
            f"no progress: {sid} failed the same way again after {target} changed no code; "
            "read the evidence (the cause may be outside the product), then resume or change the request"
        )
        note = f"\n--- what {target} said ---\n{said[-1500:]}" if said else ""
        return self._hold(change, sid, why, evidence + note)

    def _hold(self, change: Change, sid: str, why: str, evidence: str | None = None) -> None:
        change.status = ChangeStatus.held
        change.summary = f"held at {sid}: {why}"
        change.last_failure = evidence or change.last_failure
        self.store.add_event(
            change.id, EventKind.status, change.summary, station=sid, data={"evidence": (evidence or "")[-3000:]}
        )
        return None
