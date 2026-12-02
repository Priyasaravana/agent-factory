"""AgentRunner seam + the Claude Agent SDK implementation.

Each station agent is a fresh, narrowly-scoped Claude session built from its
AgentSpec (see workflow.py):
  * the spec's prompt + the shared station contract (+ skill_prompts overlay)
  * the tools of the spec's preset only; PreToolUse hooks enforce guardrails
  * skills loaded from the factory plugin (plugin/), filtered per spec
  * factory actions exposed as in-process MCP tools (shared actions pattern)
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from agent_factory.agents.hooks import build_hooks
from agent_factory.gateway import CallScope, DirectGateway, GatewayRefused, GatewaySession, ModelGateway
from agent_factory.waiting import usage_summary

if TYPE_CHECKING:
    from agent_factory.sandbox import SandboxManager

SANDBOX_CLI = "agent-factory-sandbox-claude"
SANDBOX_HOME_DIR = Path("/opt/factory")  # where images/sandbox/Dockerfile puts plugin/

EventSink = Callable[[str, dict[str, Any]], Awaitable[None]]

PLUGIN_NAME = "agent-factory"
IMPORTED_PLUGIN = "imported-skills"  # see agent_factory.skills


@dataclass
class AgentRequest:
    change_id: str
    station: str
    role: str  # agent spec id
    prompt: str
    cwd: Path
    model: str
    system_prompt: str = ""  # the spec's prompt body
    tools: list[str] = field(default_factory=lambda: ["Read", "Glob", "Grep"])
    observe_only: bool = False
    produces: list[str] = field(default_factory=list)  # files the spec promises (checked by the engine)
    max_turns: int = 50
    skills: list[str] = field(default_factory=list)  # built-in skills (factory plugin)
    imported_skills: list[str] = field(default_factory=list)  # pinned imports, loaded from imported_plugin
    imported_plugin: Path | None = None
    skill_overlay: str = ""
    output_schema: dict[str, Any] | None = None
    protected_paths: list[str] = field(default_factory=list)  # e.g. holdout dir
    readable_extra_dirs: list[Path] = field(default_factory=list)
    subagent_model: str = "haiku"  # efficient-frontier: cheap model for mechanical work
    egress: list[str] = field(default_factory=list)  # the product's stack pack's extra egress (ADR-0041 §7)
    # credentials this session needs on purpose, passed through the environment by name (ADR-0044 §3:
    # the deployed app's admin, for the verifier). Values are redacted; never put them in the prompt.
    secret_env: dict[str, str] = field(default_factory=dict)
    # the change's model spend so far, the higher of its two meters (L-5): the change budget counts
    # from it, so a restart of the engine doesn't start the budget again from nothing
    spent_usd: float = 0.0


@dataclass
class AgentResult:
    ok: bool
    text: str = ""
    structured: Any = None
    cost_usd: float = 0.0
    turns: int = 0
    error: str | None = None
    rate_limited: bool = False
    limit_utilization: float | None = None
    limit_resets_at: int | None = None
    limit_type: str | None = None  # the window a refusal applies to (`five_hour`, ...); None = not stated
    usage: dict[str, dict[str, float]] = field(default_factory=dict)  # per model: tokens and the CLI's price
    gateway: dict[str, Any] | None = None  # model gateway info for this call (ADR-0036); None = direct
    # the factory's own price of the call (ADR-0056: `pricing.price_call`): usd, the CLI's figure,
    # per model, unpriced models. Set by the station before the call is recorded; None = not priced
    pricing: dict[str, Any] | None = None


def plugins_for(factory_home: Path, req: AgentRequest) -> list[dict[str, str]]:
    plugins = [{"type": "local", "path": str(factory_home / "plugin")}]
    if req.imported_skills and req.imported_plugin:
        plugins.append({"type": "local", "path": str(req.imported_plugin)})
    return plugins


def init_summary(data: dict[str, Any], req: AgentRequest) -> dict[str, Any]:
    """What the CLI actually loaded, from its init message: makes a missing
    plugin or skill visible in the change log instead of silently absent."""
    plugins = [p.get("name", "?") if isinstance(p, dict) else str(p) for p in data.get("plugins") or []]
    # newer CLIs report "skills"; older ones only list them among slash commands
    loaded = [str(s) for s in data.get("skills") or data.get("slash_commands") or []]
    wanted = skill_refs(req)
    missing = [w for w in wanted if loaded and w not in loaded and w.split(":", 1)[-1] not in loaded]
    seen = f"available {loaded}" if loaded else "not reported by the CLI"
    text = f"agent loaded plugins {plugins or '[]'}; requested skills {wanted}; {seen}"
    if missing:
        text += f"; MISSING {missing}"
    if "Skill" not in (data.get("tools") or []) and wanted:
        text += "; Skill tool NOT available"
    return {"text": text, "plugins": plugins, "skills": loaded, "wanted": wanted, "missing": missing}


def sdk_tools(req: AgentRequest) -> list[str]:
    """Built-in tools available to the agent. `tools` is the SDK's *base set*:
    without the Skill tool in it, no skill can ever be loaded, however it is
    listed in `skills`."""
    tools = list(req.tools)
    if skill_refs(req) and "Skill" not in tools:
        tools.append("Skill")
    return tools


def skill_refs(req: AgentRequest) -> list[str]:
    refs = [f"{PLUGIN_NAME}:{s}" for s in req.skills]
    if req.imported_plugin:
        refs += [f"{IMPORTED_PLUGIN}:{s}" for s in req.imported_skills]
    return refs


class AgentRunner(Protocol):
    async def run(self, req: AgentRequest, sink: EventSink) -> AgentResult: ...


class ClaudeAgentRunner:
    def __init__(
        self,
        factory_home: Path,
        tools_server: Any | None = None,
        sandbox: SandboxManager | None = None,
        gateway: ModelGateway | None = None,
    ) -> None:
        self.factory_home = factory_home
        self.tools_server = tools_server  # in-process MCP server with factory actions
        self.sandbox = sandbox  # None = the CLI runs in the factory container (development only)
        self.gateway: ModelGateway = gateway or DirectGateway()  # where the model is reached (ADR-0036)

    def _system_prompt(self, req: AgentRequest) -> str:
        contract = (self.factory_home / "prompts" / "_contract.md").read_text()
        parts = [req.system_prompt, contract]
        if req.skill_overlay:
            parts.append(req.skill_overlay)
        parts.append(f"Change id: {req.change_id}. Station: {req.station}. Working dir: {req.cwd}.")
        return "\n\n".join(parts)

    async def run(self, req: AgentRequest, sink: EventSink) -> AgentResult:
        """One agent call: a gateway session (virtual key) around one sandboxed CLI session."""
        try:
            session = await self.gateway.open(CallScope(req.change_id, req.station, req.role, req.model, req.spent_usd))
        except GatewayRefused as exc:
            return AgentResult(ok=False, error=f"model gateway: {exc}")
        if session.provider != "direct":
            await sink(
                "gateway",
                {"text": f"model via {session.provider} gateway, virtual key {session.key_alias}", **session.info()},
            )
        result = AgentResult(ok=False, error="agent call did not finish")
        try:
            result = await self._sandboxed(req, sink, session)
        finally:
            info = await self.gateway.close(session, result.cost_usd)  # revoke the key, even when cancelled
        if session.provider != "direct":
            result.gateway = info
        return result

    async def _sandboxed(self, req: AgentRequest, sink: EventSink, session: GatewaySession) -> AgentResult:
        if self.sandbox is None:
            # development only: the CLI inherits the engine's environment, so blank the withheld credentials
            env = {**session.env, **dict.fromkeys(session.withhold, ""), **req.secret_env}
            return await self._run(req, sink, {"env": env} if env else {})
        ready = await self.sandbox.ready()
        if ready.state != "ready":
            return AgentResult(ok=False, error="agent sandbox not ready: " + "; ".join(ready.reasons))
        cli = shutil.which(SANDBOX_CLI)
        if cli is None:
            return AgentResult(ok=False, error=f"{SANDBOX_CLI} not installed; refusing to run unsandboxed")
        if problem := await self.sandbox.ensure_proxy(req.egress):
            return AgentResult(ok=False, error=f"agent sandbox egress for this stack not ready: {problem}")
        spec = self.sandbox.agent_spec(req)
        spec.withhold_env = list(session.withhold)  # e.g. the engine's model credential behind a gateway
        spec.allow_env = sorted(req.secret_env)
        path = self.sandbox.write_spec(spec)
        await sink(
            "sandbox",
            {
                "text": f"agent sandbox {spec.name}: image {spec.image}, network {spec.network} "
                f"(egress allowlist only), writable: {req.cwd}",
                "container": spec.name,
                "mounts": [m.arg() for m in spec.mounts],
            },
        )
        try:
            # the factory plugin is baked into the sandbox image at the same path as in the factory image
            return await self._run(
                req,
                sink,
                {"cli_path": cli, "env": {"AF_SANDBOX_SPEC": str(path), **session.env, **req.secret_env}},
                plugin_home=SANDBOX_HOME_DIR,
            )
        finally:
            await self.sandbox.remove(spec.name)  # also stops it if the SDK was cancelled mid-session

    async def _run(
        self, req: AgentRequest, sink: EventSink, transport: dict[str, Any], plugin_home: Path | None = None
    ) -> AgentResult:
        from claude_agent_sdk import (
            AgentDefinition,
            AssistantMessage,
            ClaudeAgentOptions,
            RateLimitEvent,
            ResultMessage,
            SystemMessage,
            TextBlock,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
            query,
        )

        async def on_deny(tool: str, tool_input: dict[str, Any], reason: str) -> None:
            await sink("denied", {"tool": tool, "input": _brief(tool_input), "reason": reason})
            await sink("transcript", {"type": "denied", "tool": tool, "input": _full(tool_input), "reason": reason})

        tools = sdk_tools(req)
        allowed = list(req.tools)  # the SDK adds Skill(<name>) for each listed skill
        mcp_servers: dict[str, Any] = {}
        if self.tools_server is not None:
            mcp_servers["factory"] = self.tools_server
            allowed.append("mcp__factory__log_decision")

        subagents = {}
        if "Task" in tools:
            subagents["mechanic"] = AgentDefinition(
                description="Cheap helper for mechanical, well-specified edits: boilerplate tests, "
                "renames, formatting and lint fixes. Give it exact files and the expected result.",
                prompt="Make exactly the requested mechanical change inside the current directory, "
                "run the named check, and report the files changed and the check result.",
                tools=["Read", "Write", "Edit", "Glob", "Grep", "Bash"],
                model=req.subagent_model,
            )

        options = ClaudeAgentOptions(
            system_prompt=self._system_prompt(req),
            model=req.model,
            cwd=str(req.cwd),
            tools=tools,
            allowed_tools=allowed,
            permission_mode="acceptEdits",
            max_turns=req.max_turns,
            agents=subagents or None,
            mcp_servers=mcp_servers,
            hooks=build_hooks(req.role, req.cwd, req.protected_paths, req.observe_only, on_deny),
            plugins=plugins_for(plugin_home or self.factory_home, req),
            skills=skill_refs(req),
            setting_sources=["project"],  # product CLAUDE.md -> AGENTS.md conventions
            add_dirs=[str(d) for d in req.readable_extra_dirs],
            output_format=({"type": "json_schema", "schema": req.output_schema} if req.output_schema else None),
            **transport,
        )

        result = AgentResult(ok=False)
        try:
            async for msg in query(prompt=req.prompt, options=options):
                if isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, TextBlock) and block.text.strip():
                            await sink("agent", {"text": block.text[:2000]})
                            await sink("transcript", {"type": "text", "text": block.text[:TRANSCRIPT_CHARS]})
                        elif isinstance(block, ToolUseBlock):
                            await sink("tool", {"tool": block.name, "input": _brief(block.input)})
                            await sink(
                                "transcript",
                                {"type": "tool_use", "id": block.id, "tool": block.name, "input": _full(block.input)},
                            )
                elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    for block in msg.content:
                        if isinstance(block, ToolResultBlock):
                            await sink(
                                "transcript",
                                {
                                    "type": "tool_result",
                                    "id": block.tool_use_id,
                                    "is_error": bool(block.is_error),
                                    "content": _content(block.content),
                                },
                            )
                elif isinstance(msg, RateLimitEvent):
                    info = msg.rate_limit_info
                    result.limit_utilization = info.utilization
                    result.limit_resets_at = info.resets_at
                    if info.status == "rejected":
                        result.rate_limited = True
                        result.limit_type = info.rate_limit_type
                    await sink(
                        "rate_limit",
                        {
                            "status": info.status,
                            "utilization": info.utilization,
                            "resets_at": info.resets_at,
                            "type": info.rate_limit_type,
                        },
                    )
                elif isinstance(msg, SystemMessage) and msg.subtype == "init":
                    await sink("agent_init", init_summary(msg.data, req))
                elif isinstance(msg, ResultMessage):
                    result.cost_usd = msg.total_cost_usd or 0.0
                    result.usage = usage_summary(cast("dict[str, dict[str, object]] | None", msg.model_usage))
                    result.turns = msg.num_turns
                    await sink(
                        "transcript",
                        {"type": "result", "turns": msg.num_turns, "cost_usd": result.cost_usd, "error": msg.is_error},
                    )
                    result.text = msg.result or ""
                    result.structured = msg.structured_output
                    result.ok = not msg.is_error
                    if msg.is_error:
                        result.error = f"{msg.subtype}: {'; '.join(msg.errors or [])}"
        except Exception as exc:  # noqa: BLE001 - surfaced as a HOLD, never success
            result.ok = False
            result.error = f"{type(exc).__name__}: {exc}"
        if req.output_schema and result.ok and result.structured is None:
            result.structured = _try_json(result.text)
            if result.structured is None:
                result.ok = False
                result.error = "agent returned no structured output (missing evidence)"
        return result


TRANSCRIPT_CHARS = 4000  # per transcript entry; long tool output keeps its head and tail


def _clip(text: str, limit: int = TRANSCRIPT_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n… [{len(text) - limit} characters cut] …\n{text[-half:]}"


def _full(tool_input: dict[str, Any]) -> str:
    return _clip(json.dumps(tool_input, ensure_ascii=False, default=str))


def _content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return _clip(content)
    parts = [c.get("text", "") if isinstance(c, dict) else str(c) for c in content]
    return _clip("\n".join(p for p in parts if p))


def _brief(tool_input: dict[str, Any]) -> str:
    for key in ("command", "file_path", "pattern", "path", "description"):
        if key in tool_input:
            return str(tool_input[key])[:300]
    return json.dumps(tool_input)[:300]


def _try_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").split("\n", 1)[-1]
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None
