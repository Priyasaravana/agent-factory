"""`make doctor`, `make instance` and the guard in `make up`: a new machine learns what it lacks, and a second
factory never takes over the first one's containers, data or ports."""

from __future__ import annotations

import importlib.util
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agent_factory.settings import Settings

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(ROOT / "scripts"))


D = _load("doctor")
I = _load("instance")  # noqa: E741
GIB = 1024**3


# ------------------------------------------------------------ whose factory --
def test_another_folders_factory_is_never_taken_over(tmp_path):
    mine, other = tmp_path / "mine", tmp_path / "other"
    mine.mkdir(), other.mkdir()
    running = D.judge_instance("agent-factory", [str(other), str(other)], True, False, mine)
    assert running.status == D.FAIL and str(other) in running.detail and "make instance" in running.fix
    # stopped with `make down`: no containers left, but its volumes are, and this folder has no data of its own
    stopped = D.judge_instance("agent-factory", [], True, False, mine)
    assert stopped.status == D.FAIL and "make instance" in stopped.fix


def test_a_folders_own_factory_starts_again(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    for folders, volumes, data in (
        ([], False, False),  # the first start
        ([str(tmp_path)], True, True),  # running
        ([str(link)], True, True),  # the same folder by another path
        ([], True, True),  # after `make down`
    ):
        assert D.judge_instance("agent-factory", folders, volumes, data, tmp_path).status == D.OK


def test_make_up_and_start_ask_the_guard_before_compose():
    mk = (ROOT / "Makefile").read_text()
    for target in ("up", "up-live", "start"):
        body = re.search(rf"^{target}:.*?(?=^\S)", mk, re.S | re.M).group(0)
        assert body.index("doctor.py") < body.index("docker compose up"), target


def test_the_guard_refuses_with_a_stub_docker(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/sh\ncase "$1 $2" in\n'
        '"info --format") echo \'{"ServerVersion": "29.0"}\';;\n'
        '"ps -a") echo /somewhere/else;;\n'
        '"volume ls") echo agent-factory_auth-data;;\nesac\n'
    )
    docker.chmod(0o755)
    res = subprocess.run(  # noqa: S603
        [sys.executable, str(ROOT / "scripts" / "doctor.py"), "--guard"],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "COMPOSE_PROJECT_NAME": "agent-factory"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1 and "/somewhere/else" in res.stdout and "make instance" in res.stdout


# ------------------------------------------------------------- the machine --
@pytest.mark.parametrize(
    ("docker", "machine", "status"),
    [
        ("x86_64", "x86_64", "ok"),
        ("aarch64", "arm64", "ok"),
        ("x86_64", "arm64", "warn"),  # emulated on Apple Silicon
        ("riscv64", "riscv64", "missing"),
    ],
)
def test_chip_types(docker, machine, status):
    assert D.judge_arch(docker, machine).status == status


def test_resources_depend_on_the_mode():
    laptop = (4, 8 * GIB)
    assert D.judge_resources(*laptop, live=False).status == D.OK
    assert D.judge_resources(*laptop, live=True).status == D.WARN
    # a VM set to 12 GB reports a little less
    assert D.judge_resources(6, int(11.67 * GIB), live=True).status == D.OK


def test_compose_versions():
    assert D.judge_compose(0, "5.8.1").status == D.OK
    assert D.judge_compose(0, "v2.29.1-desktop.1").status == D.OK
    assert D.judge_compose(0, "2.5.0").status == D.FAIL
    assert D.judge_compose(1, "unknown command: docker compose 5.0").status == D.FAIL


def test_model_access_is_named_but_never_shown():
    secret = "not-a-real-credential"
    set_ = D.judge_model({"FACTORY_MODE": "live", "ANTHROPIC_API_KEY": secret})
    both = D.judge_model({"FACTORY_MODE": "live", "ANTHROPIC_API_KEY": secret, "CLAUDE_CODE_OAUTH_TOKEN": secret})
    assert set_.status == D.OK and both.status == D.WARN
    assert secret not in repr(set_) + repr(both)
    assert D.judge_model({"FACTORY_MODE": "live"}).status == D.FAIL
    assert D.judge_model({}).status == D.OK, "practice mode needs no key"


def test_a_busy_port_is_found_and_this_factorys_own_ports_are_not_a_problem():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = str(s.getsockname()[1])
        cfg = {"FACTORY_UI_PORT": port}
        assert D.check_ports(cfg, running=False)[0].status == D.FAIL
        assert D.check_ports(cfg, running=True)[0].status == D.OK
    short = D.check_ports({"FACTORY_APP_PORTS": "9081-9090"}, running=True)[1]
    assert short.status == D.FAIL and "20" in short.detail


def test_a_secrets_folder_the_factorys_user_cannot_open_is_named(tmp_path, monkeypatch):
    """2026-12-29, CI on ARM: `make up` made .secrets 0700, so on Linux uid 10001 stopped at start."""
    monkeypatch.setattr(D, "FACTORY_UID", os.getuid() + 1)  # CI's images job runs this as the factory's own user
    assert D.judge_secrets(tmp_path / "none", linux=True) is None
    folder = tmp_path / ".secrets"
    folder.mkdir()
    folder.chmod(0o700)
    assert D.judge_secrets(folder, linux=False) is None, "Docker Desktop maps owners"
    closed = D.judge_secrets(folder, linux=True)
    assert closed.status == D.FAIL and closed.fix == "chmod 711 .secrets"
    folder.chmod(0o711)
    assert D.judge_secrets(folder, linux=True).status == D.OK
    token = folder / "github_token"
    token.write_text("not-a-real-credential")
    token.chmod(0o600)
    unreadable = D.judge_secrets(folder, linux=True)
    assert unreadable.status == D.FAIL and "github_token" in unreadable.fix
    assert "not-a-real-credential" not in repr(unreadable)
    mk = (ROOT / "Makefile").read_text()
    assert "mkdir -m 711 -p .secrets &&" in mk and "mkdir -m 700" not in mk


@pytest.mark.parametrize("bad", ["", "x", "0", "70000", "9000-8000", "80;rm"])
def test_bad_ports_are_refused(bad):
    with pytest.raises(ValueError):
        D.parse_ports(bad)


# ------------------------------------------------------------- an instance --
def test_an_instance_writes_its_settings_once_and_keeps_the_rest():
    text = "FACTORY_MODE=live\n# COMPOSE_PROJECT_NAME=agent-factory\nFACTORY_UI_PORT=8080\n# FACTORY_UI_PORT=1\nX=1\n"
    out = I.with_settings(text, {"COMPOSE_PROJECT_NAME": "af-test", "FACTORY_UI_PORT": "9080", "NEW": "a"})
    assert out == "FACTORY_MODE=live\nCOMPOSE_PROJECT_NAME=af-test\nFACTORY_UI_PORT=9080\nX=1\nNEW=a\n"
    assert I.with_settings(out, {"FACTORY_UI_PORT": "9080"}) == out


def test_port_sets_never_overlap_and_start_with_the_defaults():
    sets = I.port_sets()
    assert sets[0] == D.DEFAULT_PORTS and sets[1]["FACTORY_APP_PORTS"] == "9081-9100"
    ports = [p for s in sets for v in s.values() for p in D.parse_ports(v)]
    assert len(ports) == len(set(ports))


@pytest.mark.parametrize("bad", ["", "-x", "AF", "a b", "../x", "a" * 41])
def test_instance_names(bad):
    assert not I.NAME.fullmatch(bad)
    assert I.NAME.fullmatch("af-test")


def test_compose_publishes_only_on_this_machine_at_the_ports_the_doctor_checks():
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    published = [p for s in services.values() for p in s.get("ports", [])]
    assert all(p.startswith("127.0.0.1:${FACTORY_") for p in published), published
    for key, default in D.DEFAULT_PORTS.items():
        assert any(f"${{{key}:-{default}}}" in p for p in published), key


def test_the_shells_mode_reaches_the_factory():
    """`make up-live` sets FACTORY_MODE in the shell; `env_file` alone let .env's dry-run win (2026-12-29)."""
    env = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["factory"]["environment"]
    assert env["FACTORY_MODE"] == "${FACTORY_MODE:-dry-run}"
    assert env["APP_PUBLIC_PORTS"] == "${FACTORY_APP_PORTS:-8081-8100}"


def test_apps_open_on_the_published_port_while_the_cluster_keeps_its_own():
    assert Settings(_env_file=None).public_app_port(8081) == 8081
    second = Settings(_env_file=None, app_public_ports="9081-9100")
    assert (second.public_app_port(8081), second.public_app_port(8100)) == (9081, 9100)
