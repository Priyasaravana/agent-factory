"""Factory settings, read-only, for admins (UI-44, plans/ui-redesign.md "Factory settings: the API contract"; pure).

Never a config dump: only the fields on `APPROVED` are shown, section by section, so a new config field stays hidden
until someone adds it here. Each value says where it came from: `default` (the shipped config.yaml) or `local`
(config.local.yaml, phase B). A field that names a credential shows only whether it is configured, never its value
and never its reference (`CREDENTIALS`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# section -> (dotted path, plain label); order is the page's order
APPROVED: dict[str, list[tuple[str, str]]] = {
    "Factory": [
        ("factory.name", "Name"),
        ("factory.max_concurrent_changes", "Changes running at once"),
        ("factory.shared", "Shared by several people"),
        ("timezone", "Time zone"),
    ],
    "Models": [
        ("models.default", "Default model"),
        ("models.judgment", "Model for judgement calls"),
        ("models.fast", "Fast model"),
    ],
    "Model gateway": [
        ("model_gateway.provider", "Provider"),
        ("model_gateway.credential", "How the factory signs in"),
        ("model_gateway.admin_key_ref", "Gateway admin key"),
        ("model_gateway.call_budget_usd", "Budget per model call (USD)"),
        ("model_gateway.change_budget_usd", "Budget per change (USD)"),
        ("model_gateway.allowed_models", "Models agents may use"),
    ],
    "Budgets": [
        ("budgets.max_attempts_per_station", "Attempts per step"),
        ("budgets.max_loops_per_change", "Fix loops per change"),
        ("budgets.change_wall_clock_minutes", "Time budget per change (minutes)"),
        ("budgets.agent_call_minutes", "Longest agent call (minutes)"),
        ("budgets.agent_stall_minutes", "Agent stall limit (minutes)"),
        ("budgets.infra_retries", "Retries on infrastructure errors"),
    ],
    "Limits": [("limits.pause_at_utilization", "Pause at subscription use")],
    "Policies": [
        ("policies.implement", "Implementing"),
        ("policies.deploy", "Deploying"),
        ("policies.publish", "Publishing"),
        ("policies.merge", "Merging"),
        ("policies.recover", "Recovering production"),
    ],
    "Change risk": [
        ("change_risk.break_glass", "Break-glass approval allowed"),
        ("change_risk.cooling_off_minutes", "Cooling-off before approval (minutes)"),
        ("change_risk.allowed_hosts", "Hosts code may call"),
    ],
    "Sandbox": [
        ("sandbox.mode", "Where agents run"),
        ("sandbox.memory", "Memory per sandbox"),
        ("sandbox.cpus", "CPUs per sandbox"),
        ("sandbox.pids", "Processes per sandbox"),
        ("sandbox.egress", "Hosts agents may reach"),
    ],
    "Preflight": [
        ("preflight.interval_minutes", "Check every (minutes)"),
        ("preflight.docker_disk_warn_percent", "Warn at disk use (%)"),
    ],
    "Checks": [
        ("checks.providers", "Who runs each scan"),
        ("checks.fallback", "When a tool can't run"),
        ("checks.snyk_token_ref", "Snyk token"),
        ("checks.github_token_ref", "GitHub token for scans"),
    ],
    "Run and maintain": [
        ("operate.enabled", "Watching live products"),
        ("operate.probe_seconds", "Health read every (seconds)"),
        ("operate.backup_every_hours", "Backup every (hours)"),
        ("operate.restore_drill_every_days", "Restore drill every (days)"),
        ("operate.upkeep_start", "Starting upkeep"),
        ("operate.respond", "Responding to incidents"),
    ],
    "Retirement": [("retire.keep_export_days", "Keep a retired product's export (days)")],
}
# fields that name a credential: shown as a status only
CREDENTIALS = {
    "model_gateway.admin_key_ref",
    "checks.snyk_token_ref",
    "checks.github_token_ref",
    "skills_github_token_ref",
}


def _get(cfg: Any, path: str) -> tuple[bool, Any]:
    cur: Any = cfg
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return False, None
            cur = cur[part]
        elif hasattr(cur, part):
            cur = getattr(cur, part)
        else:
            return False, None
    return True, cur


def _plain(value: Any) -> Any:
    """JSON-safe, with pydantic models flattened; never a reference (references are credentials, below)."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return value


def view(cfg: Any, local: list[str], resolves: Callable[[str], bool]) -> list[dict[str, Any]]:
    """The sections (pure but for `resolves`, which says whether a reference can be resolved, never its value)."""
    out: list[dict[str, Any]] = []
    for section, fields in APPROVED.items():
        rows: list[dict[str, Any]] = []
        for path, label in fields:
            ok, value = _get(cfg, path)
            if not ok:
                continue
            source = (
                "local"
                if any(path == p or path.startswith(p + ".") or p.startswith(path + ".") for p in local)
                else "default"
            )
            if path in CREDENTIALS:
                status = "not needed" if not value else ("configured" if resolves(str(value)) else "missing")
                rows.append({"path": path, "label": label, "value": None, "credential": status, "source": source})
            else:
                rows.append(
                    {"path": path, "label": label, "value": _plain(value), "credential": None, "source": source}
                )
        if rows:
            out.append({"section": section, "fields": rows})
    return out
