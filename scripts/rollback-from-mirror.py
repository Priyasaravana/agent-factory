#!/usr/bin/env python3
"""Roll a product back to its healthy release without the factory (issue #236, ADR-0057).

Reads one record from the healthy-release mirror, checks its signature against a key you trust (given here, never
taken from the mirror alone), checks Helm's own history, then asks before `helm rollback`. Python's standard library,
`ssh-keygen` and `helm` only: it never imports the factory and runs with the kubeconfig you already have.

    scripts/rollback-from-mirror.py <mirror>/releases/<product>.json --fingerprint SHA256:... [--key-file allowed_signers]
                                     [--previous] [--yes] [--kube-context NAME]

--previous   roll back to the release before the healthy one (the record names both)
--yes        don't ask (for a runbook run by a person who already decided)

Exit status: 0 rolled back (or nothing to do), 1 refused, 2 usage.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DOMAIN = b"agent-factory/healthy-release/v1\n"  # continuity.DOMAIN
NAMESPACE = "agent-factory-evidence"
IDENTITY = "agent-factory-evidence"  # signing.IDENTITY
RESTORABLE = {"deployed", "superseded"}


def fingerprint(line: str) -> str:
    _, encoded = line.split()
    blob = base64.b64decode(encoded, validate=True)
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def verify(record: Path, body: bytes, key_line: str) -> str:
    """'' when the signature holds; else why not."""
    sig = Path(str(record) + ".sig")
    if not sig.is_file():
        return "no signature beside the record"
    if not shutil.which("ssh-keygen"):
        return "ssh-keygen is not installed"
    with tempfile.TemporaryDirectory() as tmp:
        allowed = Path(tmp) / "allowed_signers"
        allowed.write_text(f'{IDENTITY} namespaces="{NAMESPACE}" {key_line}\n')
        res = subprocess.run(  # noqa: S603
            ["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", IDENTITY, "-n", NAMESPACE, "-s", str(sig)],  # noqa: S607
            input=DOMAIN + body,
            capture_output=True,
            check=False,
        )
    return "" if res.returncode == 0 else (res.stderr.decode().strip() or "the signature does not verify")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("record", type=Path)
    ap.add_argument("--fingerprint", required=True, help="the factory key you trust, SHA256:…")
    ap.add_argument("--previous", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--kube-context", default="")
    a = ap.parse_args(argv)
    meta_file = a.record.parent.parent / "factory.json"
    try:
        meta = json.loads(meta_file.read_text())
        key_line = " ".join(str(meta["signing_key"]).split())
        key_fingerprint = fingerprint(key_line)
        body = a.record.read_bytes()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"refused: can't read the mirror ({type(exc).__name__})")
        return 1
    if key_fingerprint != a.fingerprint:
        print(f"refused: the mirror's key is {key_fingerprint}, not the one you trust ({a.fingerprint})")
        return 1
    if why := verify(a.record, body, key_line):
        print(f"refused: {why}")
        return 1
    try:
        doc = json.loads(body)
    except ValueError:
        print("refused: the signed record is not JSON")
        return 1
    if not isinstance(doc, dict) or doc.get("schema") != DOMAIN.rstrip().decode():
        print("refused: the signed record has an unknown schema")
        return 1
    if doc.get("retired"):
        print("refused: the product is retired")
        return 1
    rel = doc.get("previous" if a.previous else "healthy")
    if not rel or not isinstance(rel.get("revision"), int) or not rel.get("helm_release") or not rel.get("namespace"):
        print("refused: the record names no restorable release" + (" before the healthy one" if a.previous else ""))
        return 1
    ctx = ["--kube-context", a.kube_context] if a.kube_context else []
    hist = subprocess.run(  # noqa: S603
        ["helm", "history", rel["helm_release"], "-n", rel["namespace"], "-o", "json", *ctx],  # noqa: S607
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    try:
        rows = {int(r["revision"]): str(r.get("status", "")) for r in json.loads(hist.stdout or "[]")}
    except (ValueError, KeyError, TypeError):
        rows = {}
    if hist.returncode != 0 or not rows:
        print(f"refused: helm history of {rel['helm_release']} can't be read: {hist.stderr.strip()[-300:]}")
        return 1
    rev = rel["revision"]
    if rows.get(rev) not in RESTORABLE:
        print(f"refused: revision {rev} is not restorable in Helm's history ({rows.get(rev) or 'absent'})")
        return 1
    print(
        f"{doc['product']['title']}: roll back {rel['helm_release']} in {rel['namespace']} to revision {rev} "
        f"(iteration {rel['iteration']}, {rel['image']}, {rel['digest']})"
    )
    if not a.yes and input("Roll back now? [y/N] ").strip().lower() != "y":
        print("nothing done")
        return 0
    done = subprocess.run(  # noqa: S603
        ["helm", "rollback", rel["helm_release"], str(rev), "-n", rel["namespace"], "--wait", "--timeout", "5m", *ctx],  # noqa: S607
        check=False,
    )  # fmt: skip
    return 0 if done.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
