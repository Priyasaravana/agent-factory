"""Readiness checks and order preflight (phase 4, ADR-0015).

Before a change can spend model tokens, everything it will need is checked:

    agents    model credential, agent sandbox
    build     Docker-in-Docker          (the registry integration's check)
              Docker disk space         (warns only; `make clean-docker` frees it)
    deploy    cluster API, free app port (the deploy integration's check)
    scan      scanner configured
    publish   credential reference resolvable (per integration; never blocks)
    workflow  the active workflow keeps apps at readiness Level 3

A `failed` check blocks what it guards: every check guards new products, and all
but the app-port check also guard new iterations. `degraded` never blocks; it is
shown on the Integrations page and in the header. Results are cached and
refreshed at startup, every `preflight.interval_minutes`, on demand, and when a
gate finds them older than `preflight.max_age_seconds`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from agent_factory.models import CheckView, PreflightView
from agent_factory.providers.base import CheckContext, Readiness

if TYPE_CHECKING:
    from agent_factory.engine.pipeline import ChangeManager

log = logging.getLogger("agent_factory.preflight")

BLOCK_ALL = ["product", "change"]
_RANK = {"ready": 0, "degraded": 1, "failed": 2}


def parse_df(output: str) -> tuple[int, int] | None:
    """(percent used, free bytes) from `df -P` output, or None when it is not df output."""
    for line in reversed(output.strip().splitlines()):
        m = re.match(r"^\S+\s+\d+\s+(\d+)\s+(\d+)\s+(\d+)%\s+/\s*$", line.strip())
        if m:
            return int(m.group(3)), int(m.group(2)) * 1024
    return None


def _gib(n: int) -> str:
    return f"{n / 1024**3:.1f} GiB"


class PreflightFailed(Exception):
    def __init__(self, view: PreflightView, action: str) -> None:
        self.view, self.action = view, action
        failing = [c for c in view.checks if c.state == "failed" and action in c.blocks]
        self.problems = [f"{c.title}: {'; '.join(c.reasons)}" for c in failing]
        super().__init__(f"preflight failed for {view.blueprint} ({len(failing)} check(s)); nothing was started")


def _check(
    id: str,
    title: str,
    area: str,
    state: str,
    reasons: list[str],
    integration: str | None = None,
    blocks: list[str] | None = None,
) -> CheckView:
    return CheckView(
        id=id,
        title=title,
        area=area,
        state=state,
        reasons=reasons,
        integration=integration,
        blocks=list(BLOCK_ALL if blocks is None else blocks),
    )


class Preflight:
    def __init__(self, manager: ChangeManager) -> None:
        self.m = manager
        self.cache: dict[str, PreflightView] = {}
        self._lock = asyncio.Lock()
        self._loop: asyncio.Task[None] | None = None
        self.mapped_node_ports: set[int] | None = None  # learnt from the local cluster

    # --------------------------------------------------------------- API --
    async def blueprint(self, pl: str, max_age: float | None = None) -> PreflightView:
        max_age = self.m.cfg.preflight.max_age_seconds if max_age is None else max_age
        cached = self.cache.get(pl)
        if cached and (datetime.now(UTC) - cached.checked_at).total_seconds() <= max_age:
            return cached
        async with self._lock:
            view = await self._run(pl)
            self.cache[pl] = view
            return view

    async def all(self, max_age: float = 0) -> list[PreflightView]:
        return [await self.blueprint(pl, max_age) for pl in self.m.cfg.blueprints]

    async def gate(self, pl: str, action: str) -> PreflightView:
        """Raise PreflightFailed if a check guarding `action` ("product"/"change") failed.
        Integration checks may come from the cache; the in-memory checks (model,
        sandbox, ports, workflow) are always re-evaluated, so they are never stale."""
        view = self.refresh_local(await self.blueprint(pl))
        if self._blocked(view, action):
            view = await self.blueprint(pl, max_age=0)  # a cached failure may have been fixed
            if self._blocked(view, action):
                raise PreflightFailed(view, action)
        return view

    @staticmethod
    def _blocked(view: PreflightView, action: str) -> bool:
        return any(c.state == "failed" and action in c.blocks for c in view.checks)

    def refresh_local(self, view: PreflightView) -> PreflightView:
        live = self.m.settings.factory_mode == "live"
        fresh = {"model": self._model(live), "sandbox": self._sandbox(live), "ports": self._ports(view.blueprint)}
        checks = [fresh.get(c.id, c) for c in view.checks]
        state = max((c.state for c in checks), key=lambda st: _RANK.get(st, 2))
        view = view.model_copy(update={"checks": checks, "state": state})
        self.cache[view.blueprint] = view
        return view

    def start(self) -> None:
        if self._loop is None or self._loop.done():
            self._loop = asyncio.create_task(self._periodic())

    async def stop(self) -> None:
        if self._loop:
            self._loop.cancel()
            await asyncio.gather(self._loop, return_exceptions=True)

    async def _periodic(self) -> None:
        while True:
            try:
                for view in await self.all(max_age=0):
                    bad = [c.title for c in view.checks if c.state != "ready"]
                    log.info("preflight %s: %s%s", view.blueprint, view.state, f" ({', '.join(bad)})" if bad else "")
            except Exception:  # noqa: BLE001 - keep checking
                log.exception("preflight check crashed")
            await asyncio.sleep(max(60, self.m.cfg.preflight.interval_minutes * 60))

    # ------------------------------------------------------------ checks --
    async def _run(self, pl: str) -> PreflightView:
        start = time.perf_counter()
        line = self.m.cfg.blueprints[pl]
        env = self.m.providers.for_blueprint(pl)
        live = self.m.settings.factory_mode == "live"
        if live:
            await self.m.gateway.check()  # network call; _model then reads the cached state
            self._keep_gateway_prices()
        checks: list[CheckView] = [self._model(live), self._sandbox(live)]
        if line.target == "repo":  # an existing repo is read, never built or deployed (ADR-0031)
            checks.append(self._workflow(pl))
            return self._view(pl, env.environment, checks, start)
        checks.append(await self._docker_disk(live))  # only products that are built need it
        checks.append(self._toolchain(pl))
        checks.append(self._base_images(pl))
        # one check per distinct integration, reported under the capabilities it serves
        by_integration: dict[str, list[str]] = {}
        for cap in ("registry", "deploy", "scan", "publish"):
            by_integration.setdefault(getattr(env, cap).name, []).append(cap)
        for name, caps in by_integration.items():
            checks.append(await self._integration(name, caps, live))
        checks.append(self._ports(pl))
        checks.append(self._scanner(line.scan_command))
        checks.append(self._workflow(pl))
        return self._view(pl, env.environment, checks, start)

    @staticmethod
    def _view(pl: str, environment: str, checks: list[CheckView], start: float) -> PreflightView:
        state = max((c.state for c in checks), key=lambda s: _RANK.get(s, 2))
        return PreflightView(
            blueprint=pl,
            environment=environment,
            state=state,
            checked_at=datetime.now(UTC),
            duration_ms=int((time.perf_counter() - start) * 1000),
            checks=checks,
        )

    def _keep_gateway_prices(self) -> None:
        """The gateway's model prices (ADR-0056) into the state DB, where pricing reads them."""
        import json

        from agent_factory import pricing

        info = getattr(self.m.gateway, "model_info", None)
        if info:
            stamp = datetime.now(UTC).date().isoformat()
            self.m.store.set_meta(pricing.GATEWAY_META, json.dumps({"as_of": stamp, "body": info}))

    def _model(self, live: bool) -> CheckView:
        if not live:
            return _check("model", "Model access", "agents", "ready", ["dry-run: no model usage"])
        gw = self.m.gateway
        if gw.name != "direct":
            # behind a gateway (ADR-0036): its readiness is model access; the provider key lives there
            st = gw.state.state
            state = st if st in ("ready", "failed") else "degraded"
            reasons = list(gw.state.reasons)
            cred = self.m.cfg.model_gateway.credential
            if cred == "subscription" and not self.m.settings.claude_code_oauth_token:
                state, reasons = "failed", [*reasons, "subscription mode: set CLAUDE_CODE_OAUTH_TOKEN in .env"]
            return _check("model", "Model access", "agents", state, reasons)
        if self.m.settings.model_auth_configured():
            return _check("model", "Model access", "agents", "ready", ["model credential configured"])
        return _check(
            "model",
            "Model access",
            "agents",
            "failed",
            ["no model credential: set CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY in .env"],
        )

    def _sandbox(self, live: bool) -> CheckView:
        sb = self.m.sandbox
        if not live:
            return _check("sandbox", "Agent sandbox", "agents", "ready", ["dry-run: agents are simulated"])
        if sb is None:
            return _check(
                "sandbox",
                "Agent sandbox",
                "agents",
                "degraded",
                ["off: agents run in the factory container (development only)"],
            )
        state = sb.state.state
        if state == "ready":
            return _check("sandbox", "Agent sandbox", "agents", "ready", list(sb.state.reasons))
        if state == "failed":
            return _check("sandbox", "Agent sandbox", "agents", "failed", list(sb.state.reasons))
        return _check(
            "sandbox", "Agent sandbox", "agents", "degraded", ["preparing (first start builds the image); changes wait"]
        )

    async def _docker_disk(self, live: bool) -> CheckView:
        """Warn before Docker's disk fills (a full disk fails builds halfway). Never blocks.
        Measured on the kind node, whose filesystem is the Docker-in-Docker disk."""
        title = "Docker disk space"
        if not live:
            return _check("disk", title, "build", "ready", ["dry-run: no Docker disk in use"], blocks=[])
        node = f"{self.m.settings.cluster_name}-control-plane"
        res = await self.m.ex.run(f"docker exec {node} df -P /", timeout=15)
        measured = parse_df(res.whole()) if res.ok else None
        if measured is None:
            return _check("disk", title, "build", "ready", ["not measured: the cluster node is not running"], blocks=[])
        used, free = measured
        limit = self.m.cfg.preflight.docker_disk_warn_percent
        if used >= limit:
            return _check(
                "disk",
                title,
                "build",
                "degraded",
                [f"Docker disk {used}% full ({_gib(free)} free): run `make clean-docker` before builds start failing"],
                blocks=[],
            )
        return _check("disk", title, "build", "ready", [f"Docker disk {used}% full ({_gib(free)} free)"], blocks=[])

    async def _integration(self, name: str, caps: list[str], live: bool) -> CheckView:
        p = self.m.providers.integrations[name]
        title = f"{name} ({p.kind}): {', '.join(caps)}"
        if not live:
            return _check(f"integration:{name}", title, caps[0], "ready", ["dry-run: delivery is simulated"], name)
        try:
            r: Readiness = await asyncio.wait_for(
                p.check(CheckContext(self.m.cfg, self.m.settings, self.m.ex, self.m.secrets)), timeout=60
            )
        except Exception as exc:  # noqa: BLE001 - a crashing check is a failed check
            r = Readiness("failed", [f"check crashed: {type(exc).__name__}: {exc}"])
        if "mapped_node_ports" in r.data:
            self.mapped_node_ports = set(r.data["mapped_node_ports"]) or None  # none reported: don't restrict
        ref = self.m.cfg.integrations[name].auth.secret_ref
        if ref:
            ok, why = self.m.secrets.available(ref)
            if not ok:
                r.reasons.append(f"credential {ref} not available ({why})")
                if r.state == "ready":
                    r.state = "degraded"
        # publish-only integrations never block delivery: the Handover station reports "not pushed"
        blocks = [] if caps == ["publish"] else None
        state = r.state if r.state in _RANK else "failed"
        return _check(f"integration:{name}", title, caps[0], state, list(r.reasons), name, blocks)

    def _ports(self, pl: str) -> CheckView:
        if not self.m.uses_node_ports(pl):
            return _check(
                "ports",
                "Free app port",
                "deploy",
                "ready",
                ["apps get an ingress host: no port limit"],
                blocks=["product"],
            )
        line = self.m.cfg.blueprints[pl]
        free = self.m.free_node_ports(pl)
        usable = [p for p in free if self.mapped_node_ports is None or p in self.mapped_node_ports]
        mapped_note = []
        if self.mapped_node_ports is not None:
            mapped = [p for p in line.node_ports if p in self.mapped_node_ports]
            if len(mapped) < len(line.node_ports):
                mapped_note = [
                    f"the cluster maps {len(mapped)} of {len(line.node_ports)} configured app ports; "
                    "`make reset-cluster` maps them all (running apps must be re-delivered)"
                ]
        if not usable:
            return _check(
                "ports",
                "Free app port",
                "deploy",
                "failed",
                ["every app port is in use: archive a product you no longer need", *mapped_note],
                blocks=["product"],
            )
        state = "degraded" if mapped_note else "ready"
        return _check(
            "ports",
            "Free app port",
            "deploy",
            state,
            [f"{len(usable)} free app port(s)", *mapped_note],
            blocks=["product"],
        )

    def _toolchain(self, pl: str) -> CheckView:
        """The sandbox image provides what the blueprint's stack pack needs (ADR-0041 §4)."""
        from agent_factory.sandbox import toolchain

        pack = self.m.cfg.blueprints[pl].pack_binding
        if pack is None or not pack.toolchain:
            return _check("toolchain", "Stack toolchain", "agents", "ready", ["no toolchain declared"], blocks=[])
        layers = toolchain.layers_for(
            bp.pack_binding.toolchain for bp in self.m.cfg.blueprints.values() if bp.pack_binding
        )
        if gaps := toolchain.missing(pack.toolchain, toolchain.from_home(self.m.ws.factory_home), layers):
            return _check(
                "toolchain",
                "Stack toolchain",
                "agents",
                "failed",
                [f"pack {pack.source} needs {', '.join(gaps)}, which the sandbox image does not provide"],
            )
        return _check(
            "toolchain",
            "Stack toolchain",
            "agents",
            "ready",
            [f"{pack.source}: {', '.join(pack.toolchain)}"],
            blocks=[],
        )

    def _base_images(self, pl: str) -> CheckView:
        """The pack's approved base images and their registry sign-ins (ADR-0045). A missing sign-in
        is degraded, not failed: Build starts on the next approved image."""
        approved = self.m.cfg.blueprints[pl].base_images
        if not approved:
            return _check(
                "base-images", "Base images", "build", "ready", ["the Dockerfile's own base image"], blocks=[]
            )
        reasons, state = [], "ready"
        for b in approved:
            login = self.m.cfg.registry_logins.get(b.login) if b.login else None
            if b.login and login is None:
                reasons.append(f"{b.image}: registry_logins.{b.login} is not configured, so Build skips it")
                state = "degraded"
                continue
            if login is not None:
                from agent_factory.engine.stations import _login_name

                missing = [] if _login_name(login.username) else [login.username]
                missing += [] if self.m.secrets.available(login.token)[0] else [login.token]
                if missing:
                    reasons.append(f"{b.image}: {', '.join(missing)} not available, so Build skips it")
                    state = "degraded"
                    continue
            reasons.append(f"{b.image}: ready" + (f" (signed in to {login.registry})" if login else ""))
        return _check("base-images", "Base images", "build", state, reasons, blocks=[])

    def _scanner(self, scan_command: str | None) -> CheckView:
        if scan_command:
            return _check("scanner", "Image scanner", "scan", "ready", ["scan_command configured"], blocks=[])
        return _check(
            "scanner", "Image scanner", "scan", "degraded", ["no scan_command: images are not scanned"], blocks=[]
        )

    def _workflow(self, pl: str) -> CheckView:
        from agent_factory.workflow import workflow_warnings

        repo = self.m.cfg.blueprints[pl].target == "repo"
        lane = self.m.workflows.default_lane("repo" if repo else "factory", "assess" if repo else "new")
        wf = self.m.workflows[lane or ""]
        doc = wf.get(wf.active_version())
        missing = ("no quality-gate station", "no change-risk station")
        notes = [w for w in workflow_warnings(doc) if w.startswith(missing)]
        if notes:
            return _check("workflow", "Workflow", "workflow", "degraded", notes, blocks=[])
        return _check(
            "workflow",
            "Workflow",
            "workflow",
            "ready",
            [
                f"{pl} v{wf.active_version()} reads the repo, never changes it"
                if self.m.cfg.blueprints[pl].target == "repo"
                else f"{pl} v{wf.active_version()} holds apps to Level 3"
            ],
            blocks=[],
        )
