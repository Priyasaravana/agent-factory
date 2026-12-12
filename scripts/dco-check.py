#!/usr/bin/env python3
"""Every commit in a pull request is signed off under the Developer Certificate of Origin (CONTRIBUTING.md).

    scripts/dco-check.py <base sha> <head sha>

A commit passes with a `Signed-off-by: Name <email>` trailer naming its author's email. Merge commits are skipped,
and so are Dependabot's (its GitHub App noreply address): a bot cannot
certify the DCO, and its changes are reviewed by the person who merges them.
Python's standard library and git only.
"""

from __future__ import annotations

import re
import subprocess
import sys

TRAILER = re.compile(r"^Signed-off-by: .+ <([^>]+)>$", re.M)
BOT = re.compile(r"^49699333\+dependabot\[bot\]@users\.noreply\.github\.com$", re.I)  # Dependabot's GitHub App id


def problems(base: str, head: str) -> list[str]:
    log = subprocess.run(  # noqa: S603
        ["git", "log", "--no-merges", "--format=%H%x00%ae%x00%B%x01", f"{base}..{head}"],  # noqa: S607
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    out = []
    for entry in filter(None, (e.strip() for e in log.split("\x01"))):
        sha, email, body = entry.split("\x00", 2)
        if BOT.match(email):
            continue
        signed = {m.lower() for m in TRAILER.findall(body)}
        if email.lower() not in signed:
            out.append(f"{sha[:12]} ({email}) has no Signed-off-by with its author's email: git commit -s")
    return out


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    found = problems(sys.argv[1], sys.argv[2])
    print("\n".join(found) or "every commit is signed off")
    sys.exit(1 if found else 0)
