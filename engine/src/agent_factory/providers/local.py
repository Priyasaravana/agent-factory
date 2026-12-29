"""The `local` provider: today's laptop behaviour, unchanged.

registry  `kind load` the image into the local cluster
scan      the blueprint's `scan_command` (Trivy in dind)
deploy    Helm to kind, NodePort, curl the pack's liveness path (/healthz)
publish   `gh` with GITHUB_TOKEN from .env (moves to secret references in phase 2)
"""

from __future__ import annotations

import re
import shlex
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from agent_factory import respond
from agent_factory.executor import CommandResult, OutputCutOff
from agent_factory.models import EventKind, Product
from agent_factory.providers import app_network, pod_security
from agent_factory.providers.app_network import egress_steps
from agent_factory.providers.base import (
    CAPABILITIES,
    CheckContext,
    ImageRef,
    Readiness,
    StepResult,
    file_limit,
    secret_data,
)
from agent_factory.providers.helm_release import HelmRelease
from agent_factory.telemetry import deploy as telemetry_deploy

if TYPE_CHECKING:
    from agent_factory.engine.stations import StationContext
    from agent_factory.models import Release


def failed_detail(cmd: str, res: CommandResult) -> str:
    return f"`{cmd}` exited {res.returncode}:\n{res.output[-4000:]}"


def repo_name(repo_url: str | None) -> str | None:
    """`owner/repo` of a GitHub repository URL the factory published; None for anything else. Pure."""
    m = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", repo_url or "")
    return f"{m.group(1)}/{m.group(2)}" if m else None


def off_the_factory_site(url: str) -> str:
    """An app's address on another site than the factory UI (assessment 2026-11-15, S-04; pure).

    The UI is `http://localhost:8080`. Cookies are scoped by host, not port, so an app served on
    `localhost:<port>` would be sent the factory's session cookie with every request and would count
    as the same site for SameSite. `127.0.0.1` is the same machine and another site: an app there
    gets no factory cookie. (The gateway sends anyone who opens the UI on 127.0.0.1 to localhost,
    so the two never meet.) Any other host is left alone."""
    parts = urlsplit(url)
    if parts.hostname != "localhost":
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.replace("localhost", "127.0.0.1", 1)))


def namespace(product: Product) -> str:
    return f"app-{product.slug}"[:63]


