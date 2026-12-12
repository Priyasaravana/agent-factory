"""The `helm` deploy provider: Helm to any Kubernetes cluster, reached through an
ingress host per app (ADR-0026).

Each app is served at `<app>.<ingress_domain>`: no node ports, so no 20-app limit.
The product's chart must render an Ingress (the golden path ships one); a chart
without one fails deploy with that evidence, so the devops agent adds it.

settings:
    ingress_domain   apps live at <app>.<domain> (required), e.g. apps.example.com,
                     or localtest.me for the local ingress (resolves to 127.0.0.1)
    ingress_class    the cluster's IngressClass (default nginx)
    public_scheme    https (default) or http
    public_port      only if not the scheme's default (e.g. 8180 locally)
    tls              serve TLS from a per-app secret (default: scheme is https)
    cluster_issuer   cert-manager ClusterIssuer that creates that secret (optional)
    connect_via      host:port where the ENGINE reaches the ingress, when <app>.<domain>
                     does not resolve to it from the factory (local: dind:8180)
    kube_context     a context in the kubeconfig (optional)
    namespace_prefix default app-
    pull_secret_ref  secret reference to a dockerconfigjson, when the cluster needs a
                     login to pull (private GHCR …); becomes the app's imagePullSecret
auth.secret_ref      the kubeconfig (optional; default: the factory's own kubeconfig)

Acceptance runs in the sandbox, whose only exit is the egress allowlist: add
`*.<domain>:<port>` to sandbox.egress (readiness warns when it is missing), and for
the local ingress a route (sandbox.routes) to where the ingress listens.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Any

from agent_factory import blue_green, respond
from agent_factory.models import EventKind
from agent_factory.providers import app_network, pod_security
from agent_factory.providers.app_network import egress_steps
from agent_factory.providers.base import (
    CheckContext,
    ImageRef,
    ProviderError,
    Readiness,
    StepResult,
    file_limit,
    secret_data,
)
from agent_factory.providers.helm_release import HelmRelease
from agent_factory.telemetry import deploy as telemetry_deploy

if TYPE_CHECKING:
    from pathlib import Path

    from agent_factory.engine.stations import StationContext
    from agent_factory.models import Release

KUBECONFIG_ENV = "AF_KUBECONFIG"
PULL_ENV = "AF_PULL_SECRET"
PULL_SECRET_NAME = "factory-pull"  # noqa: S105 - a Kubernetes object name


class HelmProvider:
    kind = "helm"
    capabilities = frozenset({"deploy"})
    uses_node_ports = False
    validates_separately = True  # a change gets its own release at its own host (ADR-0046 slice 2)
    # deploy_colors: blue/green in production's release, the idle colour at <release>-next (slice 4)

    def __init__(self, name: str, settings: dict[str, Any] | None = None) -> None:
        self.name = name
        s = settings or {}
        self.domain = str(s.get("ingress_domain", "")).strip().strip(".").lower()
        if not self.domain:
            raise ProviderError(f"integration '{name}' (helm): settings.ingress_domain is required")
        self.ingress_class = str(s.get("ingress_class", "nginx"))
        self.scheme = str(s.get("public_scheme", "https")).lower()
        if self.scheme not in {"http", "https"}:
            raise ProviderError(f"integration '{name}' (helm): public_scheme must be http or https")
        self.port = int(s.get("public_port") or (443 if self.scheme == "https" else 80))
        self.tls = bool(s.get("tls", self.scheme == "https"))
        self.cluster_issuer = s.get("cluster_issuer")
        self.connect_via = s.get("connect_via")
        self.kube_context = s.get("kube_context")
        self.namespace_prefix = str(s.get("namespace_prefix", "app-"))
        self.pull_secret_ref = s.get("pull_secret_ref")
        self.settings = s

    # ----------------------------------------------------------- addresses --
    # the product's release, or the change's temporary one (`ctx.slot`, ADR-0046 slice 2)
    def host(self, ctx: StationContext) -> str:
        return f"{ctx.release_name}.{self.domain}"

    def namespace(self, ctx: StationContext) -> str:
        return f"{self.namespace_prefix}{ctx.release_name}"[:63]

    def _origin(self, host: str) -> str:
        default = 443 if self.scheme == "https" else 80
        return f"{self.scheme}://{host}" + ("" if self.port == default else f":{self.port}")

    def target(self, ctx: StationContext) -> str:
        return f"namespace {self.namespace(ctx)} via Helm ({self.name}), ingress host {self.host(ctx)}"

    def public_url(self, ctx: StationContext) -> str:
        return self._origin(self.host(ctx))

    def internal_url(self, ctx: StationContext) -> str:
        return self.public_url(ctx)  # the sandbox reaches it through the egress proxy

    def egress_rule(self) -> str:
        return f"*.{self.domain}:{self.port}"

    # ------------------------------------------------------------- commands --
    @property
    def _kube_ref(self) -> str | None:
        return getattr(getattr(self, "auth", None), "secret_ref", None)

    def _flags(self, tool: str) -> str:
        if not self.kube_context:
            return ""
        return (
            f" --kube-context {shlex.quote(self.kube_context)}"
            if tool == "helm"
            else (f" --context {shlex.quote(self.kube_context)}")
        )

    def _kube(self, body: str, kubeconfig: bool) -> str:
        """Wrap commands with a private kubeconfig file, removed when they end."""
        if not kubeconfig:
            return body
        return (
            f"set -e; K=$(mktemp); trap 'rm -f \"$K\"' EXIT; "
            f'printf %s "${KUBECONFIG_ENV}" > "$K"; export KUBECONFIG="$K"; {body}'
        )

    def _env(self, ctx: Any, purpose: str, capability: str = "deploy") -> tuple[dict[str, str], bool] | None:
        if not self._kube_ref:
            return {}, False
        value = (
            ctx.secret(self._kube_ref, purpose, f"{capability}:{ctx.providers.environment}")
            if hasattr(ctx, "change")
            else ctx.secret(self._kube_ref)
        )
        return ({KUBECONFIG_ENV: value}, True) if value is not None else None

    def _curl(self, url: str) -> str:
        connect = ""
        if self.connect_via:
            host = url.split("://", 1)[1].split("/", 1)[0].split(":")[0]
            connect = f" --connect-to {host}:{self.port}:{self.connect_via}"
        return f"curl -fsS{connect} {url}"

    # ------------------------------------------------------------ readiness --
    async def check(self, ctx: CheckContext | None) -> Readiness:
        import shutil

        missing = [t for t in ("helm", "kubectl") if shutil.which(t) is None]
        if missing:
            return Readiness("failed", [f"{', '.join(missing)} not installed in the factory image"])
        if ctx is None:
            return Readiness("ready", [f"apps at <app>.{self.domain}"])
        env = self._env(ctx, "readiness")
        if env is None:
            return Readiness("failed", [f"kubeconfig {self._kube_ref} not available"])
        kenv, kfile = env
        api = await ctx.cmd(self._kube(f"kubectl{self._flags('kubectl')} get --raw=/readyz", kfile), 15, kenv)
        if not api.ok:
            return Readiness("failed", [f"cluster API not ready: {api.output.strip()[-300:]}"])
        reasons = ["cluster API ready"]
        cls = await ctx.cmd(
            self._kube(f"kubectl{self._flags('kubectl')} get ingressclass {shlex.quote(self.ingress_class)}", kfile),
            15,
            kenv,
        )
        if not cls.ok:
            return Readiness(
                "failed", [*reasons, f"IngressClass '{self.ingress_class}' not found: install an ingress controller"]
            )
        reasons.append(f"IngressClass {self.ingress_class}; apps at {self._origin('<app>.' + self.domain)}")
        from agent_factory.sandbox.egress import Allowlist

        sandbox = getattr(ctx.cfg, "sandbox", None)
        rules = list(getattr(sandbox, "egress", []) or [])
        if (
            sandbox is not None
            and getattr(sandbox, "mode", "off") != "off"
            and not Allowlist(rules).allows(f"probe.{self.domain}", self.port)
        ):
            return Readiness(
                "degraded",
                [*reasons, f"acceptance can't reach the apps: add {self.egress_rule()} to sandbox.egress"],
            )
        return Readiness("ready", reasons)

    # --------------------------------------------------------------- deploy --
    async def deploy(self, ctx: StationContext, image: ImageRef) -> StepResult:
        """In place: the release's one Deployment runs `image` (rolling update)."""
        sets = [f"image.repository={image.repository}", f"image.tag={image.tag}"]
        return await self._upgrade(ctx, sets, str(image), self.host(ctx), color=None)

    async def deploy_colors(self, ctx: StationContext, live: str, images: dict[str, str], check: str) -> StepResult:
        """Blue/green (ADR-0046 slice 4): production's release with both colours' `images`, users
        sent to `live`. `check` is the colour this step is about: its pods are identified (revision
        and digest) and its address probed, the preview host for the idle colour, production's for
        the live one."""
        sets = blue_green.sets(live, images, self.preview_host(ctx))
        host = self.host(ctx) if check == live else self.preview_host(ctx)
        return await self._upgrade(ctx, sets, images[check], host, color=check)

    def preview_host(self, ctx: StationContext) -> str:
        return f"{blue_green.preview_release(ctx.release_name)}.{self.domain}"

    def preview_url(self, ctx: StationContext) -> str:
        return self._origin(self.preview_host(ctx))

    async def layout(self, ctx: StationContext) -> tuple[blue_green.Layout | None, str]:
        """What production runs now, from its Helm values: (layout, problem). (None, "") when
        nothing is installed yet."""
        env = self._env(ctx, "deploy")
        if env is None:
            return None, f"kubeconfig {self._kube_ref} not available"
        kenv, kfile = env
        values, why = await self._release(ctx, kenv, kfile).values()
        if values is None:
            return None, why
        found = blue_green.layout(values)
        if found is None:
            return None, "production's Helm values name no image the factory set"
        return found, ""

    async def renders_colors(self, ctx: StationContext) -> bool:
        """The product's chart renders blue and green (packs from slice 4 on). Dry-run renders
        nothing, so it is taken as yes there."""
        probe = {blue_green.BLUE: "probe/app:blue", blue_green.GREEN: "probe/app:green"}
        sets = blue_green.sets(blue_green.BLUE, probe, self.preview_host(ctx))
        # Inspect the complete render before the executor keeps only its output tail.
        # Both labels may precede a large manifest (or comments), so a truncated render
        # must never turn a colour-capable chart into an in-place release.
        labels = tuple(f"{blue_green.COLOR_LABEL}: {c}" for c in blue_green.COLORS)
        extract = (
            "import subprocess, sys; "
            "rendered = subprocess.check_output(sys.argv[1:], text=True); "
            f"print('\\n'.join(label for label in {labels!r} "
            "if label in rendered))"
        )
        command = f"helm template {shlex.quote(ctx.release_name)} {shlex.quote(ctx.blueprint.chart_path)} " + " ".join(
            f"--set {shlex.quote(x)}" for x in sets
        )
        res = await ctx.cmd(f"python3 -c {shlex.quote(extract)} {command}", timeout=120)
        if getattr(ctx.settings, "factory_mode", "live") != "live":
            return res.ok
        return res.ok and blue_green.renders_colors(res.whole())

    async def _upgrade(
        self, ctx: StationContext, values: list[str], image: str, probe_host: str, color: str | None
    ) -> StepResult:
        env = self._env(ctx, "deploy")
        if env is None:
            return StepResult(False, f"deployment failed: kubeconfig {self._kube_ref} not available")
        kenv, kfile = env
        ns, slug, host = self.namespace(ctx), ctx.release_name, self.host(ctx)
        chart = ctx.blueprint.chart_path
        h, k = f"helm{self._flags('helm')}", f"kubectl{self._flags('kubectl')}"
        sets = [
            *values,
            "service.type=ClusterIP",
            "ingress.enabled=true",
            f"ingress.host={host}",
            f"ingress.className={self.ingress_class}",
            f"ingress.tls={'true' if self.tls else 'false'}",
        ]
        render = await ctx.cmd(
            # in the release's namespace, so `.Release.Namespace` renders as installed (the allowlist checks it)
            f"helm template {slug} {chart} --namespace {ns} " + " ".join(f"--set {shlex.quote(x)}" for x in sets),
            timeout=120,
        )
        live = getattr(ctx.settings, "factory_mode", "live") == "live"  # dry-run renders nothing
        if not render.ok or (live and "kind: Ingress" not in render.whole()):
            return StepResult(
                False,
                "deployment failed: the chart has no Ingress",
                f"`helm template` of {chart} with ingress.enabled=true rendered no Ingress. The '{self.name}' "
                "target serves apps through an ingress host: add templates/ingress.yaml (values ingress.enabled, "
                "ingress.host, ingress.className, ingress.tls, ingress.annotations) and support service.type="
                f"ClusterIP and imagePullSecrets.\n{render.output[-1500:]}",
            )
        restricted = ctx.blueprint.app_egress == "restricted"
        if restricted and (problems := app_network.widening(render.whole(), live, ns)):
            # policies add up: the chart may not ship one that undoes the namespace's (S-02)
            return StepResult(
                False, "deployment failed: the chart widens the app's egress", app_network.refused(problems)
            )

        async def kube(cmd: str, timeout: float) -> Any:
            return await ctx.cmd(self._kube(cmd, kfile), timeout=timeout, env=kenv)

        # the cluster refuses pods the namespace's Pod Security level doesn't allow (S-05); a change's own
        # namespace counts production's level too, so validation never passes a chart production refuses
        production = f"{self.namespace_prefix}{ctx.product.slug}"[:63]
        label, why, note = await pod_security.prepare(ctx, k, ns, render.whole(), kube, also=(production,))
        if label is None:
            return StepResult(False, "deployment failed: the chart's pods need more than Pod Security allows", why)
        if note:
            await ctx.emit(EventKind.log, note, data={"pod_security": "baseline"})
        # telemetry (O4): the plan fails closed before anything is installed; its egress objects and the
        # bundled collector go in after the base policy, the app's chart gets only the OTEL_* environment
        tel = await telemetry_deploy.prepare(ctx, k, h, ns, kube)
        if isinstance(tel, StepResult):
            return tel
        kenv = {**kenv, **tel.env}
        # the namespace, then its egress policy and Pod Security level before the release, so no pod runs
        # without them (S-02, S-05)
        steps: list[str] = [*egress_steps(k, ns, ctx.blueprint.app_egress), label, *tel.steps]
        if ctx.slot:  # a temporary validation environment: findable by a person and by the sweep
            steps.append(
                f"{k} label namespace {ns} --overwrite agent-factory.io/validation={shlex.quote(ctx.change.id)} "
                f"agent-factory.io/product={shlex.quote(ctx.product.slug)}"
            )
        if self.pull_secret_ref:
            pull = ctx.secret(str(self.pull_secret_ref), "image pull secret", f"deploy:{ctx.providers.environment}")
            if pull is None:
                return StepResult(False, f"deployment failed: pull secret {self.pull_secret_ref} not available")
            kenv = {**kenv, PULL_ENV: pull}
            steps.append(
                f'printf %s "${PULL_ENV}" | {k} -n {ns} create secret generic {PULL_SECRET_NAME} '
                "--type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson=/dev/stdin "
                f"--dry-run=client -o yaml | {k} apply -f -"
            )
            sets.append(f"imagePullSecrets[0].name={PULL_SECRET_NAME}")
        if self.cluster_issuer:
            sets.append(f"ingress.annotations.cert-manager\\.io/cluster-issuer={self.cluster_issuer}")
        steps.append(
            f"{h} upgrade --install {slug} {chart} --namespace {ns} "
            + " ".join(f"--set {shlex.quote(x)}" for x in sets)
            + "".join(f" --set-string {shlex.quote(x)}" for x in tel.sets)
            + " --wait --timeout 5m"
        )
        res = await ctx.cmd(self._kube("; ".join(["set -e", *steps]), kfile), timeout=420, env=kenv)
        if not res.ok:
            return StepResult(False, "deployment failed", res.output[-2500:])
        if restricted:  # what the namespace really holds, after the release (`local.app_network_after`)
            if refusal := await app_network.after_release(ctx, k, ns, kube):
                return refusal
            if refusal := await telemetry_deploy.check(ctx, k, ns, kube, tel):
                return refusal
        url = self._origin(probe_host)
        smoke = await self._probe(ctx, ctx.blueprint.health_path, probe_host)
        if not smoke.ok:
            return StepResult(
                False,
                f"deployed, but {url}{ctx.blueprint.health_path} did not answer through the ingress",
                smoke.output[-2500:],
            )
        revision, digest, why = await self._release(ctx, kenv, kfile).installed(image, color)
        # what it installed, as far as the cluster says; the deploy station refuses to record an
        # incomplete release (fail closed, ADR-0046), so `why` travels with it
        where = f"{ns}" + (f", colour {color}" if color else "")
        return StepResult(
            True,
            f"deployed {image} to {where} (revision {revision}, {digest}); {url}{ctx.blueprint.health_path} ok",
            data={"url": url, "revision": revision, "digest": digest, "unidentified": why, "color": color},
        )

    async def _probe(self, ctx: StationContext, path: str, host: str | None = None) -> Any:
        url = self._origin(host or self.host(ctx)) + path
        return await ctx.cmd(
            f"for i in $(seq 1 30); do {self._curl(url)} && exit 0; sleep 2; done; exit 1",
            timeout=90,
        )

    # ---------------------------------------------------- run and maintain --
    async def read(self, ctx: StationContext, path: str, into: Path | None = None) -> Any:
        """One read-only request to the live product (the Operate watch, J4): no retries, bounded,
        never recorded. `into`: a file for what it answered (a metrics page, read whole: the
        executor keeps only an output's tail); else only whether it answered."""
        out = f"--max-filesize 2000000 -o {shlex.quote(str(into))}" if into else "-o /dev/null"
        curl = self._curl(self._origin(self.host(ctx)) + path).replace("curl -fsS", f"curl -fsS -m 8 {out}", 1)
        return await ctx.cmd(curl, timeout=15, retry=False, record=False)

    async def kube(
        self, ctx: StationContext, args: str, purpose: str, timeout: float = 300, max_bytes: int | None = None
    ) -> Any:
        """`kubectl` in the release's namespace, for the pack's data commands (backup, restore:
        J4). The output is never recorded: it can be the product's data. `max_bytes`: no file the
        command writes may grow past it (`ulimit -f`, in 512-byte blocks): a backup's redirect fails
        instead of filling the factory's disk."""
        env = self._env(ctx, purpose)
        if env is None:
            from agent_factory.executor import CommandResult

            return CommandResult("kubectl", 1, f"kubeconfig ({self._kube_ref}) not available")
        kenv, kfile = env
        body = f"kubectl{self._flags('kubectl')} -n {self.namespace(ctx)} {args}"
        return await ctx.cmd(
            file_limit(max_bytes) + self._kube(body, kfile), env=kenv, timeout=timeout, retry=False, record=False
        )

    def identity(self, ctx: StationContext) -> dict[str, str]:
        """Where a release of this product runs (ADR-0046), recorded at deploy and checked before a
        rollback acts on it. The cluster is the kube context, else the kubeconfig the integration uses."""
        return {
            "environment": ctx.providers.environment,
            "target": self.name,
            "cluster": self.kube_context or f"kubeconfig:{self._kube_ref or 'factory'}",
            "namespace": self.namespace(ctx),
            "helm_release": ctx.release_name,
        }

    def _release(self, ctx: StationContext, kenv: dict[str, str], kfile: bool) -> HelmRelease:
        async def run(cmd: str, timeout: float) -> Any:
            return await ctx.cmd(self._kube(cmd, kfile), timeout=timeout, env=kenv)

        return HelmRelease(
            run, f"helm{self._flags('helm')}", f"kubectl{self._flags('kubectl')}", ctx.release_name, self.namespace(ctx)
        )

    async def rollback(self, ctx: StationContext, release: Release) -> StepResult:
        """Restore `release` exactly, fail closed, and verify it through the ingress (ADR-0046;
        `HelmRelease.rollback`)."""
        env = self._env(ctx, "rollback", "rollback")  # the engine's restore, under its own capability
        if env is None:
            return StepResult(False, f"rollback refused: kubeconfig {self._kube_ref} not available")
        kenv, kfile = env

        async def probe(path: str) -> Any:
            return await self._probe(ctx, path)

        paths = [ctx.blueprint.health_path, ctx.blueprint.ready_path]
        return await self._release(ctx, kenv, kfile).rollback(release, self.identity(ctx), probe, paths)

    async def live_state(self, ctx: StationContext, release: Release) -> respond.Live:
        """What the product's release runs now, read-only and never recorded (incident response)."""
        env = self._env(ctx, "read the live release", "rollback")
        if env is None:
            return respond.Live(error=f"kubeconfig {self._kube_ref} not available")
        kenv, kfile = env

        async def run(cmd: str, timeout: float) -> Any:
            return await ctx.cmd(self._kube(cmd, kfile), timeout=timeout, env=kenv, retry=False, record=False)

        rel = HelmRelease(
            run, f"helm{self._flags('helm')}", f"kubectl{self._flags('kubectl')}", ctx.release_name, self.namespace(ctx)
        )
        return await rel.state(release.image, release.color)

    async def restart(self, ctx: StationContext, release: Release) -> StepResult:
        """Restart the release's Deployments and verify the health paths through the ingress (incident response)."""
        env = self._env(ctx, "restart the app", "rollback")  # the engine's restore, under its own capability
        if env is None:
            return StepResult(False, f"restart refused: kubeconfig {self._kube_ref} not available")
        kenv, kfile = env

        async def probe(path: str) -> Any:
            return await self._probe(ctx, path)

        paths = [ctx.blueprint.health_path, ctx.blueprint.ready_path]
        return await self._release(ctx, kenv, kfile).restart(release.color, probe, paths)

    async def read_secret(self, ctx: StationContext, name: str) -> dict[str, str] | None:
        """One of the app's Secrets, decoded and redacted (ADR-0044 §3); never recorded."""
        env = self._env(ctx, "acceptance sign-in")
        if env is None:
            return None
        kenv, kfile = env
        k = f"kubectl{self._flags('kubectl')}"
        res = await ctx.cmd(
            self._kube(f"{k} -n {self.namespace(ctx)} get secret {shlex.quote(name)} -o json", kfile),
            timeout=60,
            env=kenv,
            record=False,
        )
        return secret_data(res.whole()) if res.ok else None

    async def diagnostics(self, ctx: StationContext) -> str:
        env = self._env(ctx, "diagnostics")
        if env is None:
            return "kubeconfig not available"
        kenv, kfile = env
        ns, slug, k = self.namespace(ctx), ctx.release_name, f"kubectl{self._flags('kubectl')}"
        diag = await ctx.cmd(
            self._kube(
                f"{k} -n {ns} get pods,svc,ingress -o wide; "
                f"{k} -n {ns} get events --sort-by=.lastTimestamp | tail -20; "
                f"{k} -n {ns} describe pods | tail -60; "
                f"{k} -n {ns} describe ingress | tail -30; "
                f"{k} -n {ns} logs -l app.kubernetes.io/instance={slug} --tail=80 --all-containers",
                kfile,
            ),
            timeout=60,
            env=kenv,
        )
        return diag.output[-3500:]

    async def undeploy(self, ctx: StationContext) -> StepResult:
        env = self._env(ctx, "archive")
        if env is None:
            return StepResult(False, f"could not archive: kubeconfig {self._kube_ref} not available")
        kenv, kfile = env
        ns, slug = self.namespace(ctx), ctx.release_name
        cmd = self._kube(
            f"helm{self._flags('helm')} uninstall {slug} --namespace {ns} --ignore-not-found --wait --timeout 2m && "
            f"kubectl{self._flags('kubectl')} delete namespace {ns} --ignore-not-found --wait=false",
            kfile,
        )
        res = await ctx.cmd(cmd, timeout=180, env=kenv)
        if not res.ok:
            return StepResult(False, f"could not remove {slug} from {ns}", res.output[-2500:])
        return StepResult(True, f"removed {slug} and namespace {ns} ({self.name})")
