# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2024 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Tests for the /metrics HTTP handler."""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestClient, TestServer
from prometheus_client import CollectorRegistry

# ---------------------------------------------------------------------------
# Minimal app factory for handler tests
# ---------------------------------------------------------------------------


def _make_metrics_app(cfg: dict[str, Any], registry: CollectorRegistry) -> web.Application:
    """Build a minimal app that serves /metrics with the given config."""
    from xspct_db.metrics.handlers import metrics_handler

    app = web.Application()
    app["config"] = cfg
    app.router.add_get("/metrics", metrics_handler)
    return app


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


SCRAPE = {"X-Api-Key": "metrics-key"}


@pytest.fixture
def reg() -> CollectorRegistry:
    return CollectorRegistry()


@pytest.fixture
def base_cfg() -> dict[str, Any]:
    return {
        "xspct_db_api_header": "X-Api-Key",
        "xspct_db_api_key": ["test-key"],
        "xspct_db_api_key_verify_fail": True,
        "xspct_db_metrics_api_key": ["metrics-key"],
        "xspct_db_metrics_auth": {"basic_auth_users": {}},
        "xspct_db_metrics_cache_ttl": 5,
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_metrics_handler_returns_200(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """Handler returns 200 with valid Prometheus content-type."""
    # Register the loop-lag gauge so there's something to output.
    from xspct_db.metrics.registry import gauge

    gauge("event_loop_lag_seconds_h1", "test", registry=reg)

    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/metrics", headers=SCRAPE)
        assert resp.status == 200
        ct = resp.headers.get("Content-Type", "")
        assert "text/plain" in ct


async def test_metrics_handler_body_contains_process_metrics(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """Body includes process_resident_memory_bytes from ProcessCollector."""
    from prometheus_client import ProcessCollector

    ProcessCollector(registry=reg)

    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/metrics", headers=SCRAPE)
        body = await resp.text()
        assert "process_resident_memory_bytes" in body


async def test_metrics_handler_unauthorized_without_credentials(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """Returns 401 with a Basic challenge when no credentials are provided."""
    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/metrics")
        assert resp.status == 401
        assert resp.headers["WWW-Authenticate"].startswith("Basic ")


async def test_metrics_handler_rejects_query_api_key(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """The key for the query endpoints is not a metrics credential."""
    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/metrics", headers={"X-Api-Key": "test-key"})
        assert resp.status == 401


async def test_metrics_handler_rejects_everything_when_unconfigured(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """Without a metrics key or Basic user the endpoint is closed, not open."""
    base_cfg["xspct_db_metrics_api_key"] = []
    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        assert (await c.get("/metrics")).status == 401
        assert (await c.get("/metrics", headers={"X-Api-Key": ""})).status == 401


async def test_metrics_handler_authorized_with_metrics_key(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """Returns 200 when the dedicated metrics key is supplied."""
    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/metrics", headers=SCRAPE)
        assert resp.status == 200


async def test_metrics_response_must_not_be_stored_by_shared_caches(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """The scrape is authorised by a header, so it must not be cacheable by URL."""
    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/metrics", headers=SCRAPE)
        assert resp.headers["Cache-Control"] == "no-store"


async def test_metrics_handler_authorized_with_basic_auth(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """Prometheus can scrape with HTTP Basic credentials."""
    base_cfg["xspct_db_metrics_api_key"] = []
    base_cfg["xspct_db_metrics_auth"] = {"basic_auth_users": {"monitor": "s3cret"}}
    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        assert (await c.get("/metrics", headers={"Authorization": encode_basic_auth("monitor", "s3cret")})).status == 200
        assert (await c.get("/metrics", headers={"Authorization": encode_basic_auth("monitor", "wrong")})).status == 401


async def test_metrics_cache_is_not_served_to_unauthenticated_clients(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """A cached scrape body must not bypass authentication."""
    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        assert (await c.get("/metrics", headers=SCRAPE)).status == 200
        assert (await c.get("/metrics")).status == 401


async def test_metrics_handler_body_contains_wildcard_counters(base_cfg: dict[str, Any], reg: CollectorRegistry):
    """Body includes wildcard fallback counters exported from stats."""
    from xspct_db import stats as xstats
    from xspct_db.metrics.registry import register_stats_collector

    xstats.reset()
    xstats.stats["wildcard_domain_hits"] = 2
    xstats.stats["wildcard_domain_misses"] = 1
    register_stats_collector()

    app = _make_metrics_app(base_cfg, reg)
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/metrics", headers=SCRAPE)
        body = await resp.text()
        assert "xspct_db_wildcard_domain_hits_total 2.0" in body
        assert "xspct_db_wildcard_domain_misses_total 1.0" in body
