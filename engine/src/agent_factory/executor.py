"""Executor seam: where deterministic commands (docker, kind, helm, make) run.

v0: LocalExecutor runs them inside the factory container, talking to the
Docker-in-Docker daemon over TLS. Scaled: a KubernetesJobExecutor would run
each command in a sandboxed pod — same interface.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

TAIL_CHARS = 6000
# Output past this is not kept whole: code that decides on it refuses the result (OutputCutOff).
WHOLE_CHARS = 32_000_000


class OutputCutOff(RuntimeError):
    """A decision needed a command's complete output and only its tail is known."""

    def __init__(self, result: CommandResult) -> None:
        super().__init__(f"the output of `{result.command[:120]}` was cut off; deciding on its tail would guess")
        self.result = result


@dataclass
class CommandResult:
    """`output` is the tail of stdout+stderr, for people and the event log: show it, never decide on it.
    Code that decides on what a command printed (parses JSON, lists lines, looks for a label) calls
    `whole()`, which is the complete output or raises `OutputCutOff`. `truncated` says the tail is
    shorter than what was printed. `tests/test_output_cutoff.py` finds decision code reading `.output`."""

    command: str
    returncode: int
    output: str  # combined stdout+stderr, its last TAIL_CHARS
    timed_out: bool = False
    truncated: bool = False
    # the complete output when `truncated` (None: past WHOLE_CHARS, or a source that kept only the tail)
    complete: str | None = field(default=None, repr=False, compare=False)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def whole(self) -> str:
        """The complete output, for code that decides on it; raises OutputCutOff when only the tail is known."""
        if not self.truncated:
            return self.output
        if self.complete is None:
            raise OutputCutOff(self)
        return self.complete

    def lines(self) -> list[str]:
        """The complete output's non-empty lines, stripped (a listing: `git diff --name-only`, …)."""
        return [ln.strip() for ln in self.whole().splitlines() if ln.strip()]


def finished(command: str, returncode: int, text: str, timed_out: bool = False) -> CommandResult:
    """A result from a command's complete output: the tail for display, the whole kept for decisions."""
    if len(text) <= TAIL_CHARS:
        return CommandResult(command, returncode, text, timed_out)
    whole = text if len(text) <= WHOLE_CHARS else None
    return CommandResult(command, returncode, text[-TAIL_CHARS:], timed_out, truncated=True, complete=whole)


class Executor(Protocol):
    async def run(
        self,
        command: str,
        cwd: str | Path | None = None,
        timeout: float = 600,
        env: dict[str, str] | None = None,
    ) -> CommandResult: ...


class LocalExecutor:
    async def run(
        self,
        command: str,
        cwd: str | Path | None = None,
        timeout: float = 600,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, **(env or {})},
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return CommandResult(command, -1, f"timed out after {timeout}s", timed_out=True)
        return finished(command, proc.returncode or 0, out.decode(errors="replace"))


# Reports of the built-in tool stations when they find nothing (tools.py, ADR-0034)
CLEAN_SCANS = {
    "semgrep scan": '{"version": "2.1.0", "runs": []}',
    "osv-scanner": '{"results": []}',
    "--report-format json --report-path /dev/stdout": "[]",  # gitleaks
    " config --format json": '{"Results": []}',  # trivy config
    " image --quiet --format json": '{"SchemaVersion": 2, "Results": []}',  # trivy image (ADR-0042)
    "snyk code test": '{"version": "2.1.0", "runs": []}',
    "snyk test --all-projects": '{"version": "2.1.0", "runs": []}',
    "snyk iac test": '{"version": "2.1.0", "runs": []}',
    "/code-scanning/alerts": "[]",
    "/dependabot/alerts": "[]",
    "/secret-scanning/alerts": "[]",
}


_UPGRADE = re.compile(r"\bupgrade --install (\S+) ")
_SET = re.compile(r"--set (?:'([^']*)'|(\S+))")
_ROLLBACK = re.compile(r"\brollback (\S+) (\d+)\b")
_REVISION = re.compile(r"--revision (\d+)")
_UNINSTALL = re.compile(r"\buninstall (\S+) ")
_COLOR = re.compile(r"app\.kubernetes\.io/color=(\w+)")


