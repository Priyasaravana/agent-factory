"""The read-only Git mirror of the healthy-release record (issue #236, ADR-0057).

After every recorded release and every rollback, the factory writes one signed record per product
(`continuity.record`) into a repository the customer controls and pushes it: never forced, never deleting history,
the token through the environment only (`workspace.token_env`). The repository is the customer's copy of what is
healthy where, so:

- a person (or the customer's own runner) rolls a product back **without the factory**
  (`scripts/rollback-from-mirror.py`: the standard library, `ssh-keygen` and `helm`);
- a new factory is **promoted** from it after a site loss (`agent-factory mirror promote`), checking every record's
  signature against the old factory's published key before using it.

A failed push is recorded and retried at the next release; it never fails or delays a change.
"""

from __future__ import annotations

import asyncio
import json
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_factory import continuity, signing
from agent_factory.engine.workspace import token_env

if TYPE_CHECKING:
    from agent_factory.engine.pipeline import ChangeManager
    from agent_factory.models import Product

_LOCK = asyncio.Lock()  # one push at a time: records are small, order matters less than never racing a push


def folder(data_dir: Path) -> Path:
    return Path(data_dir) / "mirror" / "repo"


async def push(mgr: ChangeManager, products: list[Product], reason: str) -> tuple[bool, str]:
    """Write and push the records of `products`. Returns (ok, what happened); never raises."""
    cfg = mgr.cfg.continuity.mirror
    if not cfg.repo:
        return True, "no mirror repository configured"
    token = mgr.secrets.resolve_optional(cfg.token_ref) if cfg.token_ref else None
    env = token_env(cfg.repo, token) if token else {}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "agent-factory", "GIT_AUTHOR_EMAIL": "factory@localhost",
                "GIT_COMMITTER_NAME": "agent-factory", "GIT_COMMITTER_EMAIL": "factory@localhost"})  # fmt: skip
    repo = folder(mgr.ws.data_dir)
    from agent_factory.telemetry import factory_id

    fid = factory_id(mgr.store)
    async with _LOCK:
        try:
            signer = signing.signer_for(mgr.ws.data_dir)
            run = mgr.ex.run
            if not (repo / ".git").is_dir():
                repo.parent.mkdir(parents=True, exist_ok=True)
                branch, url, dest = shlex.quote(cfg.branch), shlex.quote(cfg.repo), shlex.quote(str(repo))
                cloned = await run(f"git clone --quiet --branch {branch} {url} {dest}", timeout=120, env=env)
                if not cloned.ok:  # an empty repository has no branch yet: start it
                    repo.mkdir(parents=True, exist_ok=True)
                    init = await run(
                        f"git init --quiet -b {branch} && git remote add origin {url}", cwd=repo, timeout=30, env=env
                    )
                    if not init.ok:
                        return False, "the mirror repository could not be cloned or started"
            else:
                pulled = await run(f"git pull --quiet --ff-only origin {shlex.quote(cfg.branch)}", cwd=repo,
                                   timeout=120, env=env)  # fmt: skip
                if not pulled.ok and "couldn't find remote ref" not in pulled.whole():
                    return False, "the mirror repository could not be brought up to date (fast-forward only)"
            written = []
            for p in products:
                rel = mgr.operations.previous_release(p) if p.release is not None else None
                doc = continuity.record(p, fid, rel)
                if doc is None:
                    continue
                body = continuity.canonical(doc)
                target = repo / continuity.path_of(p.slug)
                target.parent.mkdir(parents=True, exist_ok=True)
                _write(target, body, signer.sign(continuity.signed_message(body)))
                written.append(p.slug)
            blob = signer.public_blob()
            (repo / "factory.json").write_text(
                json.dumps(
                    {
                        "factory_id": fid,
                        "signing_key": signing.public_line(blob),
                        "fingerprint": signing.fingerprint(blob),
                        "schema": continuity.SCHEMA,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
            (repo / "README.md").write_text(_README)
            if not written:
                return True, "no product has a healthy release to mirror"
            msg = shlex.quote(f"healthy releases: {', '.join(written)} ({reason})")
            step = await run(
                f"git add -A && (git diff --cached --quiet || git commit --quiet -m {msg}) && "
                f"git push --quiet origin HEAD:{shlex.quote(cfg.branch)}",
                cwd=repo, timeout=120, env=env,
            )  # fmt: skip
            if not step.ok:
                return False, "the mirror could not be pushed (never forced: a diverged mirror waits for a person)"
            return True, f"mirrored {', '.join(written)}"
        except Exception as exc:  # noqa: BLE001 - the mirror never fails a change
            return False, f"the mirror failed: {type(exc).__name__}"


_README = """# Healthy-release mirror (Agent Software Factory)

Read-only: written by one factory (`factory.json` names it and its signing key). One record per product under
`releases/<product>.json`, signed in `<product>.json.sig` (OpenSSH SSHSIG, namespace `agent-factory-evidence`, over
the bytes `agent-factory/healthy-release/v1\\n` followed by the record).

- Roll a product back without the factory: `scripts/rollback-from-mirror.py releases/<product>.json --fingerprint
  <the fingerprint you trust>` from the factory's repository (it checks the signature, then `helm history`, then
  asks before `helm rollback`).
- Promote a new factory after a site loss: `agent-factory mirror promote <this folder> --fingerprint <...>`.

Never edit these files by hand: a record that doesn't verify is refused.
"""


def _write(target: Path, body: bytes, signature: str) -> None:
    target.write_bytes(body)
    Path(str(target) + ".sig").write_text(signature)


def summary(ok: bool, text: str) -> dict[str, Any]:
    return {"ok": ok, "detail": text}
