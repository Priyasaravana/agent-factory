#!/usr/bin/env python3
"""Every image the factory is built from or runs is pinned by digest, and every tool it downloads by
checksum (S-07). Python 3 standard library only.

    scripts/pin-images.py --check      offline: every FROM, COPY --from and compose image carries
                                       @sha256:…, and each downloaded tool has a pinned checksum
                                       for every architecture (CI `images`, tests/test_locked_images.py)
    scripts/pin-images.py --resolve    online (needs `docker buildx`): what each tag points at now, and
                                       the checksums the tools' release hosts publish for the pinned
                                       versions. A pinned checksum that differs from the published one
                                       fails (a wrong pin, or a changed download); a digest that is no
                                       longer its tag's newest is only reported (Dependabot moves it).
    scripts/pin-images.py --check-compose
                                       before compose pulls (make up / upgrade, CI e2e): every image it
                                       will really use, .env overrides applied, is pinned by digest
    scripts/pin-images.py --resolve --write
                                       pin what --resolve found into the files (to add a new image or
                                       move a tool's version: change the tag or version, then run this)

A reference keeps its tag next to the digest (`python:3.12-slim-bookworm@sha256:…`), so a reader and
Dependabot still see which version it is; the digest decides what is pulled.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILES = [
    "images/factory/Dockerfile",
    "images/auth/Dockerfile",
    "images/sandbox/Dockerfile",
    "web/Dockerfile",
]
COMPOSE = "docker-compose.yml"
ARCHES = ("amd64", "arm64")
# Downloaded tools in the factory image: version ARG -> the checksum file its release host publishes
TOOLS = {
    "KUBECTL": "https://dl.k8s.io/release/{v}/bin/linux/{arch}/kubectl.sha256",
    "HELM": "https://get.helm.sh/helm-{v}-linux-{arch}.tar.gz.sha256sum",
}
TOOL_FILE = "images/factory/Dockerfile"
# Images the engine runs on a product's cluster (telemetry O4), kept in the factory config by digest:
# config key -> the tag to resolve. Change a tag here, then --resolve --write pins it into CONFIG.
CONFIG = ".agent-factory/config.yaml"
CLUSTER_IMAGES = {
    "collector_image": "otel/opentelemetry-collector-contrib:0.120.0",
    "probe_image": "curlimages/curl:8.12.1",
}

_FROM = re.compile(r"^FROM\s+(?:--platform=\S+\s+)?(?P<ref>\S+)(?:\s+AS\s+(?P<stage>\S+))?", re.I | re.M)
_COPY_FROM = re.compile(r"^COPY\s+(?:--\S+\s+)*?--from=(?P<ref>\S+)", re.I | re.M)
_IMAGE = re.compile(r"^\s*image:\s*(?P<raw>\S+)", re.M)
_VAR = re.compile(r"\$\{[A-Z0-9_]+:-(?P<default>[^}]*)\}")
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
# variables that once replaced a whole compose image, so a tag alone could get in; refused if still set
RETIRED = {"LITELLM_IMAGE": "set LITELLM_REPO and LITELLM_DIGEST instead (a digest is required)"}


@dataclass(frozen=True)
class Ref:
    file: str
    ref: str  # as written: tag, tag@digest or digest

    @property
    def pinned(self) -> bool:
        return bool(_DIGEST.search(self.ref))

    @property
    def tag(self) -> str:
        return self.ref.split("@", 1)[0]


def refs(root: Path = ROOT) -> list[Ref]:
    """Every image reference in the Dockerfiles and the compose file (not earlier build stages)."""
    out: list[Ref] = []
    for name in DOCKERFILES:
        text = (root / name).read_text()
        stages: set[str] = set()
        for m in _FROM.finditer(text):
            ref = m.group("ref")
            if ref.lower() != "scratch" and ref not in stages:
                out.append(Ref(name, ref))
            if m.group("stage"):
                stages.add(m.group("stage"))
        for m in _COPY_FROM.finditer(text):
            ref = m.group("ref")
            if ref not in stages and not ref.isdigit():
                out.append(Ref(name, ref))
    for m in _IMAGE.finditer((root / COMPOSE).read_text()):
        raw = m.group("raw").strip("\"'")
        out.append(Ref(COMPOSE, _VAR.sub(lambda v: v.group("default"), raw)))  # the defaults, as shipped
    return out


def tool_pins(root: Path = ROOT) -> dict[str, dict[str, str | None]]:
    """For each tool: its version and the pinned checksum per architecture (None when not pinned)."""
    text = (root / TOOL_FILE).read_text()
    out: dict[str, dict[str, str | None]] = {}
    for tool in TOOLS:
        v = re.search(rf"^ARG {tool}_VERSION=(\S+)", text, re.M)
        pins: dict[str, str | None] = {"version": v.group(1) if v else None}
        for arch in ARCHES:
            s = re.search(rf"^ARG {tool}_SHA256_{arch.upper()}=([0-9a-f]{{64}})$", text, re.M)
            pins[arch] = s.group(1) if s else None
        out[tool] = pins
    return out


def config_images(root: Path = ROOT) -> dict[str, str | None]:
    """The cluster images as the factory config sets them (None: not pinned yet, so refused at use)."""
    text = (root / CONFIG).read_text() if (root / CONFIG).is_file() else ""
    out: dict[str, str | None] = {}
    for key in CLUSTER_IMAGES:
        m = re.search(rf"^\s+{key}:\s*(\S+)\s*$", text, re.M)
        out[key] = None if m is None or m.group(1) in ("null", "~", '""') else m.group(1)
    return out


def check(root: Path = ROOT) -> list[str]:
    """Pure (reads files only): every problem, empty when everything is pinned."""
    problems = [f"{r.file}: {r.ref} is not pinned by digest (@sha256:…)" for r in refs(root) if not r.pinned]
    problems += [
        f"{CONFIG}: telemetry.{k} {v} is not pinned by digest (@sha256:…)"
        for k, v in config_images(root).items()
        if v is not None and not _DIGEST.search(v)
    ]
    for tool, pins in tool_pins(root).items():
        if not pins["version"]:
            problems.append(f"{TOOL_FILE}: no ARG {tool}_VERSION")
        problems += [f"{TOOL_FILE}: no ARG {tool}_SHA256_{a.upper()}" for a in ARCHES if not pins[a]]
    return problems


# ------------------------------------------- what compose will really pull --
def check_compose(config: dict, env: dict[str, str]) -> list[str]:
    """Pure: the problems in `docker compose config --format json` (every profile, this install's .env
    and environment applied). Every service that pulls an image must name it by digest, whatever an
    override set; a retired override variable is refused rather than silently ignored."""
    problems = [f"{k} is set in the environment or .env: {why}" for k, why in RETIRED.items() if env.get(k)]
    for name, svc in sorted((config.get("services") or {}).items()):
        image = svc.get("image")
        if image and not svc.get("build") and not _DIGEST.search(str(image)):
            problems.append(f"service {name}: {image} is not pinned by digest (@sha256:<64 hex>)")
    return problems


def _dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k and not k.startswith("#"):
                out[k.removeprefix("export ").strip()] = v.strip().strip("\"'")
    return out


def compose_config(root: Path = ROOT) -> dict:
    def run(*args: str) -> str:
        res = subprocess.run(  # noqa: S603
            ["docker", "compose", *args],  # noqa: S607
            cwd=root,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "docker compose config failed")
        return res.stdout

    profiles = [p for p in run("config", "--profiles").split() if p]
    flags = [x for p in profiles for x in ("--profile", p)]
    return dict(json.loads(run(*flags, "config", "--format", "json")))


# ------------------------------------------------------------------ online --
def digest_of(tag: str) -> str:
    res = subprocess.run(  # noqa: S603
        ["docker", "buildx", "imagetools", "inspect", tag, "--format", "{{json .Manifest}}"],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"{tag}: {res.stderr.strip() or 'inspect failed'}")
    return str(json.loads(res.stdout)["digest"])


def published_sum(tool: str, version: str, arch: str) -> str:
    url = TOOLS[tool].format(v=version, arch=arch)
    with urllib.request.urlopen(url, timeout=60) as r:  # noqa: S310 - fixed https hosts
        text = r.read().decode().strip()
    s = text.split()[0]
    if not re.fullmatch(r"[0-9a-f]{64}", s):
        raise RuntimeError(f"{url}: not a sha256: {text[:80]!r}")
    return s


def resolve(write: bool, root: Path = ROOT) -> int:
    failed = 0
    found: dict[str, str] = {}
    for r in refs(root):
        if r.tag in found:
            continue
        try:
            found[r.tag] = digest_of(r.tag)
        except RuntimeError as exc:
            print(f"FAIL  {exc}")
            failed = 1
            continue
    for r in refs(root):
        d = found.get(r.tag)
        if d is None:
            continue
        want = f"{r.tag}@{d}"
        state = "ok   " if r.ref == want else ("stale" if r.pinned else "UNPINNED")
        print(f"{state} {r.file}: {want}")
    current = config_images(root)
    for key, tag in CLUSTER_IMAGES.items():
        try:
            found[tag] = digest_of(tag)
        except RuntimeError as exc:
            print(f"FAIL  {exc}")
            failed = 1
            continue
        want = f"{tag}@{found[tag]}"
        print(f"{'ok   ' if current.get(key) == want else 'UNPINNED'} {CONFIG}: telemetry.{key}: {want}")
    sums: dict[str, str] = {}
    for tool, pins in tool_pins(root).items():
        for arch in ARCHES:
            try:
                s = published_sum(tool, str(pins["version"]), arch)
            except (OSError, RuntimeError) as exc:
                print(f"FAIL  {tool} {pins['version']} {arch}: {exc}")
                failed = 1
                continue
            sums[f"{tool}_SHA256_{arch.upper()}"] = s
            pinned = pins[arch]
            if pinned and pinned != s:
                print(f"FAIL  {tool} {pins['version']} {arch}: pinned {pinned}, published {s}")
                failed = 1
            else:
                print(f"{'ok   ' if pinned else 'UNPINNED'} ARG {tool}_SHA256_{arch.upper()}={s}")
    if write:
        _write(root, found, sums)
    return failed


def _write(root: Path, digests: dict[str, str], sums: dict[str, str]) -> None:
    cfg = root / CONFIG
    if cfg.is_file():
        text = cfg.read_text()
        for key, tag in CLUSTER_IMAGES.items():
            if tag in digests:
                text = re.sub(rf"^(\s+{key}:)\s*\S+\s*$", rf"\g<1> {tag}@{digests[tag]}", text, flags=re.M)
        cfg.write_text(text)
    for name in [*DOCKERFILES, COMPOSE]:
        p = root / name
        text = p.read_text()
        for tag, d in digests.items():
            # `${REPO:-tag}@${DIGEST:-sha256:…}` (compose, an override must name a digest): move the digest default
            text = re.sub(
                rf"(\$\{{[A-Z0-9_]+:-){re.escape(tag)}(\}}@\$\{{[A-Z0-9_]+:-)sha256:[0-9a-f]{{64}}(\}})",
                lambda m, tag=tag, d=d: f"{m.group(1)}{tag}{m.group(2)}{d}{m.group(3)}",
                text,
            )
            text = re.sub(
                rf"(?<![\w./@]){re.escape(tag)}(?:@sha256:[0-9a-f]{{64}})?(?![\w.:/@}}-])", f"{tag}@{d}", text
            )
        if name == TOOL_FILE:
            for arg, s in sums.items():
                line = f"ARG {arg}={s}"
                if re.search(rf"^ARG {arg}=", text, re.M):
                    text = re.sub(rf"^ARG {arg}=\S*$", line, text, flags=re.M)
                else:  # after the tool's last ARG (its version, or a sum already written)
                    tool = arg.split("_SHA256_")[0]
                    last = list(re.finditer(rf"^ARG {tool}_(?:VERSION|SHA256_[A-Z0-9]+)=\S*$", text, re.M))[-1]
                    text = text[: last.end()] + "\n" + line + text[last.end() :]
        p.write_text(text)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--resolve", action="store_true")
    mode.add_argument(
        "--check-compose",
        action="store_true",
        help="before pulling: what compose will really use (.env applied) is pinned by digest",
    )
    ap.add_argument("--write", action="store_true", help="with --resolve: pin what was found")
    a = ap.parse_args(argv)
    if a.check:
        problems = check()
        for p in problems:
            print(f"FAIL  {p}")
        print("every image pinned by digest, every download by checksum" if not problems else "NOT PINNED")
        return 1 if problems else 0
    if a.check_compose:
        try:
            problems = check_compose(compose_config(), {**_dotenv(ROOT / ".env"), **os.environ})
        except (RuntimeError, OSError, ValueError) as exc:
            print(f"FAIL  can't read the compose config: {exc}")
            return 1
        for p in problems:
            print(f"FAIL  {p}")
        print("every image compose pulls is pinned by digest" if not problems else "REFUSED: not starting")
        return 1 if problems else 0
    return resolve(a.write)


if __name__ == "__main__":
    sys.exit(main())