def _values(command: str) -> dict[str, Any]:
    """The `--set a.b=c` values of a Helm command, nested as `helm get values -o json` prints them."""
    out: dict[str, Any] = {}
    for quoted, bare in _SET.findall(command.split(" upgrade --install ", 1)[-1]):
        key, _, value = (quoted or bare).partition("=")
        *path, last = re.split(r"(?<!\\)\.", key)
        node = out
        for part in path:
            node = node.setdefault(part.replace("\\.", "."), {})
        node[last.replace("\\.", ".")] = value
    return out


@dataclass
class FakeHelm:
    """A dry-run Helm: `upgrade --install` and `rollback` add revisions with the values they set,
    `uninstall` removes a release; `status`, `history`, `get values` and the pods' imageIDs (`get
    pods … jsonpath`, one colour's on a blue/green release) answer from them. The digest of an image
    is the SHA-256 of its name, so the same image always has the same digest."""

    releases: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # a mesh proxy in every pod, on its own image: digests are read for the app's containers only
    sidecar: str = "docker.io/istio/proxyv2:1.24.0=docker.io/istio/proxyv2@sha256:" + "f" * 64
    # what changed on the cluster behind Helm's back, per release (incident response, ADR-0049 §4):
    # `digest` (pods run another image), `replicas` (a Deployment scaled by hand), `crash` (a waiting reason;
    # a restart clears it unless `crash_persists`; `crash_until_rollback`: a rollback to an older release with other
    # values clears it, a code defect of the newer release). A Helm upgrade or rollback puts digest and replicas back.
    drift: dict[str, dict[str, Any]] = field(default_factory=dict)

    @staticmethod
    def digest(image: str) -> str:
        return "sha256:" + hashlib.sha256(image.encode()).hexdigest()

    @staticmethod
    def images(values: dict[str, Any]) -> dict[str, str]:
        """The image each colour runs (in place: blue only), from a revision's values."""
        from agent_factory import blue_green

        found = blue_green.layout(json.dumps(values))
        return dict(found.images) if found else {}

    def answer(self, command: str) -> tuple[int, str] | None:
        if "helm" not in command and "kubectl" not in command:
            return None
        # the app namespace's egress checks (`providers/app_network.py`): a chart that renders nothing to
        # refuse, and a namespace holding no policy besides the engine's
        if (" get networkpolicies" in command or " get clusterrolebindings" in command) and "-o json" in command:
            return 0, json.dumps({"items": []})
        # the namespaces' Pod Security level (`providers/pod_security.py`): none exists yet
        if " get namespace " in command and " --ignore-not-found -o json" in command:
            return 0, ""
        if "helm template " in command and " --namespace " in command:
            return 0, "# [dry-run] nothing rendered\n"
        if (live := self._live(command)) is not None:
            return live
        if m := _UPGRADE.search(command):
            name = m.group(1)
            self._heal(name)
            self._add(name, _values(command), "Upgrade complete" if name in self.releases else "Install complete")
            return 0, f"[dry-run] Release {name} has been upgraded."
        if m := _UNINSTALL.search(command):  # the release and its history go (a temporary one, archive)
            self.releases.pop(m.group(1), None)
            return 0, f"[dry-run] release {m.group(1)} uninstalled"
        if m := _ROLLBACK.search(command):
            name, rev = m.group(1), int(m.group(2))
            old = next((r for r in self.releases.get(name, []) if r["revision"] == rev), None)
            if old is None:
                return None
            newest = max((r["revision"] for r in self.releases.get(name, [])), default=rev)
            self._add(name, old["values"], f"Rollback to {rev}")
            self._heal(name)  # Helm's three-way merge puts the release's own manifest back
            d = self.drift.get(name)
            if (
                d
                and d.get("crash_until_rollback")
                and rev < newest
                and old["values"] != self.releases[name][-2]["values"]
            ):
                d.pop("crash", None)  # the crash was the newer release's own code: an older release runs fine
            return 0, "Rollback was a success! Happy Helming!"
        for name, revs in self.releases.items():
            if not revs or not re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", command):
                continue
            latest = revs[-1]
            if " status " in command and "-o json" in command:
                return 0, json.dumps(
                    {"name": name, "version": latest["revision"], "info": {"status": latest["status"]}}
                )
            if " history " in command and "-o json" in command:
                return 0, json.dumps([{k: r[k] for k in ("revision", "status", "description")} for r in revs])
            if " get values " in command:
                asked = _REVISION.search(command)
                row = next((r for r in revs if r["revision"] == int(asked.group(1))), None) if asked else latest
                return (0, json.dumps(row["values"])) if row else None
            if "get pods" in command and "jsonpath" in command:
                images = self.images(latest["values"])
                color = _COLOR.search(command)
                running = [images[color.group(1)]] if color and color.group(1) in images else list(images.values())
                lines = []
                for image in running:
                    repo = image.rsplit(":", 1)[0]
                    digest = self.drift.get(name, {}).get("digest") or self.digest(image)
                    app = f"docker.io/library/{image}=docker.io/library/{repo}@{digest}"
                    lines.append(f"|{app} {self.sidecar} ")
                return 0, "\n".join(lines) + "\n"
        if " get values " in command:  # a release Helm doesn't have
            return 1, "Error: release: not found"
        return None

    def _heal(self, name: str) -> None:
        d = self.drift.get(name)
        if d:
            d.pop("digest", None)
            d.pop("replicas", None)

    def _live(self, command: str) -> tuple[int, str] | None:
        """The cluster's side of a release (incident response): its manifest's workloads, their replicas and
        readiness, the pods' health, and a restart."""
        name = next(
            (
                n
                for n, revs in self.releases.items()
                if revs and re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", command)
            ),
            None,
        )
        if name is None:
            return None
        d = self.drift.get(name, {})
        crash = str(d.get("crash") or "")
        if " get manifest " in command:
            return 0, (
                f"---\nkind: Deployment\nmetadata:\n  name: {name}\nspec:\n  replicas: 1\n"
                f"---\nkind: StatefulSet\nmetadata:\n  name: {name}-postgres\nspec:\n  replicas: 1\n"
            )
        if "get deployments,statefulsets" in command:
            replicas = d.get("replicas", 1)
            ready = 0 if crash else replicas
            return 0, f"Deployment/{name}={replicas}={ready}\nStatefulSet/{name}-postgres=1=1\n"
        if "get pods" in command and "restartCount" in command:
            if crash:
                return 0, f"|false=7={crash} true=0= \n"
            return 0, "|true=0= true=0= \n"
        if "rollout restart deployment" in command:
            if crash and not d.get("crash_persists"):
                d.pop("crash", None)
            return 0, f"deployment.apps/{name} restarted"
        return None

    def latest_image(self, name: str) -> str | None:
        """What users of release `name` reach now (blue/green: the live colour)."""
        from agent_factory import blue_green

        revs = self.releases.get(name) or []
        return blue_green.values_image(json.dumps(revs[-1]["values"])) if revs else None

    def _add(self, name: str, values: dict[str, Any], description: str) -> None:
        revs = self.releases.setdefault(name, [])
        for r in revs:
            if r["status"] == "deployed":
                r["status"] = "superseded"
        revs.append({"revision": len(revs) + 1, "status": "deployed", "description": description, "values": values})


