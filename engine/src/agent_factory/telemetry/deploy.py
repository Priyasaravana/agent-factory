"""Telemetry at deploy time (O4): what the deploy providers run before and after a product's release.

Before the release (`prepare`): read which APIs the cluster serves, decide the plan (`egress.plan`, fail
closed), render the engine's egress objects and, in `bundled` mode, the collector's values; the steps apply
them in the same script as the release, after the base policy, so no pod runs without them. The app's chart
gets only the `OTEL_*` environment.

After the release (`check`): read back every kind that can widen egress, by owner (`egress.classify`), then
run the live enforcement check from a probe pod with the exporter's labels. Drift is re-applied and fails
the deploy; this release's widening objects are removed and fail it; anything not ours that widens holds
the change for a person and is never touched. The result is evidence:
`artifacts/<change>/telemetry-egress.json`.
"""

from __future__ import annotations

import json
import shlex
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_factory.failures import FailureClass
from agent_factory.models import EventKind
from agent_factory.providers.base import StepResult
from agent_factory.telemetry import collector, egress

Run = Callable[[str, float], Awaitable[Any]]
TOKEN_ENV = collector.TOKEN_ENV


@dataclass
class Prepared:
    plan: egress.Plan
    steps: list[str] = field(default_factory=list)  # before the release, in the deploy script
    sets: list[str] = field(default_factory=list)  # --set-string for the app's chart
    env: dict[str, str] = field(default_factory=dict)  # the script's environment (a credential, never argv)
    docs: list[dict[str, Any]] = field(default_factory=list)
    apis: set[str] = field(default_factory=set)
    factory_id: str = ""

    @property
    def active(self) -> bool:
        return self.plan.mode != "off"


def _live(ctx: Any) -> bool:
    return getattr(ctx.settings, "factory_mode", "live") == "live"


def _factory_id(ctx: Any) -> str:
    from agent_factory.telemetry import factory_id

    return factory_id(ctx.store)


def _escape(value: str) -> str:
    """A value for `helm --set-string`: commas and backslashes escaped."""
    return value.replace("\\", "\\\\").replace(",", "\\,")


def _apply(kubectl: str, docs: list[dict[str, Any]]) -> str:
    text = "\n---\n".join(json.dumps(d, sort_keys=True) for d in docs)
    return f"printf %s {shlex.quote(text)} | {kubectl} apply -f -"


def _metrics(ctx: Any) -> tuple[str, int]:
    op = getattr(ctx.blueprint, "operate", None)
    path = op.metrics.path if op is not None and op.metrics is not None else "/metrics"
    return path, 80


def _cleanup(kubectl: str, helm: str, ns: str, release: str, fid: str, apis: set[str]) -> list[str]:
    """Telemetry turned off: remove this factory's telemetry objects and collector, nothing else."""
    sel = f"{egress.ROLE}=telemetry-egress,{egress.FACTORY_ID}={fid}"
    kinds = ["networkpolicies.networking.k8s.io"] + [
        m.resource for m in egress.MECHANISMS.values() if m.resource and m.api in apis
    ]
    coll = collector.release_name(release)
    return [
        f"{kubectl} -n {ns} delete {','.join(sorted(set(kinds)))} -l {sel} --ignore-not-found",
        f"if {helm} status {coll} --namespace {ns} >/dev/null 2>&1; then {helm} uninstall {coll} --namespace {ns}; fi",
    ]


