#!/usr/bin/env python3
"""Give this folder its own factory: a compose project name and ports no other factory here uses, written to .env.
One factory is one folder: its data is in .factory-data/ and its containers, volumes and cluster carry its name.

    make instance NAME=af-test        then: make start

Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import doctor  # noqa: E402

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")


def port_sets() -> list[dict[str, str]]:
    """The default ports, then the same ones 1000, 2000 … higher. Pure."""
    out = []
    for offset in range(0, 40000, 1000):
        ports = {}
        for key, default in doctor.DEFAULT_PORTS.items():
            span = doctor.parse_ports(default)
            ports[key] = str(span[0] + offset) + (f"-{span[-1] + offset}" if len(span) > 1 else "")
        out.append(ports)
    return out


def with_settings(text: str, values: dict[str, str]) -> str:
    """`.env` with these keys set once: an existing line (commented out or not) is replaced in place. Pure."""
    lines, left = [], dict(values)
    for line in text.splitlines():
        m = re.match(r"\s*#?\s*([A-Z_]+)=", line)
        key = m.group(1) if m else None
        if key in values:
            if key in left:
                lines.append(f"{key}={left.pop(key)}")
            continue
        lines.append(line)
    return "\n".join([*lines, *(f"{k}={v}" for k, v in left.items())]) + "\n"


def other_factories(name: str) -> bool:
    """Any other factory on this machine, running or stopped: it may want the default ports back."""
    code, out = doctor.run("docker", "volume", "ls", "--format", "{{.Name}}")
    return code == 0 and any(
        v.endswith("_gateway-proof-engine") and v != f"{name}_gateway-proof-engine" for v in out.split()
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("name", help="lower-case letters, digits, - and _; for example af-test")
    name = p.parse_args(argv).name
    if not NAME.fullmatch(name):
        print(f"refused: {name!r}: use lower-case letters, digits, - and _ (at most 40)", file=sys.stderr)
        return 2
    docker, info = doctor.check_docker()
    if info is None:
        print("refused:", file=sys.stderr)
        return doctor.show([docker])
    env = doctor.ROOT / ".env"
    current = doctor.dotenv(env).get("COMPOSE_PROJECT_NAME") or doctor.DEFAULT_PROJECT
    if (doctor.ROOT / ".factory-data").is_dir() and current != name:
        print(
            f"refused: this folder already holds the factory '{current}'. Use a new clone for another one.",
            file=sys.stderr,
        )
        return 2
    taken = doctor.check_instance({"COMPOSE_PROJECT_NAME": name})
    if taken.status != doctor.OK:
        print("refused: choose another name", file=sys.stderr)
        return doctor.show([taken])
    choices = port_sets()[1:] if other_factories(name) else port_sets()
    ports = next(
        (c for c in choices if all(doctor.port_free(p) for v in c.values() for p in doctor.parse_ports(v))), None
    )
    if ports is None:
        print("refused: no free set of ports found", file=sys.stderr)
        return 1
    source = env if env.is_file() else doctor.ROOT / ".env.example"
    env.write_text(with_settings(source.read_text(), {"COMPOSE_PROJECT_NAME": name, **ports}))
    env.chmod(0o600)
    print(f"this folder is now the factory '{name}': UI http://localhost:{ports['FACTORY_UI_PORT']}, "
          f"apps on {ports['FACTORY_APP_PORTS']}.\nnext: make start")  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
