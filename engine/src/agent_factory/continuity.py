"""Factory continuity (issue #236; ADR-0057): the factory is not a single point of failure for the products it runs.

A standalone install is **one instance**. If its host is lost, changes and incident response stop until it is
restored; products on their own clusters keep running, and their monitoring runs outside the factory. Three things
keep that outage from becoming a loss:

1. **Encrypted backups stored off the host** (`make backup`, S-17) and a **restore drill** on a second machine
   (`scripts/site-loss-drill.sh`), which records the recovery time and the data lost (RTO, RPO).
2. **A read-only Git mirror of the healthy-release record**: after every recorded release and every rollback, the
   factory pushes one signed JSON record per product to a repository the customer controls. Anyone holding that
   repository can roll a product back **without the factory** (`scripts/rollback-from-mirror.py`, standard library
   and `helm` only), and a new factory can be **promoted** from it (`agent-factory mirror promote`).
3. Later (designed, not built): a warm SaaS standby and two-cloud recovery (ADR-0057).

This module is pure: what a record holds, its canonical bytes, and how a promoted record is checked.
"""

from __future__ import annotations

import json
import re
from typing import Any

from agent_factory.models import Product, Release

SCHEMA = "agent-factory/healthy-release/v1"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
WARNING = (
    "This factory runs as a single instance. If this host is lost, changes and incident response stop until it is "
    "restored from a backup; products on their own clusters keep running. Keep encrypted backups off this host "
    "(make backup), set up the release mirror (continuity.mirror in the config) and run the site-loss drill "
    "(docs/recovery.md)."
)


def record(product: Product, factory_id: str, previous: Release | None = None) -> dict[str, Any] | None:
    """The mirror record for a product (pure); None when it has no healthy release. Never a secret: identities,
    image digests and Helm revisions only."""
    rel = product.release
    if rel is None or not _SLUG.fullmatch(product.slug):
        return None

    def release(r: Release) -> dict[str, Any]:
        return {
            "change_id": r.change_id,
            "iteration": r.iteration,
            "image": r.image,
            "digest": r.digest,
            "environment": r.environment,
            "target": r.target,
            "cluster": r.cluster,
            "namespace": r.namespace,
            "helm_release": r.helm_release,
            "revision": r.revision,
            "color": r.color,
            "at": r.at.isoformat(),
            "restored_at": r.restored_at.isoformat() if r.restored_at else None,
        }

    return {
        "schema": SCHEMA,
        "factory_id": factory_id,
        "product": {"id": product.id, "slug": product.slug, "title": product.title},
        "healthy": release(rel),
        "previous": release(previous) if previous is not None else None,
        "retired": product.retirement is not None,
    }


def canonical(doc: dict[str, Any]) -> bytes:
    """The bytes that are signed and committed: sorted keys, two-space indent, one trailing newline."""
    return (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode()


DOMAIN = b"agent-factory/healthy-release/v1\n"  # signed before the record's bytes: a record is never a manifest


def signed_message(body: bytes) -> bytes:
    """What the factory's evidence key signs for a mirror record: a domain prefix, then the record's bytes, so a
    record's signature can never stand for an evidence manifest's (or the other way round)."""
    return DOMAIN + body


def path_of(slug: str) -> str:
    return f"releases/{slug}.json"


def problems(doc: Any, *, factory_id: str | None = None) -> list[str]:
    """What makes a mirror record unusable for a rollback or a promotion (pure); empty when it is usable."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return ["not a healthy-release record"]
    out = []
    if factory_id is not None and doc.get("factory_id") != factory_id:
        out.append(f"recorded by factory {doc.get('factory_id')}, not {factory_id}")
    h = doc.get("healthy")
    if not isinstance(h, dict):
        return [*out, "the healthy release is malformed"]
    for key in ("namespace", "helm_release", "revision", "digest", "image"):
        if not h.get(key):
            out.append(f"the healthy release has no {key}")
    if h.get("digest") and not re.fullmatch(r"sha256:[0-9a-f]{64}", str(h["digest"])):
        out.append("the digest is not sha256")
    if not isinstance(h.get("revision"), int):
        out.append("the revision is not a number")
    product = doc.get("product")
    if not isinstance(product, dict) or not product.get("id") or not _SLUG.fullmatch(str(product.get("slug", ""))):
        out.append("the record has no valid product identity")
    try:
        rel = as_release(doc)
        recorded = rel.restored_at or rel.at
        if rel.at.utcoffset() is None or recorded.utcoffset() is None or recorded < rel.at:
            out.append("the healthy release has invalid timestamps")
    except (KeyError, TypeError, ValueError):
        out.append("the healthy release is malformed")
    return out


def as_release(doc: dict[str, Any], key: str = "healthy") -> Release:
    """A record's release as the engine's model (after `problems` found none)."""
    from datetime import datetime

    h = dict(doc[key])
    h["at"] = datetime.fromisoformat(h["at"])
    return Release.model_validate(h)


def read_mirror(folder: Any, fingerprint: str) -> tuple[list[dict[str, Any]], list[str]]:
    """The records in a mirror checkout that verify against the key with `fingerprint` (given out of band, never
    taken from the mirror alone), and what was refused. Pure but for reading the folder."""
    from pathlib import Path

    from agent_factory import signing

    root = Path(folder)
    refused: list[str] = []
    try:
        meta = json.loads((root / "factory.json").read_text())
        import base64

        blob = base64.b64decode(str(meta["signing_key"]).split()[1], validate=True)
        signing.public_key(blob)  # a key of a supported type, or ValueError
    except (OSError, ValueError, KeyError, IndexError) as exc:
        return [], [f"factory.json can't be read: {type(exc).__name__}"]
    if signing.fingerprint(blob) != fingerprint:
        return [], [f"the mirror's key is {signing.fingerprint(blob)}, not the trusted {fingerprint}"]
    good: list[dict[str, Any]] = []
    for path in sorted((root / "releases").glob("*.json")):
        try:
            body = path.read_bytes()
            sig = Path(str(path) + ".sig")
            signature = sig.read_text() if sig.is_file() else None
            doc = json.loads(body)
        except (OSError, ValueError) as exc:
            refused.append(f"{path.name}: record could not be read ({type(exc).__name__})")
            continue
        c = signing.check(signed_message(body), signature, {blob})
        if not c.ok:
            refused.append(f"{path.name}: {c.reason or 'signature does not verify'}")
            continue
        if bad := problems(doc, factory_id=str(meta.get("factory_id"))):
            refused.append(f"{path.name}: {'; '.join(bad)}")
            continue
        good.append(doc)
    return good, refused
