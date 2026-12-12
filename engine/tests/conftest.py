from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent_factory.agents import FakeAgentRunner
from agent_factory.app_factory import Factory, build_factory
from agent_factory.config import load_config
from agent_factory.executor import FakeExecutor
from agent_factory.models import TERMINAL, ChangeStatus, CreateProductInput
from agent_factory.settings import Settings
from agent_factory.state import SqliteStateStore

REPO = Path(__file__).resolve().parents[2]
WAIT_STATES = TERMINAL | {
    ChangeStatus.held,
    ChangeStatus.needs_input,
    ChangeStatus.paused_limits,
    ChangeStatus.awaiting_approval,
    ChangeStatus.awaiting_risk_approval,
}


@pytest.fixture
def cfg():
    return load_config(REPO / ".agent-factory" / "config.yaml")


def default_skill_names() -> set[str]:
    cfg = load_config(REPO / ".agent-factory" / "config.yaml")
    return {Path(p).name for src in cfg.default_skills for p in src.paths}


def make_seeds(root: Path) -> Path:
    """Stand-ins for the default skills the image caches at build time (no network in tests)."""
    from agent_factory.skills import seed_dir

    for src in load_config(REPO / ".agent-factory" / "config.yaml").default_skills:
        for p in src.paths:
            d = seed_dir(root, src.repo, src.sha, p)
            d.mkdir(parents=True, exist_ok=True)
            name = Path(p).name
            (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test stand-in for {name}\n---\n# {name}\n")
    return root


_CREATED: list[Factory] = []
GATEWAY_PROOF = "t" * 64  # what the gateway adds to every request (identity.read_proof); not a real secret


@pytest.fixture(autouse=True)
async def _stop_runs_after_test():
    """Cancel runs a test left in flight, so the event loop can close cleanly."""
    yield
    while _CREATED:
        await _CREATED.pop().manager.shutdown()


@pytest.fixture
def make_factory(tmp_path, cfg):
    def make(executor: FakeExecutor | None = None, agents: FakeAgentRunner | None = None) -> Factory:
        proof = tmp_path / "gateway-proof"
        proof.write_text(GATEWAY_PROOF + "\n")
        settings = Settings(
            gateway_proof_file=str(proof),  # used only by tests that switch to AUTH_MODE=gateway
            factory_mode="dry-run",
            factory_config=str(REPO / ".agent-factory" / "config.yaml"),
            factory_home=str(REPO),
            data_dir=str(tmp_path / "data"),
            skill_seeds_dir=str(make_seeds(tmp_path / "seeds")),
            _env_file=None,
        )
        f = build_factory(
            settings,
            cfg,
            SqliteStateStore(":memory:"),
            executor or FakeExecutor(),
            agents or FakeAgentRunner(),
        )
        f.manager.env_check = _environment_up(f)  # type: ignore[method-assign]
        _CREATED.append(f)
        return f

    return make


def _environment_up(f: Factory):
    """Hermetic tests: after a failed command the engine checks the product's environment again (live mode only),
    which in a real install runs preflight against Docker, the registry and the cluster. Here that would depend on
    the machine running the tests (no Docker made scan failures read as infra and wait out real backoff), so every
    factory reports its environment up. A test about an environment being down sets its own `env_check`
    (tests/test_failure_routes.py)."""

    def env_check(blueprint, grant):  # type: ignore[no-untyped-def]
        if f.settings.factory_mode != "live":
            return None

        async def check(untrusted: bool) -> tuple[list[str], list[str]]:
            return [], ["environment (hermetic test: reported up)"]

        return check

    return env_check


async def wait_run(f: Factory, change_id: str, timeout: float = 30) -> ChangeStatus:
    async def poll() -> ChangeStatus:
        while True:
            change = f.store.get_change(change_id)
            if change and change.status in WAIT_STATES and not f.manager.is_active(change_id):
                return change.status
            await asyncio.sleep(0.05)

    return await asyncio.wait_for(poll(), timeout)


PRODUCT = CreateProductInput(
    title="Bookmarks service",
    requirements="Save bookmarks with url, title, notes and tags; list and filter by tag.",
)
