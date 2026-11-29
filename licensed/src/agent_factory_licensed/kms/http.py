# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""The one way the KMS signer reaches the network (ADR-0054): https only, certificates checked, no redirects,
bounded time and size, and a bounded retry for what is worth retrying (a timeout, a refused connection, 429, 5xx).

Plain http is allowed for two kinds of address only: the cloud's own metadata service (the workload's identity:
a fixed link-local host, never one from configuration) and loopback, for a local KMS emulator in a test.
"""

from __future__ import annotations

import ipaddress
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

TIMEOUT = 10.0
MAX_BODY = 1_000_000
ATTEMPTS = 3
BACKOFF = (0.5, 1.5)  # seconds before the second and third attempts
METADATA_HOSTS = frozenset({"169.254.169.254", "metadata.google.internal", "169.254.170.2"})

# method, url, headers, body -> (status, response body). Tests pass a fake one.
Http = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class KmsError(RuntimeError):
    """The KMS (or its identity service) couldn't be used. Signing fails closed on it: nothing is signed."""


class Transient(KmsError):
    """A failure worth one more try: the network, a timeout, 429 or 5xx."""


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    if u.scheme == "https" and host:
        return url
    if u.scheme == "http" and (host in METADATA_HOSTS or _loopback(host)):
        return url
    raise KmsError(f"refusing to call {u.scheme}://{host}: the KMS is reached over https only")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None


def urllib_http(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    req = urllib.request.Request(check_url(url), data=body, headers=headers, method=method)  # noqa: S310 — checked
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            return r.status, r.read(MAX_BODY)
    except urllib.error.HTTPError as e:
        return e.code, e.read(10_000)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Transient(f"can't reach {urllib.parse.urlsplit(url).hostname}: {type(e).__name__}") from e


def call(
    http: Http,
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    *,
    what: str,
    sleep: Callable[[float], None] = time.sleep,
    sign: Callable[[], dict[str, str]] | None = None,
) -> bytes:
    """One request with retries; returns the body of a 2xx, raises KmsError otherwise. `sign` re-makes
    request-specific headers (a SigV4 signature carries the time) before each attempt."""
    check_url(url)
    last: KmsError | None = None
    for attempt in range(ATTEMPTS):
        if attempt:
            sleep(BACKOFF[min(attempt - 1, len(BACKOFF) - 1)])
        try:
            status, out = http(method, url, {**headers, **(sign() if sign else {})}, body)
        except Transient as exc:
            last = exc
            continue
        if 200 <= status < 300:  # noqa: PLR2004
            return out
        problem = _problem(out)
        if status == 429 or status >= 500:  # noqa: PLR2004
            last = Transient(f"{what}: HTTP {status}{problem}")
            continue
        raise KmsError(f"{what}: HTTP {status}{problem}")
    assert last is not None
    raise Transient(f"{last} (after {ATTEMPTS} tries)")  # still unreachable: callers may fall back to a cache


def _problem(body: bytes) -> str:
    """A short, printable reason from an error body (never the request, never a token)."""
    import json

    try:
        data = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    msg = data.get("message") or data.get("Message") or data.get("error_description")
    err = data.get("error")
    if isinstance(err, dict):
        msg = msg or err.get("message")
        err = err.get("code") or err.get("status")
    kind = data.get("__type") or err
    text = ": ".join(str(x) for x in (kind, msg) if x)
    text = "".join(c for c in text if c.isprintable())[:200]
    return f" ({text})" if text else ""
