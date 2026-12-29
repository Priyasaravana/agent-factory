#!/usr/bin/env python3
"""Can this machine run a factory? What is installed, what is missing, and how to get it.
Python 3.9+ standard library only (macOS's own python3 is enough). It only looks: nothing is installed or changed.

    scripts/doctor.py              everything a start needs (`make doctor`; `make start` runs it first)
    scripts/doctor.py --offline    the same, without asking the registries
    scripts/doctor.py --guard      only: is Docker up, and would this folder take over another factory? (`make up`)

Exit 0: ready (warnings allowed). Exit 1: something required is missing; each line says what to do.
Credentials are reported as set or not set, never shown.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OK, WARN, FAIL = "ok", "warn", "missing"
DEFAULT_PROJECT = "agent-factory"  # docker-compose.yml's `name:`
DEFAULT_PORTS = {"FACTORY_UI_PORT": "8080", "FACTORY_APP_PORTS": "8081-8100", "FACTORY_INGRESS_PORT": "8180"}
MIN_COMPOSE = (2, 20)
GIB = 1024**3
FACTORY_UID = 10001  # the factory image's user (ADR-0018)
# docs/runbook.md: what a live run (a kind cluster, builds, a browser) needs. Practice mode runs on less.
LIVE_CPUS, LIVE_MEMORY = 6, 12
PRACTICE_CPUS, PRACTICE_MEMORY = 2, 4
DISK_WARN = 40
MODEL_KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK")
# hosts a build or a first start downloads from; any HTTP answer counts as reachable
HOSTS = {
    "https://registry-1.docker.io/v2/": "Docker Hub (base images)",
    "https://ghcr.io/v2/": "GitHub's registry (uv, the release images)",
    "https://pypi.org/simple/pip/": "PyPI (Python packages)",
    "https://registry.npmjs.org/react": "npm (the UI's packages)",
    "https://github.com": "GitHub (kind, Python builds, skills)",
    "https://dl.k8s.io/release/stable.txt": "Kubernetes downloads (kubectl)",
    "https://get.helm.sh": "Helm downloads",
    "https://api.anthropic.com": "Anthropic's API (live mode)",
}


@dataclass(frozen=True)
class Result:
    status: str
    name: str
    detail: str
    fix: str = ""


@dataclass(frozen=True)
class Tool:
    name: str
    why: str
    required: bool
    brew: str
    apt: str


TOOLS = (
    Tool("git", "clones the repo and keeps the products' history", True, "xcode-select --install", "sudo apt install git"),
    Tool("make", "runs the commands in the Makefile", True, "xcode-select --install", "sudo apt install make"),
    Tool("curl", "used by the check scripts", False, "brew install curl", "sudo apt install curl"),
    Tool("age", "encrypts backups: `make backup` and `make upgrade` refuse without it", False, "brew install age", "sudo apt install age"),
    Tool("uv", "runs the test suites and the browser test", False, "brew install uv", "curl -LsSf https://astral.sh/uv/install.sh | sh"),
    Tool("cosign", "checks the release images' signatures (the release rehearsal)", False, "brew install cosign", "see docs.sigstore.dev/cosign/system_config/installation"),
)  # fmt: skip


# ------------------------------------------------------------------ helpers --
def run(*cmd: str, timeout: float = 20) -> tuple[int, str]:
    """Exit code and stdout (stderr when it failed). 127 when the command isn't there."""
    try:
        res = subprocess.run(  # noqa: S603
            cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{cmd[0]}: no answer in {timeout:.0f}s"
    return res.returncode, (res.stdout if res.returncode == 0 else res.stderr or res.stdout).strip()


def dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(errors="replace").splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k and not k.startswith("#"):
                out[k.replace("export ", "", 1).strip()] = v.split(" #", 1)[0].strip().strip("\"'")
    return out


def settings(root: Path = ROOT) -> dict[str, str]:
    """This instance's settings as compose reads them: .env, then the shell over it."""
    env = dotenv(root / ".env")
    keys = ("COMPOSE_PROJECT_NAME", "FACTORY_MODE", *DEFAULT_PORTS)  # a model key reaches the factory from .env only
    return {**env, **{k: os.environ[k] for k in keys if k in os.environ}}


def parse_ports(value: str) -> list[int]:
    """'8080' or '8081-8100'. Pure; ValueError when it is neither."""
    m = re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", value.strip())
    if not m:
        raise ValueError(f"{value!r} is not a port or a range like 8081-8100")
    first, last = int(m.group(1)), int(m.group(2) or m.group(1))
    if not 1 <= first <= last <= 65535:
        raise ValueError(f"{value!r} is not a valid port range")
    return list(range(first, last + 1))


def port_free(port: int) -> bool:
    """Nothing on this machine listens there: neither a connection nor a bind on 127.0.0.1 meets anyone."""
    with socket.socket() as s:
        s.settimeout(0.3)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return False
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def same_folder(a: str, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


# ---------------------------------------------------- another factory's data --
def judge_instance(project: str, folders: list[str], has_volumes: bool, has_data: bool, root: Path) -> Result:
    """Pure but for samefile. Compose finds a factory by its project name alone, so a second folder with the
    same name would recreate the first one's containers on this folder's empty data, with its volumes."""
    fix = "give this folder its own name and ports: make instance NAME=af-test"
    others = sorted({f for f in folders if f and not same_folder(f, root)})
    if others:
        return Result(FAIL, "own instance", f"the factory '{project}' already belongs to {', '.join(others)}",
                      f"{fix}\n(moved that folder here? stop it first with `docker compose down`, which keeps its data)")  # fmt: skip
    if has_volumes and not folders and not has_data:
        return Result(FAIL, "own instance", f"a stopped factory '{project}' left its data on this machine", fix)
    return Result(OK, "own instance", f"'{project}', this folder only")


def check_instance(cfg: dict[str, str]) -> Result:
    project = cfg.get("COMPOSE_PROJECT_NAME") or DEFAULT_PROJECT
    label = f"label=com.docker.compose.project={project}"
    code, out = run("docker", "ps", "-a", "--filter", label, "--format",
                    '{{.Label "com.docker.compose.project.working_dir"}}')  # fmt: skip
    vcode, vols = run("docker", "volume", "ls", "-q", "--filter", label)
    if code or vcode:
        return Result(FAIL, "own instance", "could not list this machine's containers and volumes", "check `docker ps`")
    return judge_instance(project, out.split("\n") if out else [], bool(vols), (ROOT / ".factory-data").is_dir(), ROOT)


# ------------------------------------------------------------------- checks --
def start_docker_hint() -> str:
    if platform.system() == "Darwin":
        return "start Docker Desktop (or Rancher Desktop with the dockerd engine)"
    return (
        "sudo systemctl start docker; if it says permission denied: sudo usermod -aG docker $USER, then sign in again"
    )


def install_docker_hint() -> str:
    if platform.system() == "Darwin":
        return "brew install --cask docker   (then open it once)"
    return "docs.docker.com/engine/install (Engine and the compose plugin); on Windows use Docker Desktop with WSL 2"


def docker_info() -> dict | None:
    code, out = run("docker", "info", "--format", "{{json .}}")
    try:
        info = json.loads(out) if code == 0 else {}
    except json.JSONDecodeError:
        info = {}
    return info if info.get("ServerVersion") else None


def check_docker() -> tuple[Result, dict | None]:
    if shutil.which("docker") is None:
        return Result(FAIL, "docker", "not installed", install_docker_hint()), None
    info = docker_info()
    if info is None:
        return Result(FAIL, "docker", "installed, but it doesn't answer", start_docker_hint()), None
    return Result(OK, "docker", f"{info['ServerVersion']} on {info.get('OperatingSystem') or 'this machine'}"), info


def judge_compose(code: int, out: str) -> Result:
    m = re.search(r"(\d+)\.(\d+)", out) if code == 0 else None
    if m is None:
        return Result(FAIL, "docker compose", "the compose plugin is not installed",
                      "part of Docker Desktop; on Linux: sudo apt install docker-compose-plugin")  # fmt: skip
    if (int(m.group(1)), int(m.group(2))) < MIN_COMPOSE:
        return Result(
            FAIL, "docker compose", f"{out} is too old (needs {MIN_COMPOSE[0]}.{MIN_COMPOSE[1]}+)", "update Docker"
        )
    return Result(OK, "docker compose", out)


def normal_arch(name: str) -> str:
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(name.lower(), name.lower())


def judge_arch(docker_arch: str, machine: str) -> Result:
    engine, host = normal_arch(docker_arch), normal_arch(machine)
    title = {"amd64": "Intel/AMD (amd64)", "arm64": "ARM (arm64, Apple Silicon)"}
    if engine not in title:
        return Result(
            FAIL, "chip type", f"{docker_arch} has no factory image", "use an Intel/AMD or ARM 64-bit machine"
        )
    if host == "arm64" and engine == "amd64":
        return Result(WARN, "chip type", "Docker emulates Intel on an ARM chip: slow, and kind may not start",
                      "use the ARM build of Docker Desktop")  # fmt: skip
    return Result(OK, "chip type", title[engine])


def judge_resources(cpus: int, memory: int, live: bool) -> Result:
    """`memory` in bytes, as Docker reports it (a VM reports a little less than its setting)."""
    gib = memory / GIB
    need_c, need_m = (LIVE_CPUS, LIVE_MEMORY) if live else (PRACTICE_CPUS, PRACTICE_MEMORY)
    have = f"{cpus} CPUs, {gib:.1f} GB for Docker"
    if cpus < need_c or gib < need_m * 0.93:
        mode = "a live run" if live else "practice mode"
        return Result(WARN, "CPU and memory", f"{have}; {mode} wants {need_c} CPUs and {need_m} GB",
                      "Docker Desktop: Settings > Resources")  # fmt: skip
    note = "" if live or (cpus >= LIVE_CPUS and gib >= LIVE_MEMORY * 0.93) else (
        f" (enough for practice; a live run wants {LIVE_CPUS} CPUs and {LIVE_MEMORY} GB)")  # fmt: skip
    return Result(OK, "CPU and memory", have + note)


def judge_disk(free: int) -> Result:
    gb = free / GIB
    if gb < DISK_WARN:
        return Result(WARN, "disk", f"{gb:.0f} GB free; images and builds are more comfortable with {DISK_WARN} GB",
                      "free some space, or `make clean-docker` on a machine that already runs a factory")  # fmt: skip
    return Result(OK, "disk", f"{gb:.0f} GB free")


def check_tool(tool: Tool) -> Result:
    if shutil.which(tool.name):
        return Result(OK, tool.name, "installed")
    fix = tool.brew if platform.system() == "Darwin" else tool.apt
    return Result(FAIL if tool.required else WARN, tool.name, f"not installed: {tool.why}", fix)


def judge_model(cfg: dict[str, str]) -> Result:
    """Which model access is set, never its value."""
    names = {"ANTHROPIC_API_KEY": "an API key", "CLAUDE_CODE_OAUTH_TOKEN": "a Claude subscription", "CLAUDE_CODE_USE_BEDROCK": "Amazon Bedrock"}  # fmt: skip
    found = [k for k in MODEL_KEYS if cfg.get(k)]
    live = cfg.get("FACTORY_MODE") == "live"
    if not found:
        if live:
            return Result(FAIL, "model access", "live mode, and no model credential in .env",
                          "set ANTHROPIC_API_KEY (one key per factory: console.anthropic.com), or CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`")  # fmt: skip
        return Result(OK, "model access", "practice mode: no key needed, no model usage")
    if len(found) > 1:
        return Result(
            WARN, "model access", f"{' and '.join(found)} are both set", "keep one, so you know which is billed"
        )
    return Result(OK, "model access", f"{names[found[0]]} is set" + ("" if live else " (practice mode doesn't use it)"))


def judge_secrets(folder: Path, linux: bool) -> Result | None:
    """On Linux the factory's own user (uid 10001) reads the mounted `.secrets` with its real owners and modes; when it
    can't pass through the folder, it stops at start. Docker Desktop on a Mac hides this. None: nothing to say."""
    if not linux or not folder.is_dir():
        return None
    st = folder.stat()
    if st.st_uid != FACTORY_UID and not st.st_mode & 0o001:
        return Result(FAIL, "secrets folder", "the factory's user can't open .secrets", "chmod 711 .secrets")
    try:
        files = [f for f in folder.iterdir() if f.is_file()]
    except PermissionError:  # owned by the factory's user and closed to everyone else: fine
        return Result(OK, "secrets folder", "belongs to the factory's user")
    closed = sorted(f.name for f in files if f.stat().st_uid != FACTORY_UID and not f.stat().st_mode & 0o004)
    if closed:
        return Result(FAIL, "secrets folder", f"the factory's user can't read {', '.join(closed)}",
                      f"sudo chown {FACTORY_UID} " + " ".join(f".secrets/{n}" for n in closed))  # fmt: skip
    return Result(OK, "secrets folder", "readable by the factory's user")


def check_ports(cfg: dict[str, str], running: bool) -> list[Result]:
    titles = {"FACTORY_UI_PORT": "UI port", "FACTORY_APP_PORTS": "app ports", "FACTORY_INGRESS_PORT": "ingress port"}
    out = []
    for key, default in DEFAULT_PORTS.items():
        value = cfg.get(key) or default
        try:
            ports = parse_ports(value)
        except ValueError as e:
            out.append(Result(FAIL, titles[key], str(e), f"fix {key} in .env"))
            continue
        if key == "FACTORY_APP_PORTS" and len(ports) != 20:
            out.append(
                Result(FAIL, titles[key], f"{value} is {len(ports)} ports; the cluster maps 20", f"fix {key} in .env")
            )
            continue
        if running:
            out.append(Result(OK, titles[key], f"{value}, used by this factory"))
            continue
        busy = [p for p in ports if not port_free(p)]
        if busy:
            shown = ", ".join(map(str, busy[:4])) + ("…" if len(busy) > 4 else "")
            out.append(Result(FAIL, titles[key], f"{shown} in use by something else",
                              f"stop it, or choose free ports: make instance NAME=af-test  (or {key} in .env)"))  # fmt: skip
        else:
            out.append(Result(OK, titles[key], f"{value} free"))
    return out


def reachable(url: str) -> bool:
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=8).close()  # noqa: S310
    except urllib.error.HTTPError:
        return True  # it answered: 401 from a registry is what an anonymous request gets
    except Exception:  # noqa: BLE001 - DNS, TLS, proxy, timeout: all "not reachable from here"
        return False
    return True


def check_network(live: bool) -> Result:
    hosts = {u: t for u, t in HOSTS.items() if live or "anthropic" not in u}
    with ThreadPoolExecutor(len(hosts)) as pool:
        answers = pool.map(lambda url: (hosts[url], reachable(url)), hosts)
        bad = [title for title, up in answers if not up]
    if bad:
        return Result(
            WARN,
            "network",
            f"not reachable: {'; '.join(bad)}",
            "check the VPN, proxy or firewall: a first build downloads from these",
        )
    return Result(OK, "network", f"{len(hosts)} download hosts answer")


# ------------------------------------------------------------------- report --
def show(results: list[Result]) -> int:
    colour = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    paint = {OK: "32", WARN: "33", FAIL: "31"}
    for r in results:
        mark = f"\033[{paint[r.status]}m{r.status:<8}\033[0m" if colour else f"{r.status:<8}"
        print(f"  {mark}{r.name:<16}{r.detail}")
        for line in r.fix.splitlines() if r.status != OK else []:
            print(f"  {'':<24}-> {line}")
    failed = sum(r.status == FAIL for r in results)
    warned = sum(r.status == WARN for r in results)
    print()
    if failed:
        print(f"Not ready: {failed} to fix" + (f", {warned} to consider" if warned else "") + ".")
        return 1
    print("Ready" + (f", with {warned} to consider" if warned else "") + ".")
    return 0


def guard() -> int:
    docker, info = check_docker()
    results = [docker] if info is None else [check_instance(settings())]
    if results[0].status == OK:
        return 0
    print("refused:", file=sys.stderr)
    return show(results)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("--offline", action="store_true", help="don't ask the registries")
    p.add_argument(
        "--guard", action="store_true", help="only: Docker is up and this folder takes over no other factory"
    )
    args = p.parse_args(argv)
    if args.guard:
        return guard()
    cfg = settings()
    live = cfg.get("FACTORY_MODE") == "live"
    print(f"Factory check ({'live' if live else 'practice'} mode, {platform.system()} {platform.machine()})\n")
    docker, info = check_docker()
    results = [docker]
    if info is not None:
        results.append(judge_compose(*run("docker", "compose", "version", "--short")))
        results.append(judge_arch(str(info.get("Architecture", "")), platform.machine()))
        results.append(judge_resources(int(info.get("NCPU") or 0), int(info.get("MemTotal") or 0), live))
    results.append(judge_disk(shutil.disk_usage(ROOT).free))
    results += [check_tool(t) for t in TOOLS]
    running = False
    if info is not None:
        instance = check_instance(cfg)
        results.append(instance)
        code, ids = run("docker", "compose", "ps", "-q", "web") if (ROOT / ".env").is_file() else (1, "")
        running = instance.status == OK and code == 0 and bool(ids)
    results += check_ports(cfg, running)
    secrets = judge_secrets(ROOT / ".secrets", platform.system() == "Linux")
    results += [secrets] if secrets else []
    results.append(judge_model(cfg))
    if not args.offline:
        results.append(check_network(live))
    return show(results)


if __name__ == "__main__":
    sys.exit(main())
