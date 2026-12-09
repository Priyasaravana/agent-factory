#!/usr/bin/env python3
"""The stack packs' charts in every deploy strategy (ADR-0046 slice 4), rendered by real Helm.

For each pack chart: `helm lint` in place and blue/green, then `helm template` in place, a first
blue/green release, blue/green staged (blue serving, green new) and switched; each render is parsed
and checked for what the engine relies on: blue keeps the Deployment the app always had, the two
colours never select each other's pods, the Service sends users to the live colour only, the preview
reaches the idle colour only, every pod (postgres included) meets Pod Security restricted (S-05, the
engine's own `pod_security.assess`), and bad values fail the render. CI runs it (job `charts`).

usage: scripts/check-charts.py [chart ...]   (HELM=<command> to use another helm binary)
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine/src"))
from agent_factory.providers.pod_security import assess  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CHARTS = [ROOT / "packs/fastapi-service/template/deploy/chart", ROOT / "packs/nextjs-web/template/deploy/chart"]
HELM = shlex.split(os.environ.get("HELM", "helm"))
R = "t"  # release name
INGRESS = ["service.type=ClusterIP", "ingress.enabled=true", f"ingress.host={R}.apps.example.com", "ingress.tls=true"]


def bg(live: str, blue: str | None, green: str | None) -> list[str]:
    sets = ["strategy=blue-green", f"blueGreen.live={live}", f"blueGreen.previewHost={R}-next.apps.example.com"]
    for color, image in (("blue", blue), ("green", green)):
        repo, _, tag = (image or ":").rpartition(":")
        sets += [f"blueGreen.{color}.repository={repo}", f"blueGreen.{color}.tag={tag}"]
    return sets


def run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*HELM, *args], capture_output=True, text=True, check=False)


def render(chart: Path, sets: list[str]) -> dict[tuple[str, str], dict]:
    out = run(["template", R, str(chart), *[a for s in sets for a in ("--set", s)]])
    if out.returncode:
        raise AssertionError(f"helm template failed: {out.stderr.strip()[-600:]}")
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(out.stdout) if d}


def deployments(objs: dict) -> dict[str, dict]:
    return {name: d for (kind, name), d in objs.items() if kind == "Deployment"}


def pod_labels(d: dict) -> dict:
    return d["spec"]["template"]["metadata"]["labels"]


def selects(selector: dict, labels: dict) -> bool:
    return all(labels.get(k) == v for k, v in selector.items())


def check(chart: Path) -> list[str]:
    problems: list[str] = []

    def expect(ok: bool, what: str) -> None:
        if not ok:
            name = chart.parent.parent.parent.name if chart.name == "chart" and chart.parent.name == "deploy" else chart
            problems.append(f"{name}: {what}")

    for mode, sets in (("in place", INGRESS), ("blue/green", INGRESS + bg("blue", "app:1", "app:2"))):
        lint = run(["lint", str(chart), *[a for s in sets for a in ("--set", s)]])
        expect(lint.returncode == 0, f"helm lint ({mode}) failed: {lint.stdout.strip()[-400:]}")

    in_place = render(chart, ["image.repository=app", "image.tag=1", *INGRESS])
    deps = deployments(in_place)
    expect(list(deps) == [R], f"in place renders one Deployment named {R}, not {list(deps)}")
    blue = deps.get(R)
    if blue:
        expect(pod_labels(blue).get("app.kubernetes.io/color") == "blue", "in place, the Deployment is the blue colour")
        expect("app:1" in str(blue["spec"]["template"]["spec"]["containers"][0]["image"]), "in place runs `image`")
        expect(selects(in_place[("Service", R)]["spec"]["selector"], pod_labels(blue)), "the Service selects the app")
    expect(("Service", f"{R}-preview") not in in_place, "no preview in place")

    first = render(chart, [*INGRESS, *bg("blue", "app:1", None)])
    expect(list(deployments(first)) == [R], "a first blue/green release runs blue only")
    expect(("Ingress", f"{R}-preview") not in first, "no preview without an idle colour")

    for live, idle in (("blue", "green"), ("green", "blue")):
        objs = render(chart, [*INGRESS, *bg(live, "app:1", "app:2")])
        deps = deployments(objs)
        expect(sorted(deps) == sorted([R, f"{R}-green"]), f"blue/green renders {R} and {R}-green, not {sorted(deps)}")
        if len(deps) != 2:
            continue
        by_color = {pod_labels(d)["app.kubernetes.io/color"]: d for d in deps.values()}
        expect(set(by_color) == {"blue", "green"}, "one Deployment per colour")
        if set(by_color) != {"blue", "green"}:
            continue
        expect(by_color["blue"]["metadata"]["name"] == R, "blue keeps the name the app always had")
        if blue:
            expect(
                by_color["blue"]["spec"]["selector"] == blue["spec"]["selector"],
                "blue keeps the selector it had in place (a Deployment's selector can't change)",
            )
        for color, d in by_color.items():
            other = "green" if color == "blue" else "blue"
            mine = d["spec"]["selector"]["matchLabels"]
            expect(selects(mine, pod_labels(d)), f"{color}'s selector matches its own pods")
            expect(not selects(mine, pod_labels(by_color[other])), f"{color}'s selector never matches {other}'s pods")
        image = {c: d["spec"]["template"]["spec"]["containers"][0]["image"] for c, d in by_color.items()}
        expect(image == {"blue": "app:1", "green": "app:2"}, f"each colour runs its own image, not {image}")
        svc = objs[("Service", R)]["spec"]["selector"]
        expect(selects(svc, pod_labels(by_color[live])), f"users ({live} live) reach {live}")
        expect(not selects(svc, pod_labels(by_color[idle])), f"users ({live} live) never reach {idle}")
        preview = objs.get(("Service", f"{R}-preview"))
        expect(preview is not None, "an idle colour has a preview Service")
        if preview:
            expect(
                selects(preview["spec"]["selector"], pod_labels(by_color[idle])), "the preview reaches the idle colour"
            )
            expect(
                not selects(preview["spec"]["selector"], pod_labels(by_color[live])),
                "the preview never reaches users' colour",
            )
        ing = objs.get(("Ingress", f"{R}-preview"))
        expect(ing is not None and ing["spec"]["rules"][0]["host"] == f"{R}-next.apps.example.com", "preview host")
        expect(objs[("Ingress", R)]["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["name"] == R,
               "the main Ingress stays on the main Service")  # fmt: skip

    # the namespace enforces restricted for these charts (S-05): every pod meets it, in each strategy
    for mode, sets in (
        ("in place", ["image.repository=app", "image.tag=1", "postgres.enabled=true", *INGRESS]),
        ("blue/green", ["postgres.enabled=true", *INGRESS, *bg("blue", "app:1", "app:2")]),
    ):
        out = run(["template", R, str(chart), *[a for s in sets for a in ("--set", s)]])
        base, strict = assess(out.stdout) if out.returncode == 0 else ([out.stderr.strip()[-300:]], [])
        expect(not base and not strict, f"Pod Security restricted ({mode}): {base + strict}")
        expect("kind: StatefulSet" in out.stdout, f"postgres renders ({mode}), so its pod is checked too")

    for bad, why in (
        (["strategy=canary"], "an unknown strategy"),
        ([*bg("green", "app:1", None)], "a live colour without an image"),
        (
            ["strategy=blue-green", "blueGreen.live=purple", "blueGreen.blue.repository=app", "blueGreen.blue.tag=1"],
            "an unknown colour",
        ),
    ):
        out = run(["template", R, str(chart), *[a for s in bad for a in ("--set", s)]])
        expect(out.returncode != 0, f"{why} must fail the render")
    return problems


FACTORY_CHART = ROOT / "deploy/helm/agent-factory"
_DIGEST = "@sha256:" + "a" * 64


def check_factory_chart() -> list[str]:
    """The factory's own chart (phase E): renders with images by digest, refuses a tag alone, keeps one engine
    (Recreate, one replica), keeps the data on uninstall, and lets only the gateway reach the engine and auth."""
    sets = [f"images.{n}=ghcr.io/acme/agent-factory-{n}:v0.1.0{_DIGEST}" for n in ("factory", "auth", "web")]
    args = ["template", "af", str(FACTORY_CHART), "--namespace", "factory"]
    secrets = ["--set", "secrets.factory=factory-secrets", "--set", "secrets.auth=auth-secrets"]
    out = run([*args, *[a for s in sets for a in ("--set", s)], *secrets])
    if out.returncode:
        return [f"factory chart: helm template failed: {out.stderr.strip()[-600:]}"]
    docs = [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]
    problems: list[str] = []
    by = {(d["kind"], d["metadata"]["name"]): d for d in docs}
    engine = by.get(("Deployment", "factory"))
    if not engine or engine["spec"].get("replicas") != 1 or engine["spec"]["strategy"]["type"] != "Recreate":
        problems.append("factory chart: the engine must be one replica, replaced with Recreate")
    pvcs = [d for d in docs if d["kind"] == "PersistentVolumeClaim"]
    if len(pvcs) != 3 or any(p["metadata"].get("annotations", {}).get("helm.sh/resource-policy") != "keep" for p in pvcs):
        problems.append("factory chart: every volume is kept on uninstall")
    if ("NetworkPolicy", "agent-factory-ingress") not in by:
        problems.append("factory chart: no NetworkPolicy keeping the engine and auth behind the gateway")
    proof = by.get(("Secret", "agent-factory-gateway-proof"), {}).get("stringData", {})
    if len(str(proof.get("secret", ""))) != 64:
        problems.append("factory chart: the gateway proof is not 64 hex characters")
    for name, uid in (("factory", 10001), ("auth", 10002)):
        deployment = by.get(("Deployment", name))
        if not deployment:
            problems.append(f"factory chart: missing {name} Deployment")
            continue
        pod = deployment["spec"]["template"]["spec"]
        nonroot_secrets = [v["secret"] for v in pod["volumes"] if "secret" in v]
        if (
            not nonroot_secrets
            or pod.get("securityContext", {}).get("fsGroup") != uid
            or any(s.get("defaultMode") != 0o440 for s in nonroot_secrets)
        ):
            problems.append(f"factory chart: {name}'s Secret volumes must be readable by its group only")
    if engine:
        app = next(c for c in engine["spec"]["template"]["spec"]["containers"] if c["name"] == "factory")
        sc = app.get("securityContext", {})
        if sc.get("runAsUser") != 10001 or sc.get("capabilities", {}).get("drop") != ["ALL"]:
            problems.append("factory chart: the engine runs as uid 10001 with no capabilities")
    tag_only = run([*args, "--set", "images.factory=ghcr.io/acme/agent-factory:v0.1.0", *[a for s in sets[1:] for a in ("--set", s)]])
    if tag_only.returncode == 0:
        problems.append("factory chart: an image without a digest rendered")
    live = run([*args, *[a for s in sets for a in ("--set", s)], "--set", "factoryEnv.factory_mode=live"])
    if live.returncode == 0 or "FACTORY_MODE=dry-run only" not in live.stderr:
        problems.append("factory chart: live mode must be refused until sidecar isolation is verified")
    lint = run(["lint", str(FACTORY_CHART), *[a for s in sets for a in ("--set", s)]])
    if lint.returncode:
        problems.append(f"factory chart: helm lint failed: {lint.stdout.strip()[-600:]}")
    return problems


COLLECTOR = ROOT / "cluster/charts/telemetry-collector"


def check_collector() -> list[str]:
    """The factory-owned telemetry collector chart (O4): rendered with the engine's own values, it keeps the
    least-privilege profile (`telemetry.collector.chart_problems`); a tag without a digest fails the render."""
    import json
    import tempfile

    from agent_factory.models import TelemetryEgress, TelemetrySettings
    from agent_factory.telemetry import collector

    t = TelemetrySettings(
        mode="bundled",
        endpoint="https://otlp.example.net",
        credentials_ref="env://OTLP_TOKEN",
        egress=TelemetryEgress(enforcement="cidr", cidrs=["203.0.113.0/24"]),
    )
    image = "otel/opentelemetry-collector-contrib:0.120.0@sha256:" + "a" * 64
    vals = collector.values(
        t, image=image, factory_id="f" * 32, product_id="p1", product_release=R, product_port=80,
        metrics_path="/metrics", ns="app-t",
    )  # fmt: skip
    problems: list[str] = []
    with tempfile.NamedTemporaryFile("w", suffix=".json") as fh:
        json.dump(vals, fh)
        fh.flush()
        out = run(["template", f"{R}-telemetry", str(COLLECTOR), "--namespace", "app-t", "-f", fh.name])
        if out.returncode:
            return [f"collector: helm template failed: {out.stderr.strip()[-600:]}"]
        problems += [f"collector: {p}" for p in collector.chart_problems(out.stdout)]
        lint = run(["lint", str(COLLECTOR), "-f", fh.name])
        if lint.returncode:
            problems.append(f"collector: helm lint failed: {lint.stdout.strip()[-600:]}")
        vals["image"]["reference"] = "otel/opentelemetry-collector-contrib:latest"
        fh.seek(0)
        fh.truncate()
        json.dump(vals, fh)
        fh.flush()
        if run(["template", f"{R}-telemetry", str(COLLECTOR), "-f", fh.name]).returncode == 0:
            problems.append("collector: an image without a digest rendered")
    return problems


def main() -> int:
    charts = [Path(a) for a in sys.argv[1:]] or CHARTS
    problems = [p for chart in charts for p in check(chart)]
    if not sys.argv[1:]:
        problems += check_factory_chart()
        problems += check_collector()
    for p in problems:
        print(f"FAIL {p}")
    print(f"{'FAILED' if problems else 'ok'}: {len(charts)} chart(s), {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
