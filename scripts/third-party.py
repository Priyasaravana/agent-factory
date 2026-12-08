#!/usr/bin/env python3
"""THIRD_PARTY.md: what the factory ships or pulls that others wrote, with each licence (phase E licence audit).

Reads the lockfiles' packages as installed (the engine's and auth's environments, the UI's node_modules), the images
pinned in the Dockerfiles and compose, and the skills the config imports. Licences come from each package's own
metadata; one it doesn't state is listed as "not stated", never guessed, and the audit flags it.

    scripts/third-party.py > THIRD_PARTY.md        # needs `uv sync` in engine/ and auth/, `npm ci` in web/
    scripts/third-party.py --check                 # exit 1 if a dependency's licence is not stated or not allowed
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# licences compatible with shipping the core under Apache-2.0 (SPDX ids, and the free-text forms packages use)
ALLOWED = re.compile(
    r"^(Apache[- ]2\.0|Apache Software License|Apache License 2\.0|Apache-2\.0 WITH LLVM-exception|MIT|MIT License|"
    r"MIT-0|BSD|BSD[- ]2[- ]Clause|BSD[- ]3[- ]Clause|BSD License|0BSD|ISC|ISC License \(ISCL\)|PSF-2\.0|"
    r"Python Software Foundation License|MPL[- ]2\.0|Mozilla Public License 2\.0 \(MPL 2\.0\)|Unlicense|CC0-1\.0|"
    r"BlueOak-1\.0\.0|Zlib|Python-2\.0|CC-BY-4\.0|LGPL-3\.0-or-later|HPND|3-Clause BSD License|"
    r"Mozilla Public License 2\.0)$",
    re.I,
)
# reviewed by hand: allowed for these packages only, with the reason in the report
REVIEWED = {
    "claude-agent-sdk": "Anthropic's commercial terms (docs.anthropic.com/legal); the SDK is a dependency, not bundled code",
    "@anthropic-ai/claude-code": "Anthropic's commercial terms; installed in the sandbox image, used under the user's account",
}


def _py(project: str) -> list[tuple[str, str, str]]:
    code = (
        "import json, importlib.metadata as m\n"
        "out = []\n"
        "for d in m.distributions():\n"
        "    md = d.metadata\n"
        "    lic = md.get('License-Expression') or ''\n"
        "    if not lic:\n"
        "        cls = [c.split(' :: ')[-1] for c in (md.get_all('Classifier') or []) if c.startswith('License ::')]\n"
        "        lic = ' OR '.join(c for c in cls if c not in ('OSI Approved',)) or (md.get('License') or '')\n"
        "    out.append((md['Name'], d.version, lic.strip().splitlines()[0] if lic.strip() else ''))\n"
        "print(json.dumps(out))\n"
    )
    res = subprocess.run(  # noqa: S603
        ["uv", "run", "-q", "--frozen", "python", "-c", code],  # noqa: S607
        cwd=ROOT / project, capture_output=True, text=True, check=True,
    )  # fmt: skip
    own = {"agent-factory", "factory-auth", "agent-factory-licensed"}
    return sorted((n, v, lic) for n, v, lic in json.loads(res.stdout) if n.lower() not in own)


def _npm(folder: str) -> list[tuple[str, str, str]]:
    out = []
    for pj in (ROOT / folder / "node_modules").rglob("package.json"):
        rel = pj.relative_to(ROOT / folder / "node_modules").parts
        if "node_modules" in rel[:-1] or (len(rel) not in (2, 3)) or (len(rel) == 3 and not rel[0].startswith("@")):
            continue
        try:
            doc = json.loads(pj.read_text())
        except (OSError, ValueError):
            continue
        name, ver = doc.get("name"), doc.get("version")
        if not name or not ver:
            continue
        lic = doc.get("license")
        if isinstance(lic, dict):
            lic = lic.get("type")
        out.append((name, ver, str(lic or "")))
    return sorted(set(out))


def _images() -> list[str]:
    text = "\n".join(
        (ROOT / f).read_text()
        for f in ("images/factory/Dockerfile", "images/auth/Dockerfile", "images/sandbox/Dockerfile", "web/Dockerfile",
                  "docker-compose.yml")
    )  # fmt: skip
    return sorted(set(re.findall(r"([a-z0-9./_-]+:[A-Za-z0-9._-]+)@sha256:[a-f0-9]{64}", text)))


def _ok(name: str, lic: str) -> bool:
    if name in REVIEWED:
        return True
    whole = lic.strip()
    whole = whole[1:-1] if whole.startswith("(") and whole.endswith(")") else whole  # an SPDX expression
    plain = re.sub(r"\s*\([^)]*\)", "", whole)  # "Mozilla Public License 2.0 (MPL 2.0)" -> the name alone
    parts = [p.strip(" ()") for p in re.split(r"\s+(?:OR|AND)\s+|;|/", plain) if p.strip()]
    return bool(parts) and all(ALLOWED.match(p) for p in parts)


def main(argv: list[str]) -> int:
    check = "--check" in argv
    sections = [
        ("Engine (Python)", _py("engine")),
        ("Auth service (Python)", _py("auth")),
        ("Factory UI (npm, runtime and build)", _npm("web")),
    ]
    bad = [(s, n, v, lic) for s, rows in sections for n, v, lic in rows if not _ok(n, lic)]
    if check:
        for s, n, v, lic in bad:
            print(f"{s}: {n} {v}: licence {lic or 'not stated'} needs a review")
        return 1 if bad else 0
    out = [
        "# Third-party software",
        "",
        "What the Agent Software Factory ships or pulls that others wrote, with each licence as the package states",
        "it. Generated by `scripts/third-party.py`; CI runs `--check`. The core is Apache-2.0 (LICENSE); `licensed/` is",
        "under its own licence. Generated apps' own dependencies are listed in each app's lockfile, not here.",
        "",
        "## Reviewed by hand",
        "",
        *[f"- **{n}**: {why}" for n, why in REVIEWED.items()],
        "- **BuilderIO skills** (imported at a pinned commit by `default_skills`, never copied into this repository):"
        " MIT, per the upstream repository.",
        "- **cross-spawn 7.1.0** (sandbox npm security patch): MIT, per the published npm package metadata.",
        "",
    ]
    if bad:
        out += ["## Needs a review", "", *[f"- {s}: `{n}` {v}: {lic or 'not stated'}" for s, n, v, lic in bad], ""]
    out += ["## Container images (pinned by digest)", "", *[f"- `{i}`" for i in _images()], ""]
    for title, rows in sections:
        out += [f"## {title}", "", "| Package | Version | Licence |", "|---|---|---|"]
        out += [f"| {n} | {v} | {lic or 'not stated'} |" for n, v, lic in rows]
        out.append("")
    sys.stdout.write("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
