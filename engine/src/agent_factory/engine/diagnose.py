"""Incident diagnosis (stations-and-teams plan, slice 0): one capped, read-only agent call on the snapshot.

It runs **beside** the restore, never on its path: the ladder doesn't wait for it, and a model that is unavailable
changes nothing about restoring service. The agent sees only a copy of the engine's redacted snapshot file, in a
folder of its own: no kubeconfig, no route to the cluster, no repository. What it says is a **suggestion**: the
engine confirms a release regression (`respond.release_regression`); the agent can suggest a cause. A suspicion becomes
a bug suggestion on the product's Next iteration card (a `defect` work item marked suspected), never a change.

The answer is kept beside the snapshot (`incidents/<product>/<incident>-diagnosis.json`) and recorded as an
operation, `report.incident-diagnosis@1` in shape.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_factory import ledger, untrusted
from agent_factory.agents.runner import AgentRequest
from agent_factory.models import EventKind, Product, WorkItem
from agent_factory.observe import AgentCall

if TYPE_CHECKING:
    from agent_factory.engine.operations import Operations

CAUSES = ("code", "config", "dependency", "capacity", "data", "unknown")
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "maxLength": 600},
        "cause": {"type": "string", "enum": list(CAUSES)},
        "evidence": {"type": "array", "items": {"type": "string", "maxLength": 300}, "maxItems": 8},
        "suspects_code": {"type": "boolean"},
    },
    "required": ["summary", "cause", "evidence", "suspects_code"],
    "additionalProperties": False,
}


def prompt(product: Product, incident: str, snapshot: str) -> str:
    return f"""{untrusted.RULE}

You diagnose production incident {incident}. The factory has already taken a snapshot and is restoring service.
You only explain what the snapshot shows. Product name:
{untrusted.block("product name", product.title)}

Read `snapshot.txt` in your working
folder: it is all you have (pods, events, failing pods' log tails, the release history, the live state against the
recorded release). You can't reach the cluster or the code.

Report:
- `summary`: what failed and the most likely reason, in two or three plain sentences;
- `cause`: one of {", ".join(CAUSES)};
- `evidence`: the lines of the snapshot that show it (short quotes);
- `suspects_code`: true only if the snapshot points at the application's own code (a stack trace in the app, a
  crash on startup after a new release), not at configuration, a dependency or capacity.

The snapshot's first lines, for orientation:
{untrusted.block("incident snapshot", snapshot[:2000])}
"""


def judge(answer: Any) -> dict[str, Any] | None:
    """The agent's answer, kept only in the declared shape (pure); None when it isn't one."""
    if not isinstance(answer, dict):
        return None
    cause = answer.get("cause")
    if cause not in CAUSES or not isinstance(answer.get("summary"), str):
        return None
    evidence = [str(e)[:300] for e in answer.get("evidence") or [] if isinstance(e, str)][:8]
    return {
        "type": "report.incident-diagnosis@1",
        "summary": answer["summary"][:600],
        "cause": cause,
        "evidence": evidence,
        "suspects_code": bool(answer.get("suspects_code")) and cause == "code",
    }


async def run(ops: Operations, product: Product, item: WorkItem, snapshot_file: Path) -> dict[str, Any] | None:
    """One capped call; never raises into the response."""
    m = ops.m
    change = ops._release_change(product)
    folder = snapshot_file.parent / f"{item.id}-diagnosis"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(snapshot_file, folder / "snapshot.txt")
        text = (folder / "snapshot.txt").read_text(errors="replace")
        req = AgentRequest(
            change_id=change.id,
            station="operate",
            role="diagnostician",
            prompt=prompt(product, item.id, text),
            cwd=folder,
            model=m.cfg.models.resolve("judgment"),
            tools=["Read", "Grep"],
            observe_only=True,
            max_turns=4,
            output_schema=SCHEMA,
            spent_usd=change.budget_spend_usd,
        )

        async def quiet(kind: str, data: dict[str, Any]) -> None:
            return None

        async def emit(kind: EventKind, message: str, data: dict[str, Any]) -> None:
            ops._record(
                product, "diagnose", True, message, "factory", {"incident": item.id, "event": kind.value, **data}
            )

        # Incident work happens after the release is sealed. Keep its transcript and accounting with the incident.
        call = AgentCall(snapshot_file.parent, "diagnosis", "diagnostician", req.model, emit)
        res = await m.agents.run(req, call.wrap(quiet))
        await call.finish(res)
    except Exception as exc:  # noqa: BLE001 - a diagnosis that can't run changes nothing about restoring service
        ops._record(product, "diagnose", False, f"diagnosis not available: {type(exc).__name__}", "factory",
                    {"incident": item.id})  # fmt: skip
        return None
    report = judge(res.structured) if res.ok else None
    if report is None:
        ops._record(product, "diagnose", False, "diagnosis not available: the agent gave no usable answer", "factory",
                    {"incident": item.id})  # fmt: skip
        return None
    report["at"] = datetime.now(UTC).isoformat()
    out = snapshot_file.parent / f"{item.id}-diagnosis.json"
    out.write_text(json.dumps(report, indent=2) + "\n")
    out.chmod(0o600)
    ops._record(product, "diagnose", True, f"diagnosis ({report['cause']}): {report['summary'][:200]}", "factory",
                {"incident": item.id, "diagnosis": {k: report[k] for k in ("cause", "suspects_code")}})  # fmt: skip
    if report["suspects_code"]:
        existing = {i.id for i in m.store.list_work_items(product.id)}
        suspect = ledger.defect_item(
            product.id,
            item.id,
            change.iteration,
            datetime.now(UTC),
            f"Suspected, not proven (the diagnosis agent's reading of the snapshot): {report['summary']}",
        )
        if suspect.id not in existing:
            suspect.severity, suspect.title = "medium", f"Suspected code defect behind incident {item.id}"
            m.store.save_work_items([suspect])
    return report
