"""The release: every image for Intel/AMD and ARM, checked on real machines of each, joined and signed by digest."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
JOBS = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]


def _runs(job: str) -> str:
    return "\n".join(s.get("run", "") for s in JOBS[job]["steps"])


def _names(suffix: str, **env: str) -> dict[str, str]:
    out = subprocess.run(  # noqa: S603
        [str(ROOT / "scripts/release-names.sh"), suffix],
        env={"PATH": os.environ["PATH"], "GITHUB_REPOSITORY_OWNER": "Some-Owner", "GITHUB_SHA": "a" * 40, **env},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines())


def test_both_chip_types_are_built_and_checked_on_their_own_machines():
    machines = {m["arch"]: m["runner"] for m in JOBS["build"]["strategy"]["matrix"]["include"]}
    assert machines == {"amd64": "ubuntu-latest", "arm64": "ubuntu-24.04-arm"}
    runs = _runs("build")
    assert "edition --require core" in runs and "edition --require enterprise" in runs
    assert "qemu" not in (ROOT / ".github/workflows/release.yml").read_text().lower()


def test_nothing_is_pushed_or_signed_in_a_build_only_run():
    pushing = [s for s in JOBS["build"]["steps"] if "docker push" in s.get("run", "")]
    assert len(pushing) == 1 and pushing[0]["if"] == "env.PUSH == 'true'"
    assert JOBS["publish"]["if"] == "github.event_name == 'push' || inputs.push"
    assert "cosign" not in _runs("build") and "id-token" not in JOBS["build"]["permissions"], "only publish signs"


def test_the_joined_image_and_each_machines_are_signed_by_digest():
    runs = _runs("publish")
    assert JOBS["publish"]["needs"] == "build"
    assert 'for ref in "$joined" "$amd" "$arm"; do cosign sign --yes "$ref"' in runs
    assert "linux/amd64 linux/arm64" in runs, "a missing chip type fails the release"


def test_the_names_agree_between_the_jobs():
    tag = {"GITHUB_REF": "refs/tags/v0.1.0-rc1", "GITHUB_REF_NAME": "v0.1.0-rc1"}
    joined, arm = _names("", **tag), _names("-arm64", **tag)
    assert joined["CORE"] == "ghcr.io/some-owner/agent-factory:v0.1.0-rc1"
    assert arm == {k: f"{v}-arm64" for k, v in joined.items()} and len(joined) == 5
    by_hand = _names("", GITHUB_REF="refs/heads/v-branch", GITHUB_REF_NAME="v-branch")
    assert by_hand["WEB"].endswith(":dev-aaaaaaaaaaaa"), "only a v* tag names a release"


def test_the_rehearsal_is_its_own_factory():
    script = (ROOT / "scripts/release-rehearsal.sh").read_text()
    assert script.index("instance.py af-rehearsal") < script.index("docker compose up")