@dataclass
class FakeExecutor:
    """Dry-run / test executor. Succeeds unless a substring in `fail_on` matches.
    Each matching command fails once, then passes (simulates a fix loop)."""

    fail_on: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    # what a command prints, by a substring of it: scanners answer like a clean scan (ADR-0034).
    # A list answers in turn, its last entry from then on (a scan before and after a fix).
    scan_outputs: dict[str, str | list[str]] = field(default_factory=lambda: dict(CLEAN_SCANS))
    # what a failing command prints, by its `fail_on` needle (simulates an infra error, ADR-0043)
    fail_with: dict[str, str] = field(default_factory=dict)
    # Helm's release history and the pods it runs, so dry-run deploys and rollbacks (ADR-0046) see
    # real revisions, values and digests; `scan_outputs` still answers first
    helm: FakeHelm = field(default_factory=lambda: FakeHelm())

    async def run(
        self,
        command: str,
        cwd: str | Path | None = None,
        timeout: float = 600,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        self.calls.append(command)
        for needle in list(self.fail_on):
            if needle in command:
                self.fail_on.remove(needle)
                return CommandResult(
                    command, 1, self.fail_with.get(needle, f"[dry-run] simulated failure for '{needle}'")
                )
        await asyncio.sleep(0.05)
        for needle, output in self.scan_outputs.items():
            if needle in command:
                if isinstance(output, list):
                    output = output.pop(0) if len(output) > 1 else output[0]
                return CommandResult(command, 0, output)
        if (helm := self.helm.answer(command)) is not None:
            return CommandResult(command, *helm)
        return CommandResult(command, 0, f"[dry-run] ok: {command}")