async def prepare(ctx: Any, kubectl: str, helm: str, ns: str, run: Run) -> Prepared | StepResult:
    """Decide and render; a StepResult is a refusal (nothing installed)."""
    t = getattr(ctx.product, "telemetry", None)
    fid = _factory_id(ctx)
    release = ctx.release_name
    listed = await run(f"{kubectl} api-versions", 60)
    apis = egress.served(listed.whole()) if listed.ok and _live(ctx) else set()
    cfg = ctx.cfg.telemetry
    p = egress.plan(t, apis, cfg.supported_for_production)
    prepared = Prepared(plan=p, apis=apis, factory_id=fid)
    if t is None or t.mode == "off":
        if _live(ctx):
            prepared.steps = _cleanup(kubectl, helm, ns, release, fid, apis)
        return prepared
    if not p.ok:
        return StepResult(False, "deployment refused: telemetry egress can't be enforced as set", p.refusal)
    if t.mode == "existing" and t.credentials_ref:
        return StepResult(
            False,
            "deployment refused: telemetry credentials in existing mode",
            "In existing mode the organisation's collector receives from the product's pods; a token per pod is "
            "not supported (it would sit in the app's environment). Point the pods at a collector that "
            "authenticates the namespace by network, or use bundled mode with the backend token.",
        )
    if t.mode == "bundled" and not cfg.collector_image:
        return StepResult(
            False,
            "deployment refused: no pinned collector image",
            "Set telemetry.collector_image in the factory config to an image pinned by digest "
            "(scripts/pin-images.py --resolve --write pins it); the factory never pulls a moving tag.",
        )
    docs = egress.render(t, p, ns, fid, ctx.product.id)
    path, port = _metrics(ctx)
    if scrape := egress.ingress_for_scrape(t, ns, port, fid, ctx.product.id):
        docs.append(scrape)
    prepared.docs = docs
    # stale objects of an earlier setting are removed after the release, by readback (never by guessing)
    if docs:
        prepared.steps.append(_apply(kubectl, docs))
    if t.mode == "bundled":
        if t.endpoint and t.credentials_ref:
            token = ctx.secret(t.credentials_ref, "telemetry export token", f"deploy:{ctx.providers.environment}")
            if token is None:
                return StepResult(False, f"deployment refused: telemetry token {t.credentials_ref} not available")
            prepared.env[TOKEN_ENV] = token
            prepared.steps.append(
                f'printf %s "${TOKEN_ENV}" | {kubectl} -n {ns} create secret generic {collector.SECRET_NAME} '
                f"--from-file={TOKEN_ENV}=/dev/stdin --dry-run=client -o yaml | {kubectl} apply -f -"
            )
        vals = collector.values(
            t,
            image=str(cfg.collector_image),
            factory_id=fid,
            product_id=ctx.product.id,
            product_release=release[:50],
            product_port=port,
            metrics_path=path,
            ns=ns,
        )
        chart = str(Path(ctx.settings.factory_home) / cfg.collector_chart)
        prepared.steps.append(
            f"printf %s {shlex.quote(json.dumps(vals))} | {helm} upgrade --install {collector.release_name(release)} "
            f"{shlex.quote(chart)} --namespace {ns} -f - --wait --timeout 3m"
        )
    env = collector.pod_env(
        t, factory_id=fid, product_id=ctx.product.id, ns=ns, product_release=release[:50], service=ctx.product.slug
    )
    prepared.sets = [f"env.{k}={_escape(v)}" for k, v in sorted(env.items())]
    if t.mode == "existing" and t.metrics_delivery == "org-scrape":
        prepared.sets += [
            f"podAnnotations.{k.replace('.', chr(92) + '.')}={_escape(v)}"
            for k, v in collector.scrape_annotations(path, port).items()
        ]
    return prepared


def _read_commands(kubectl: str, ns: str, apis: set[str]) -> list[str]:
    out = []
    for api, resource, cluster in egress.READ_BACK:
        if api.startswith("rbac."):
            continue  # bindings: `app_network.after_release` judges them by the same owner test, just before
        if api.startswith("networking.k8s.io/") or api in apis:
            out.append(f"{kubectl} get {resource} -o json" if cluster else f"{kubectl} -n {ns} get {resource} -o json")
    return out


