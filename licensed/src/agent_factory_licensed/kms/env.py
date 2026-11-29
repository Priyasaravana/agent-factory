# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Settings and secrets for the KMS signer, the factory's way (S-06): a secret is read from the file `NAME_FILE`
names (`.secrets/`, mounted read-only), or from `NAME` itself; never from a command line, never logged."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


def value(name: str, env: Mapping[str, str] | None = None) -> str | None:
    e = os.environ if env is None else env
    v = (e.get(name) or "").strip()
    return v or None


def secret(name: str, env: Mapping[str, str] | None = None) -> str | None:
    """`NAME`, else the content of the file `NAME_FILE` names (stripped); None when neither is set."""
    e = os.environ if env is None else env
    path = (e.get(f"{name}_FILE") or "").strip()
    if path:
        try:
            return Path(path).read_text().strip() or None
        except OSError as exc:
            from agent_factory_licensed.kms.http import KmsError

            raise KmsError(f"{name}_FILE names a file that can't be read ({type(exc).__name__})") from exc
    return value(name, e)
