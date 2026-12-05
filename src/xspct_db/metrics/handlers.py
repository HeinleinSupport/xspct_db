# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2024 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""HTTP handler for the /metrics Prometheus endpoint."""

from __future__ import annotations

import weakref
from typing import Any

from aiohttp import web
from cachetools import TTLCache

from ..auth import verify_metrics_auth
from ..utils import generate_session_id

# Per-app response cache.  Kept outside the app mapping because aiohttp deprecates
# changing the state of an application once it has started; the weak keys keep
# test apps from leaking (and from sharing a cache with each other).
_response_caches: weakref.WeakKeyDictionary[web.Application, TTLCache] = weakref.WeakKeyDictionary()


async def metrics_handler(request: web.Request, *, registry: Any = None) -> web.Response:
    """Serve Prometheus text metrics with optional auth and TTL caching."""
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

    from .registry import REGISTRY

    cfg: dict[str, Any] = request.app["config"]
    s = f"<metrics-{generate_session_id()}>"

    if not verify_metrics_auth(s, request, cfg):
        return web.Response(
            status=401,
            text="401 Unauthorized",
            headers={"WWW-Authenticate": 'Basic realm="xspct-db metrics", charset="UTF-8"'},
        )

    ttl = int(cfg.get("xspct_db_metrics_cache_ttl", 5))

    cache = _response_caches.get(request.app)
    if cache is None or cache.ttl != ttl:
        cache = TTLCache(maxsize=1, ttl=ttl)
        _response_caches[request.app] = cache

    body: bytes | None = cache.get("latest")
    if body is None:
        body = generate_latest(REGISTRY if registry is None else registry)
        cache["latest"] = body

    return web.Response(
        body=body,
        # Authenticated by a header, so a shared HTTP cache must never serve it by URL alone.
        headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"},
    )