async def check(ctx: Any, kubectl: str, ns: str, run: Run, prepared: Prepared) -> StepResult | None:
    """Readback by owner, then the live enforcement check; None when both pass (or telemetry is off and nothing
    widens). Dry-run has no cluster: nothing to read."""
    if not _live(ctx):
        return None
    objects: list[dict[str, Any]] = []
    for cmd in _read_commands(kubectl, ns, prepared.apis):
        got = await run(cmd, 60)
        found = egress.items(got.whole()) if got.ok else None
        if found is None:
            return StepResult(
                False,
                "deployment failed: telemetry egress can't be proved",
                f"`{cmd}` could not be read, so isolation can't be proved (an adapter whose objects can't be read "
                f"counts as preview on this cluster):\n{got.output[-800:]}",
            )
        kind = cmd.split(" get ")[1].split(".")[0]
        for o in found:
            if o.get("kind") in (None, "?"):
                o["kind"] = _KIND.get(kind, kind)
        objects += found
    ns_got = await run(f"{kubectl} get namespace {ns} -o json", 60)
    try:
        ns_labels = json.loads(ns_got.whole()).get("metadata", {}).get("labels", {}) if ns_got.ok else {}
    except ValueError:
        ns_labels = {}
    rb = egress.classify(
        objects,
        ns=ns,
        ns_labels=ns_labels,
        factory_id=prepared.factory_id,
        release=ctx.release_name,
        want=egress.expected(prepared.docs),
    )
    evidence: dict[str, Any] = {
        "mode": prepared.plan.mode,
        "mechanism": prepared.plan.mechanism,
        "tier": prepared.plan.tier,
        "notes": prepared.plan.notes,
        "readback": {
            "drifted": [f.text() for f in rb.drifted],
            "stale": [f.text() for f in rb.stale],
            "release": [f.text() for f in rb.release],
            "foreign": [f.text() for f in rb.foreign],
        },
    }
    for f in rb.stale:
        await run(
            f"{kubectl} -n {ns} delete {shlex.quote(_resource(f.kind))} {shlex.quote(f.name)} --ignore-not-found", 60
        )
    problems: list[str] = []
    if rb.release:
        for f in rb.release:
            where = f"-n {ns} " if f.namespace else ""
            await run(
                f"{kubectl} {where}delete {shlex.quote(_resource(f.kind))} {shlex.quote(f.name)} --ignore-not-found", 60
            )
        problems += [f"{f.text()} (this release's; removed)" for f in rb.release]
    if rb.drifted:
        if prepared.docs:
            await run(_apply(kubectl, prepared.docs), 60)
        problems += [f"{f.text()} (re-applied)" for f in rb.drifted]
    if rb.foreign:
        names = "; ".join(f.text() for f in rb.foreign)
        why = (
            "an object the factory doesn't own widens the product's egress, and the factory never changes or "
            f"deletes what isn't its own: {names}. A platform operator changes or accepts it; resume reads again."
        )
        from agent_factory.engine.stations import Stop

        ctx.stop = Stop(FailureClass.decision, why, rule="foreign_egress")
        _write(ctx, evidence)
        return StepResult(False, "deployment held: something the factory doesn't own widens the app's egress", why)
    if problems:
        _write(ctx, evidence)
        return StepResult(
            False, "deployment failed: the app's egress isn't what the engine applied", "\n- ".join(["", *problems])
        )
    if prepared.active:
        enforced = await _enforcement(ctx, kubectl, ns, run, prepared)
        evidence["enforcement"] = {"ok": enforced.ok, "results": enforced.results}
        _write(ctx, evidence)
        if not enforced.ok:
            return StepResult(
                False,
                "deployment failed: telemetry egress is not enforced on this cluster",
                "The live enforcement check failed:\n- " + "\n- ".join(enforced.problems),
            )
        await ctx.emit(
            EventKind.log,
            f"telemetry egress proved live ({prepared.plan.mechanism or 'debug exporter'}, {prepared.plan.tier})",
            data={"telemetry_egress": evidence["enforcement"], "tier": prepared.plan.tier},
        )
    return None


_KIND = {
    "networkpolicies": "NetworkPolicy",
    "rolebindings": "RoleBinding",
    "clusterrolebindings": "ClusterRoleBinding",
    "ciliumnetworkpolicies": "CiliumNetworkPolicy",
    "ciliumclusterwidenetworkpolicies": "CiliumClusterwideNetworkPolicy",
    "fqdnnetworkpolicies": "FQDNNetworkPolicy",
    "egressfirewalls": "EgressFirewall",
    "globalnetworkpolicies": "GlobalNetworkPolicy",
    "clusternetworkpolicies": "ClusterNetworkPolicy",
    "serviceentries": "ServiceEntry",
    "adminnetworkpolicies": "AdminNetworkPolicy",
    "baselineadminnetworkpolicies": "BaselineAdminNetworkPolicy",
}


def _resource(kind: str) -> str:
    for res, k in _KIND.items():
        if k == kind:
            return res
    return kind.lower() + "s"


async def _enforcement(ctx: Any, kubectl: str, ns: str, run: Run, prepared: Prepared) -> egress.Enforcement:
    image = ctx.cfg.telemetry.probe_image
    t = ctx.product.telemetry
    checks = egress.cases(t, prepared.plan)
    if not image:
        return egress.Enforcement(
            False,
            [],
            ["no pinned probe image (telemetry.probe_image): set it with scripts/pin-images.py --resolve --write"],
        )
    name = f"af-egress-probe-{uuid.uuid4().hex[:8]}"
    labels = dict(egress.COLLECTOR_LABELS) if prepared.plan.mode == "bundled" else {"agent-factory.io/probe": "app"}
    pod = egress.probe_pod(ns, name, labels, image, egress.probe_script(checks))
    try:
        await run(_apply(kubectl, [pod]), 60)
        await run(f"{kubectl} -n {ns} wait --for=jsonpath='{{.status.phase}}'=Succeeded pod/{name} --timeout=120s", 150)
        logs = await run(f"{kubectl} -n {ns} logs pod/{name}", 60)
        return egress.judge_enforcement(logs.whole() if logs.ok else "", checks)
    finally:
        await run(f"{kubectl} -n {ns} delete pod {name} --ignore-not-found --wait=false", 60)


def _write(ctx: Any, evidence: dict[str, Any]) -> None:
    ws = getattr(ctx, "ws", None)
    if ws is None:
        return
    out = Path(ws.data_dir) / "artifacts" / ctx.change.id
    out.mkdir(parents=True, exist_ok=True)
    (out / "telemetry-egress.json").write_text(json.dumps(evidence, indent=2, sort_keys=True))