class LocalProvider:
    kind = "local"
    capabilities = frozenset(CAPABILITIES)
    uses_node_ports = True
    # one node port per product: no second address, so a change validates in place and relies on
    # rollback (ADR-0046 slice 2)
    validates_separately = False

    def __init__(self, name: str = "local", settings: dict[str, Any] | None = None) -> None:
        self.name = name
        self.settings = settings or {}

    async def check(self, ctx: CheckContext | None) -> Readiness:
        """dind reachable, cluster API ready, and which app ports the cluster maps."""
        missing = [tool for tool in ("docker", "kind", "helm", "kubectl") if shutil.which(tool) is None]
        if missing:
            return Readiness("failed", [f"{', '.join(missing)} not installed in the factory image"])
        if ctx is None:
            return Readiness("ready", ["tools installed"])
        reasons: list[str] = []
        docker = await ctx.cmd("docker info --format '{{.ServerVersion}}'", timeout=15)
        if not docker.ok:
            return Readiness("failed", [f"Docker-in-Docker not reachable: {docker.output.strip()[-300:]}"])
        version = (docker.lines() or ["reachable"])[-1]
        reasons.append(f"Docker-in-Docker {version}")
        api = await ctx.cmd("kubectl get --raw=/readyz", timeout=15)
        if not api.ok:
            return Readiness(
                "failed", [*reasons, f"kind cluster API not ready: {api.output.strip()[-300:]} (make reset-cluster)"]
            )
        reasons.append("kind cluster API ready")
        ports = await ctx.cmd(f"docker port {ctx.settings.cluster_name}-control-plane", timeout=15)
        mapped = sorted({int(m) for m in re.findall(r"^(\d+)/tcp", ports.whole(), re.M)} - {6443})
        reasons.append(f"{len(mapped)} app ports mapped to the host")
        return Readiness("ready", reasons, data={"mapped_node_ports": mapped})

    # ------------------------------------------------------------ registry --
    def image_ref(self, ctx: StationContext, tag: str) -> ImageRef:
        return ImageRef(ctx.product.slug, tag)

    async def push(self, ctx: StationContext, local_image: str, ref: ImageRef) -> StepResult:
        cmd = f"kind load docker-image {local_image} --name {ctx.settings.cluster_name}"
        res = await ctx.cmd(cmd, timeout=1500)
        if not res.ok:
            return StepResult(False, "packaging failed at: kind load", failed_detail(cmd, res))
        return StepResult(True, "loaded", data={"image": str(ref)})

    # ---------------------------------------------------------------- scan --
    async def scan(self, ctx: StationContext, local_image: str) -> StepResult:
        template = ctx.blueprint.scan_command
        if not template:
            await ctx.emit(EventKind.decision, "security scan NOT run: no scan_command configured")
            return StepResult(True, "not scanned")
        import shlex
        import tempfile

        cmd = template.format(image=local_image)
        # The report is stdout, captured whole in a private temp file (the executor keeps only the
        # tail of stdout+stderr). The Build station parses and judges it (ADR-0042); the raw report
        # is never kept, only normalised findings.
        with tempfile.TemporaryDirectory(prefix="image-scan-") as tmp:
            report_file = Path(tmp) / "report.json"
            # through ctx.cmd so an infra failure is retried in place (ADR-0043): live run 2026-10-22,
            # Trivy's vulnerability DB download was cut off ("unexpected EOF") while the Mac slept,
            # and the failure went to the developer, who could not fix it. The report stays in the
            # file; this provider records its own summary below.
            res = await ctx.cmd(f"{cmd} > {shlex.quote(str(report_file))}", timeout=1500, record=False)
            stdout = report_file.read_text(errors="replace") if report_file.is_file() else ""
        report = stdout if stdout.strip() else res.whole()  # a fake executor answers on its output
        await ctx.emit(
            EventKind.command,
            f"{'✓' if res.ok else '✗'} {cmd} (exit {res.returncode}, {len(report)} bytes of report)",
            {"returncode": res.returncode, "output": "" if stdout.strip() else res.output[-3000:]},
        )
        data = {"report": report, "returncode": res.returncode, "timed_out": res.timed_out}
        if res.timed_out:
            return StepResult(False, "packaging failed at: image scan (timed out)", failed_detail(cmd, res), data)
        return StepResult(True, "scanned", failed_detail(cmd, res) if not res.ok else "", data)

    # -------------------------------------------------------------- deploy --
    def target(self, ctx: StationContext) -> str:
        return f"namespace {namespace(ctx.product)} on the local kind cluster"

    def internal_url(self, ctx: StationContext) -> str:
        return f"http://{ctx.settings.dind_host}:{ctx.product.host_port}"

    def public_url(self, ctx: StationContext) -> str:
        port = ctx.settings.public_app_port(ctx.product.host_port) if ctx.product.host_port else ctx.product.host_port
        return off_the_factory_site(f"{ctx.cfg.factory.public_app_base_url}:{port}")

    def identity(self, ctx: StationContext) -> dict[str, str]:
        """Where a release of this product runs (ADR-0046), recorded at deploy and checked before a
        rollback acts on it."""
        return {
            "environment": ctx.providers.environment,
            "target": self.name,
            "cluster": f"kind:{ctx.settings.cluster_name}",
            "namespace": namespace(ctx.product),
            "helm_release": ctx.product.slug,
        }

    def _release(self, ctx: StationContext) -> HelmRelease:
        async def run(cmd: str, timeout: float) -> CommandResult:
            return await ctx.cmd(cmd, timeout=timeout)

        return HelmRelease(run, "helm", "kubectl", ctx.product.slug, namespace(ctx.product))

    async def deploy(self, ctx: StationContext, image: ImageRef) -> StepResult:
        ns, slug = namespace(ctx.product), ctx.product.slug
        sets = [
            f"image.repository={image.repository}",
            f"image.tag={image.tag}",
            f"service.nodePort={ctx.product.node_port}",
        ]
        helm = (
            f"helm upgrade --install {slug} {ctx.blueprint.chart_path} --namespace {ns} --create-namespace "
            + " ".join(f"--set {x}" for x in sets)
            + " --wait --timeout 5m"
        )
        restricted = ctx.blueprint.app_egress == "restricted"
        # what the chart really renders, hooks included: checked before anything is installed
        render = await ctx.cmd(
            app_network.render_command("helm", slug, ctx.blueprint.chart_path, ns, sets), timeout=120
        )
        if not render.ok:
            return StepResult(False, "deployment failed: the chart does not render", render.output[-2500:])
        live = getattr(ctx.settings, "factory_mode", "live") == "live"
        # policies add up: the chart may not ship one that undoes the namespace's (S-02)
        if restricted and (problems := app_network.widening(render.whole(), live, ns)):
            return StepResult(
                False, "deployment failed: the chart widens the app's egress", app_network.refused(problems)
            )
        # the cluster refuses pods the namespace's Pod Security level doesn't allow (S-05)
        label, why, note = await pod_security.prepare(
            ctx, "kubectl", ns, render.whole(), lambda cmd, timeout: ctx.cmd(cmd, timeout=timeout)
        )
        if label is None:
            return StepResult(False, "deployment failed: the chart's pods need more than Pod Security allows", why)
        if note:
            await ctx.emit(EventKind.log, note, data={"pod_security": "baseline"})
        # telemetry (O4): decided before anything is installed (fail closed); on the local cluster bundled mode
        # runs the debug exporter, so nothing leaves the namespace
        tel = await telemetry_deploy.prepare(
            ctx, "kubectl", "helm", ns, lambda cmd, timeout: ctx.cmd(cmd, timeout=timeout)
        )
        if isinstance(tel, StepResult):
            return tel
        if tel.sets:
            helm = (
                helm.replace(" --wait --timeout 5m", "")
                + "".join(f" --set-string {shlex.quote(x)}" for x in tel.sets)
                + " --wait --timeout 5m"
            )
        # the namespace's egress policy and Pod Security level first, so no pod runs without them (S-02, S-05)
        steps = [*egress_steps("kubectl", ns, ctx.blueprint.app_egress), label, *tel.steps]
        net = await ctx.cmd("set -e; " + "; ".join(steps), timeout=300, env=tel.env or None)
        if not net.ok:
            return StepResult(
                False, "deployment failed: the namespace's egress policy and Pod Security level", net.output[-2500:]
            )
        res = await ctx.cmd(helm, timeout=420)
        if not res.ok:
            return StepResult(False, "deployment failed", res.output[-2500:])
        if restricted and (refusal := await self._installed_egress(ctx, ns)):
            return refusal
        if restricted and (
            refusal := await telemetry_deploy.check(
                ctx, "kubectl", ns, lambda cmd, timeout: ctx.cmd(cmd, timeout=timeout), tel
            )
        ):
            return refusal
        smoke = await self._probe(ctx, ctx.blueprint.health_path)
        if not smoke.ok:
            return StepResult(False, "deployment failed", smoke.output[-2500:])
        revision, digest, why = await self._release(ctx).installed(str(image))
        # what it installed, as far as the cluster says; the deploy station refuses to record an
        # incomplete release (fail closed, ADR-0046), so `why` travels with it
        return StepResult(
            True,
            f"deployed {image} to {ns} (revision {revision}, {digest}); {ctx.blueprint.health_path.lstrip('/')} ok",
            data={"revision": revision, "digest": digest, "unidentified": why},
        )

    async def _installed_egress(self, ctx: StationContext, ns: str) -> StepResult | None:
        """After the release: what the namespace really holds (a template can render differently on the
        cluster). A policy that allows egress besides the engine's is removed and the deploy fails."""
        return await app_network.after_release(ctx, "kubectl", ns, lambda cmd, timeout: ctx.cmd(cmd, timeout=timeout))

    async def _probe(self, ctx: StationContext, path: str) -> CommandResult:
        url = f"{self.internal_url(ctx)}{path}"
        return await ctx.cmd(
            f"for i in $(seq 1 30); do curl -fsS {url} && exit 0; sleep 2; done; exit 1",
            timeout=90,
        )

    # ---------------------------------------------------- run and maintain --
    async def read(self, ctx: StationContext, path: str, into: Path | None = None) -> CommandResult:
        """One read-only request to the live product (the Operate watch, J4): no retries, bounded,
        never recorded. `into`: a file for what it answered (a metrics page, read whole: the
        executor keeps only an output's tail); else only whether it answered."""
        out = f"--max-filesize 2000000 -o {shlex.quote(str(into))}" if into else "-o /dev/null"
        return await ctx.cmd(
            f"curl -fsS -m 8 {out} {self.internal_url(ctx)}{path}", timeout=15, retry=False, record=False
        )

    async def kube(
        self, ctx: StationContext, args: str, purpose: str, timeout: float = 300, max_bytes: int | None = None
    ) -> CommandResult:
        """`kubectl` in the product's namespace, for the pack's data commands (backup, restore:
        J4). The output is never recorded: it can be the product's data. `max_bytes`: no file the
        command writes may grow past it (`ulimit -f`, in 512-byte blocks): a backup's redirect fails
        instead of filling the factory's disk."""
        return await ctx.cmd(
            f"{file_limit(max_bytes)}kubectl -n {namespace(ctx.product)} {args}",
            timeout=timeout,
            retry=False,
            record=False,
        )

    async def archive_repo(self, ctx: StationContext) -> StepResult:
        """Archive the product's published repository on its host (retirement, J5): read-only from
        then on, history kept. Nothing was published: nothing to archive, and it says so."""
        name = repo_name(ctx.product.repo_url)
        if not name:
            return StepResult(True, "no published repository to archive", data={"archived": False})
        ref = getattr(getattr(self, "auth", None), "secret_ref", None) or "env://GITHUB_TOKEN"
        token = ctx.secret(ref, "archive the product's repository", "open-pr")
        if not token:
            return StepResult(False, f"repository NOT archived: no GitHub token ({ref} not available)")
        res = await ctx.cmd(f"gh repo archive {shlex.quote(name)} --yes", env={"GH_TOKEN": token}, timeout=120)
        if not res.ok:
            try:
                already = "already archived" in res.whole().lower()
            except OutputCutOff:
                already = False  # a cut-off answer proves nothing: it failed
            if not already:
                return StepResult(False, "archiving the repository failed", res.output[-1500:])
        return StepResult(True, f"repository {name} archived (read-only)", data={"archived": True, "repo": name})

    async def rollback(self, ctx: StationContext, release: Release) -> StepResult:
        """Restore `release` exactly, fail closed, and verify it (ADR-0046; `HelmRelease.rollback`)."""

        async def probe(path: str) -> CommandResult:
            return await self._probe(ctx, path)

        paths = [ctx.blueprint.health_path, ctx.blueprint.ready_path]
        return await self._release(ctx).rollback(release, self.identity(ctx), probe, paths)

    async def live_state(self, ctx: StationContext, release: Release) -> respond.Live:
        """What the product's release runs now, read-only and never recorded (incident response)."""
        return await self._release(ctx).state(release.image, release.color)

    async def restart(self, ctx: StationContext, release: Release) -> StepResult:
        """Restart the release's Deployments and verify the health paths (incident response)."""

        async def probe(path: str) -> CommandResult:
            return await self._probe(ctx, path)

        paths = [ctx.blueprint.health_path, ctx.blueprint.ready_path]
        return await self._release(ctx).restart(release.color, probe, paths)

    async def read_secret(self, ctx: StationContext, name: str) -> dict[str, str] | None:
        """One of the app's Secrets, decoded and redacted (ADR-0044 §3); never recorded."""
        res = await ctx.cmd(
            f"kubectl -n {namespace(ctx.product)} get secret {shlex.quote(name)} -o json", timeout=60, record=False
        )
        return secret_data(res.whole()) if res.ok else None

    async def diagnostics(self, ctx: StationContext) -> str:
        ns, slug = namespace(ctx.product), ctx.product.slug
        diag = await ctx.cmd(
            f"kubectl -n {ns} get pods -o wide; "
            f"kubectl -n {ns} get events --sort-by=.lastTimestamp | tail -20; "
            f"kubectl -n {ns} describe pods | tail -60; "
            f"kubectl -n {ns} logs -l app.kubernetes.io/instance={slug} --tail=80 --all-containers",
            timeout=60,
        )
        return diag.output[-3500:]

    async def undeploy(self, ctx: StationContext) -> StepResult:
        if ctx.slot:  # never mistake a temporary release for production: this target has none
            return StepResult(False, f"the local target has no temporary release {ctx.slot} to remove")
        ns, slug = namespace(ctx.product), ctx.product.slug
        cmd = (
            f"helm uninstall {slug} --namespace {ns} --ignore-not-found --wait --timeout 2m && "
            f"kubectl delete namespace {ns} --ignore-not-found --wait=false"
        )
        res = await ctx.cmd(cmd, timeout=180)
        if not res.ok:
            return StepResult(False, f"could not remove {slug} from {ns}", failed_detail(cmd, res))
        return StepResult(True, f"removed {slug} and namespace {ns} from the local cluster")

    # ------------------------------------------------------------- publish --
    async def publish(self, ctx: StationContext) -> StepResult:
        ws = ctx.ws
        repo = ws.product_dir(ctx.product.slug)
        ref = getattr(getattr(self, "auth", None), "secret_ref", None) or "env://GITHUB_TOKEN"
        token = ctx.secret(ref, "publish", "open-pr")
        if not token:
            await ctx.emit(EventKind.decision, f"publish NOT done: no GitHub token ({ref} not available)")
            return StepResult(True, f"NOT pushed ({ref} not available)")
        pub = ctx.cfg.policies.publish
        owner = self.settings.get("owner", getattr(pub, "owner", "")) or ""
        visibility = self.settings.get("visibility", getattr(pub, "visibility", "private"))
        env = {"GH_TOKEN": token}
        name = f"{owner}/{ctx.product.slug}" if owner else ctx.product.slug
        if not (await ws.git("remote get-url origin", repo)).ok:
            vis = "--private" if visibility == "private" else "--public"
            c = await ctx.cmd(  # not safe to repeat: a create that timed out may have created it (ADR-0043)
                f"gh repo create {name} {vis} --source . --remote origin", env=env, cwd=repo, timeout=120, retry=False
            )
            if not c.ok:
                return StepResult(False, "GitHub repo creation failed", c.output[-2500:])
        p = await ctx.cmd(
            "gh auth setup-git && git push -u origin main --tags --force-with-lease",
            env={**env, **ws.git_env_for(repo)},
            cwd=repo,
            timeout=300,
        )
        if not p.ok:
            return StepResult(False, "push to GitHub failed", p.output[-2500:])
        url = await ctx.cmd("gh repo view --json url -q .url", env=env, cwd=repo, timeout=60)
        lines = url.lines() if url.ok else []
        repo_url = next((ln.strip() for ln in lines if ln.strip().startswith("https://")), None)
        return StepResult(True, f"pushed to {repo_url or name}", data={"repo_url": repo_url})
