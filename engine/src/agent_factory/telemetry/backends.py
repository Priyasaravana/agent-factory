"""Backend query adapters for readback (O6, plans/telemetry-standards.md §3a and §6).

The factory reads a backend back for two things only: did a Test connection record arrive (`find_test`), and
when did real data last arrive (`last_real`, never counting test records). Every query selects by this
factory's id and the product's id (plus the test id for tests), never by `service.name`.

Isolation is the backend's job, never a query filter alone: each adapter **declares** what it relies on,
`tenant-credential` (the read token sees only this factory's tenant) or `dedicated` (a destination used by
this factory alone). An adapter that declares neither is refused for readback: Test connection stops at
"Collector accepted" and freshness says "not verifiable from here".

HTTP goes through an injected function, so tests use a fake backend that enforces tenant-scoped tokens.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

Isolation = Literal["tenant-credential", "dedicated"]
# (method, url, headers) -> (status, body)
Http = Callable[[str, str, dict[str, str]], Awaitable[tuple[int, str]]]


async def urllib_http(method: str, url: str, headers: dict[str, str]) -> tuple[int, str]:
    """The real HTTP function: https only, no redirects followed, bounded."""
    import asyncio

    if not url.startswith("https://"):
        return 0, "refused: readback is https only"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a: Any, **k: Any) -> None:
            return None

    def call() -> tuple[int, str]:
        req = urllib.request.Request(url, method=method, headers=headers)  # noqa: S310 - https only, above
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=15) as resp:
                return resp.status, resp.read(1_000_000).decode(errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.code, ""
        except OSError as exc:
            return 0, type(exc).__name__

    return await asyncio.to_thread(call)


def _selector(factory_id: str, product_id: str) -> str:
    """Loki's OTLP ingestion keeps these resource attributes as structured metadata, so they are filters after a
    stream selector that matches any service: `service.name` is never the lookup key (§3a)."""
    return f'{{service_name=~".+"}} | agent_factory_factory_id="{factory_id}" | agent_factory_product_id="{product_id}"'


@dataclass
class LokiQuery:
    """A Loki-compatible query API (Grafana Cloud Logs, or a Loki this factory alone writes to). Resource
    attributes arrive as structured metadata / labels with dots as underscores."""

    name: str
    isolation: Isolation | None
    endpoint: str  # https://logs-prod-…grafana.net
    auth: str  # the full Authorization header value, from the read credential reference
    http: Http = urllib_http

    async def _query(self, logql: str, since_s: int) -> list[dict[str, Any]] | None:
        now = int(datetime.now(UTC).timestamp())
        q = urllib.parse.urlencode(
            {
                "query": logql,
                "start": str((now - since_s) * 1_000_000_000),
                "end": str(now * 1_000_000_000),
                "limit": "1",
            }
        )
        status, body = await self.http(
            "GET", f"{self.endpoint.rstrip('/')}/loki/api/v1/query_range?{q}", {"Authorization": self.auth}
        )
        if status != 200:
            return None
        try:
            result = json.loads(body)["data"]["result"]
        except (ValueError, KeyError, TypeError):
            return None
        return result if isinstance(result, list) else None

    async def find_test(self, test_id: str, factory_id: str, product_id: str) -> bool | None:
        """True: the test record is there for this factory and product; False: not (yet); None: refused or
        unreadable (the backend hop failed)."""
        sel = _selector(factory_id, product_id)
        found = await self._query(f'{sel} | agent_factory_test_id="{test_id}"', 900)
        return None if found is None else bool(found)

    async def last_real(self, factory_id: str, product_id: str) -> datetime | None:
        """When real data last arrived, test records excluded."""
        sel = _selector(factory_id, product_id)
        found = await self._query(f'{sel} | agent_factory_test_id=""', 24 * 3600)
        newest: datetime | None = None
        for stream in found or []:
            for ts, _line in stream.get("values") or []:
                at = datetime.fromtimestamp(int(ts) / 1e9, UTC)
                newest = at if newest is None or at > newest else newest
        return newest


# adapter id -> (what it is, the isolation it declares)
BACKENDS: dict[str, tuple[str, Isolation | None]] = {
    "grafana-cloud": ("Grafana Cloud (a stack per factory, stack-scoped tokens)", "tenant-credential"),
    "loki-dedicated": ("A Loki this factory alone writes to", "dedicated"),
    "loki-shared": ("A Loki shared with others (no readback: isolation can't be proved)", None),
}


def make(backend: str, endpoint: str, credential: str, http: Http = urllib_http) -> LokiQuery | None:
    """The adapter for a product's settings, or None when it isn't known. `credential`: a bearer token, or
    `user:token` for basic auth (Grafana Cloud)."""
    if backend not in BACKENDS:
        return None
    auth = "Basic " + base64.b64encode(credential.encode()).decode() if ":" in credential else f"Bearer {credential}"
    return LokiQuery(backend, BACKENDS[backend][1], endpoint, auth, http)
