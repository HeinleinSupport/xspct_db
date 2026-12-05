# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2024 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Integration tests for setup_metrics() and the /metrics endpoint."""

from __future__ import annotations

import sys
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from prometheus_client import CollectorRegistry
from prometheus_client.parser import text_string_to_metric_families
from redis.exceptions import ConnectionError

from xspct_db import __version__, cache, prefilter
from xspct_db.backends import ldap_backend, mysql_backend
from xspct_db.metrics.registry import count_backend_error, count_redis_error
from xspct_db.server import create_app

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SCRAPE = {"X-Api-Key": "metrics-key"}


def _base_cfg(**overrides) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "xspct_db_listen_address": ["127.0.0.1"],
        "xspct_db_listen_port": "11350",
        "xspct_db_listen_backlog": 128,
        "xspct_db_log_level": 50,
        "xspct_db_log_prefix": "Test",
        "xspct_db_api_header": "X-Api-Key",
        "xspct_db_api_key": ["test-key"],
        "xspct_db_api_key_verify_fail": True,
        "xspct_db_rspamd_header": "X-Rspamd-ID",
        "xspct_db_request_timeout": 0,
        "xspct_db_request_timeout_header": "",
        "xspct_db_foreground_slots": 30,
        "xspct_db_background_slots": 5,
        "xspct_db_stats_enabled": False,
        "xspct_db_stats_interval": 60,
        "xspct_db_stats_sample_interval": 10,
        "xspct_db_metrics_enabled": False,
        "xspct_db_metrics_cache_ttl": 5,
        "xspct_db_metrics_api_key": ["metrics-key"],
        "xspct_db_metrics_auth": {"basic_auth_users": {}},
        "xspct_db_tls": {"tls_enabled": False, "tls_cert": "", "tls_key": ""},
        "xspct_db_key_translation": {},
        "xspct_db_value_split": {},
        "xspct_db_queries": {"test_dummy": {"db_type": "dummy"}},
        "xspct_db_ldap_pool_minconn": 2,
        "xspct_db_ldap_pool_maxconn": 20,
        "xspct_db_mysql_pool_minconn": 1,
        "xspct_db_mysql_pool_maxconn": 20,
        "xspct_db_redis_cache": {
            "enabled": False,
            "host": "localhost",
            "port": 6379,
            "user": "",
            "password": "",
            "decode_responses": True,
            "prefix_user": "xspct_db_user_",
            "prefix_alias": "xspct_db_alias_",
            "prefix_negative_alias": "xspct_db_neg_alias_",
            "expire": 60,
            "expire_negative": 60,
            "connect_timeout": 1,
            "query_timeout": 1,
            "max_connections": 40,
            "max_errors": 2,
        },
        "xspct_db_yaml_data": {},
        "xspct_db_rspamd_alias_fields": ["aliases"],
        "xspct_db_reject_level_map": {"5": 13, "6": 15, "6.31": 17},
        "xspct_db_reject_level_default": 15,
        "xspct_db_rspamd_rules": None,
        "xspct_db_local_cache": {
            "enabled": False,
            "expire": 20,
            "expire_negative": 20,
            "max_entries": 10000,
        },
        "xspct_db_response_cache": {
            "enabled": False,
            "expire": 10,
            "max_entries": 5000,
            "rspamd_key_fields": ["from", "rcpts", "mta-name", "settings-name", "settings-id"],
        },
    }
    cfg.update(overrides)
    return cfg


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_metrics_disabled_no_import():
    """With xspct_db_metrics_enabled=false the /metrics route is not registered."""
    cfg = _base_cfg(xspct_db_metrics_enabled=False)
    app = create_app(cfg)
    count_backend_error(cfg, "ldap", "unused", "query")
    count_redis_error(cfg, "get")
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/metrics", headers=SCRAPE)
        # Should still get a 405/404 from the original MetricsView-less setup_routes,
        # not a 200 from the prometheus handler.
        # The app has no /metrics route → aiohttp returns 404.
        assert resp.status == 404


async def test_metrics_enabled_returns_200():
    """The scrape is parseable and application metrics use a common prefix."""
    cfg = _base_cfg(xspct_db_metrics_enabled=True, xspct_db_types_enabled={"yaml": True, "dummy": True, "ldap": False})
    before = time.time()
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as c:
        await c.get("/ping")
        resp = await c.get("/metrics", headers=SCRAPE)
        assert resp.status == 200
        samples = {
            sample.name: sample for family in text_string_to_metric_families(await resp.text()) for sample in family.samples
        }
    assert all(name.startswith(("xspct_db_", "process_", "python_")) for name in samples)
    assert samples["xspct_db_event_loop_lag_seconds"].value >= 0
    build = samples["xspct_db_build_info"]
    assert build.value == 1
    assert build.labels["version"] == __version__
    assert build.labels["backends"] == "dummy,yaml"
    assert before <= samples["xspct_db_start_time_seconds"].value <= time.time()


async def test_metrics_aggregates_multiple_requests():
    """Multiple requests aggregate correctly in the global registry."""

    cfg = _base_cfg(xspct_db_metrics_enabled=True)
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as c:
        await c.get("/ping")
        await c.get("/ping")
        resp = await c.get("/metrics", headers=SCRAPE)
        assert resp.status == 200
        body = await resp.text()
        assert "xspct_db_http_requests_total" in body


@pytest.mark.parametrize(
    ("backend", "kind", "status_text"),
    [
        ("ldap", "query", "500 LDAP query error"),
        ("ldap", "timeout", "500 LDAP query error"),
        ("ldap", "connection", "500 LDAP query error"),
        ("ldap", "connection", "500 LDAP connection error"),
        ("ldap", "query", "500 LDAP connection error"),
        ("mysql", "connection", "500 MySQL connection error"),
        ("mysql", "connection", "500 MySQL query error"),
        ("mysql", "timeout", "500 MySQL query error"),
        ("mysql", "query", "500 MySQL query error"),
    ],
)
async def test_backend_errors_are_not_unknown(monkeypatch, backend, kind, status_text):
    from xspct_db.metrics.registry import REGISTRY

    pool = MagicMock()
    if backend == "ldap":
        from bonsai import errors

        acquire = pool.spawn.return_value.__aenter__
        if status_text == "500 LDAP connection error":
            if kind == "connection":
                acquire.side_effect = errors.ConnectionError("unavailable")
            else:
                acquire.return_value.search = AsyncMock(return_value=[{"mail": ["alice@mailexample.test"]}])
                monkeypatch.setattr(ldap_backend, "translate_entries", MagicMock(side_effect=ValueError("invalid entry")))
        else:
            error = {"timeout": errors.TimeoutError, "connection": errors.ConnectionError, "query": errors.LDAPError}[kind]
            acquire.return_value.search = AsyncMock(side_effect=error("unavailable"))
        monkeypatch.setitem(ldap_backend._pools, "mail_lookup", pool)
        query = {"db_type": "ldap", "base_dn": "dc=example", "search_filter": "(mail=*)"}
    else:
        import aiomysql

        if status_text == "500 MySQL connection error":
            pool.acquire.return_value.__aenter__.side_effect = aiomysql.OperationalError("unavailable")
        else:
            conn = pool.acquire.return_value.__aenter__.return_value
            conn.cursor = MagicMock()
            exc = aiomysql.Error("failed")
            if kind in {"connection", "timeout"}:
                from pymysql.constants import CR

                exc = aiomysql.OperationalError(CR.CR_SERVER_LOST, "connection lost")
                if kind == "timeout":
                    exc.__cause__ = TimeoutError()
            conn.cursor.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=exc)
        monkeypatch.setitem(mysql_backend._pools, "mail_lookup", pool)
        query = {"db_type": "mysql", "query": "SELECT mail FROM users"}

    cfg = _base_cfg(xspct_db_metrics_enabled=True, xspct_db_queries={"mail_lookup": query})
    app = create_app(cfg)
    labels = {"backend": backend, "query": "mail_lookup", "kind": kind}
    metric = "xspct_db_backend_errors_total"
    unknown = "xspct_db_requests_unknown_total"
    previous = REGISTRY.get_sample_value(metric, labels) or 0
    unknown_before = REGISTRY.get_sample_value(unknown)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/v1/query/alice@mailexample.test", headers={"X-Api-Key": "test-key"})
        assert resp.status == 500
        assert await resp.text() == status_text
        assert REGISTRY.get_sample_value(metric, labels) == previous + 1
        assert REGISTRY.get_sample_value(unknown) == unknown_before


@pytest.mark.parametrize(("backend", "driver"), [("ldap", "bonsai"), ("mysql", "aiomysql")])
async def test_missing_backend_driver_counts_pool_init_and_request_failure(monkeypatch, backend, driver):
    from xspct_db.metrics.registry import REGISTRY

    monkeypatch.setitem(sys.modules, driver, None)
    cfg = _base_cfg(
        xspct_db_metrics_enabled=True,
        xspct_db_types_enabled={backend: True},
        xspct_db_queries={"missing_driver": {"db_type": backend}, "test_dummy": {"db_type": "dummy"}},
    )
    app = create_app(cfg)
    metric = "xspct_db_backend_errors_total"
    pool_init = {"backend": backend, "query": "missing_driver", "kind": "pool_init"}
    connection = dict(pool_init, kind="connection")
    init_before = REGISTRY.get_sample_value(metric, pool_init) or 0
    conn_before = REGISTRY.get_sample_value(metric, connection) or 0
    async with TestClient(TestServer(app)) as client:
        assert REGISTRY.get_sample_value(metric, pool_init) == init_before + 1
        resp = await client.get("/v1/query/alice@mailexample.test", headers={"X-Api-Key": "test-key"})
        assert resp.status == 500
        assert await resp.text() == f"500 {driver} not installed"
        assert REGISTRY.get_sample_value(metric, connection) == conn_before + 1


async def test_missing_prometheus_client_disables_scrape(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "prometheus_client", None)
    app = create_app(_base_cfg(xspct_db_metrics_enabled=True))
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/metrics")).status == 404
        assert (await client.get("/ping")).status == 200
    assert "prometheus-client is not installed" in caplog.text


@pytest.mark.parametrize("fails", [False, True])
async def test_redis_prefilter_reload_outcome(monkeypatch, fails):
    from xspct_db.metrics.registry import REGISTRY

    cfg = _base_cfg(
        xspct_db_metrics_enabled=True,
        xspct_db_prefilter_domains={"redis_key": "domains", "min_domains": 1},
    )
    create_app(cfg)
    smembers = AsyncMock(return_value={"mailexample.test"}, side_effect=ConnectionError() if fails else None)
    monkeypatch.setattr(cache, "connection", SimpleNamespace(smembers=smembers))
    monkeypatch.setattr(prefilter, "_domain_set", frozenset())
    monkeypatch.setattr(prefilter, "_domain_set_active", False)
    monkeypatch.setattr(prefilter, "_domain_set_loaded_at", None)
    monkeypatch.setattr(prefilter, "_domain_set_expired_logged", False)
    monkeypatch.setitem(prefilter._stats.stats, "prefilter_domain_count", 0)
    metric = "xspct_db_prefilter_reloads_total"
    labels = {"source": "redis", "result": "error" if fails else "ok"}
    before = REGISTRY.get_sample_value(metric, labels) or 0
    redis_metric = "xspct_db_redis_errors_total"
    redis_before = REGISTRY.get_sample_value(redis_metric, {"op": "get"}) or 0
    await prefilter._reload_domains(cfg, redis_only=True)
    assert REGISTRY.get_sample_value(metric, labels) == before + 1
    assert (REGISTRY.get_sample_value(redis_metric, {"op": "get"}) or 0) == redis_before + int(fails)


async def test_redis_get_error_preserves_cache_miss(monkeypatch):
    from xspct_db.metrics.registry import REGISTRY

    cfg = _base_cfg(xspct_db_metrics_enabled=True)
    cfg["xspct_db_redis_cache"]["enabled"] = True
    create_app(cfg)
    conn = MagicMock()
    conn.pipeline.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=ConnectionError("unavailable"))
    monkeypatch.setattr(cache, "connection", conn)
    monkeypatch.setattr(cache, "error_count", 0)
    monkeypatch.setattr(cache, "errors", [])
    metric = "xspct_db_redis_errors_total"
    previous = REGISTRY.get_sample_value(metric, {"op": "get"}) or 0
    assert await cache.get_object("test", "alice@mailexample.test", cfg) is None
    assert REGISTRY.get_sample_value(metric, {"op": "get"}) == previous + 1


def test_pool_scrape_reads_live_values_and_omits_broken_pool(monkeypatch, caplog):
    from xspct_db.metrics.registry import register_stats_collector

    class BrokenPool:
        @property
        def size(self):
            raise RuntimeError("unavailable")

    redis_pool = SimpleNamespace(_available_connections=[object()], _in_use_connections={object()})
    monkeypatch.setattr(cache, "connection", SimpleNamespace(connection_pool=redis_pool))
    ldap_pool = SimpleNamespace(idle_connection=1, shared_connection=2)
    monkeypatch.setattr(ldap_backend, "_pools", {"directory": ldap_pool})
    mysql_pool = SimpleNamespace(size=5, freesize=2)
    monkeypatch.setattr(mysql_backend, "_pools", {"accounts": mysql_pool, "broken": BrokenPool()})
    cfg = _base_cfg(xspct_db_types_enabled={"ldap": True, "mysql": True})
    cfg["xspct_db_queries"]["accounts"] = {"pool_maxconn": 8}
    registry = CollectorRegistry()
    register_stats_collector(registry, cfg=cfg)

    assert registry.get_sample_value("xspct_db_pool_connections", {"pool": "redis"}) == 2
    assert registry.get_sample_value("xspct_db_pool_connections", {"pool": "ldap:directory"}) == 3
    assert registry.get_sample_value("xspct_db_pool_connections_max", {"pool": "mysql:accounts"}) == 8
    assert registry.get_sample_value("xspct_db_pool_connections_free", {"pool": "mysql:accounts"}) == 2
    assert registry.get_sample_value("xspct_db_pool_connections", {"pool": "mysql:broken"}) is None
    mysql_pool.size = 6
    assert registry.get_sample_value("xspct_db_pool_connections", {"pool": "mysql:accounts"}) == 6
    assert caplog.text.count("Cannot read mysql pool statistics for broken") == 1


async def test_prefilter_scrape_tracks_reload_outcomes_and_expiry(monkeypatch, tmp_path):
    from xspct_db.metrics.registry import REGISTRY

    domain_file = tmp_path / "domains"
    domain_file.write_text("mailexample.test\n")
    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(prefilter, "time", clock)
    for key, value in {
        "_domain_set": frozenset(),
        "_domain_set_loaded_at": None,
        "_domain_set_active": False,
        "_domain_set_expired_logged": False,
        "_file_mtime": 0.0,
    }.items():
        monkeypatch.setattr(prefilter, key, value)
    cfg = _base_cfg(
        xspct_db_metrics_enabled=True,
        xspct_db_metrics_cache_ttl=0,
        xspct_db_prefilter={"enabled": True},
        xspct_db_prefilter_domains={"enabled": True, "file": str(domain_file), "min_domains": 1, "max_age": 10},
    )
    app = create_app(cfg)
    active = "xspct_db_prefilter_domain_set_active"
    age = "xspct_db_prefilter_domain_set_age_seconds"
    assert REGISTRY.get_sample_value(age) == -1
    metric = "xspct_db_prefilter_reloads_total"
    previous = {
        result: REGISTRY.get_sample_value(metric, {"source": "file", "result": result}) or 0
        for result in ("ok", "defunct", "error")
    }

    async with TestClient(TestServer(app)) as client:
        assert REGISTRY.get_sample_value(active) == 1
        assert REGISTRY.get_sample_value(age) == 0
        domain_file.write_text("")
        await prefilter._reload_domains(cfg)
        assert REGISTRY.get_sample_value(active) == 1
        domain_file.unlink()
        await prefilter._reload_domains(cfg)
        clock.monotonic = lambda: 11.0
        samples = {
            sample.name: sample.value
            for family in text_string_to_metric_families(await (await client.get("/metrics", headers=SCRAPE)).text())
            for sample in family.samples
        }
        assert samples[active] == 0
        assert samples[age] == 11
        assert samples["xspct_db_prefilter_domains"] == 1
        assert "xspct_db_prefilter_domain_count" not in samples
        assert samples["xspct_db_prefilter_max_age_seconds"] == 10
    for result, count in previous.items():
        assert REGISTRY.get_sample_value(metric, {"source": "file", "result": result}) == count + 1


async def test_latency_spans_recorded_for_query_requests():
    """A real query request populates the per-span latency tracker."""
    from xspct_db import latency

    cfg = _base_cfg(xspct_db_metrics_enabled=False)
    app = create_app(cfg)
    latency.reset()
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/v1/query/alice@mailexample.test", headers={"X-Api-Key": "test-key"})
        assert resp.status == 200

    snap = latency.snapshot()
    # Total request span plus the parts measured inside it.
    assert snap["request.query"]["count"] == 1
    assert "prefilter" in snap
    assert "serialize" in snap
    assert "backend.test_dummy" in snap


async def test_latency_not_recorded_for_health_endpoints():
    """Health/ping requests are not folded into the query percentiles."""
    from xspct_db import latency

    cfg = _base_cfg(xspct_db_metrics_enabled=False)
    app = create_app(cfg)
    latency.reset()
    async with TestClient(TestServer(app)) as c:
        assert (await c.get("/ping")).status == 200

    assert "request.query" not in latency.snapshot()


async def test_latency_disabled_records_nothing():
    """xspct_db_latency.enabled=false switches the tracker off entirely."""
    from xspct_db import latency

    cfg = _base_cfg(
        xspct_db_metrics_enabled=False,
        xspct_db_latency={"enabled": False},
    )
    app = create_app(cfg)
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/v1/query/alice@mailexample.test", headers={"X-Api-Key": "test-key"})
        assert resp.status == 200

    assert latency.snapshot() == {}
    latency.configure({})


async def test_metrics_exposes_latency_spans():
    """Span percentiles and the duration histogram appear in /metrics output."""
    from xspct_db import latency

    cfg = _base_cfg(xspct_db_metrics_enabled=True, xspct_db_metrics_cache_ttl=0)
    app = create_app(cfg)
    latency.reset()
    async with TestClient(TestServer(app)) as c:
        resp = await c.get("/v1/query/alice@mailexample.test", headers={"X-Api-Key": "test-key"})
        assert resp.status == 200

        body = await (await c.get("/metrics", headers=SCRAPE)).text()

    assert "xspct_db_span_median_seconds" in body
    assert "xspct_db_span_p99_seconds" in body
    assert "xspct_db_span_anomalies_total" in body
    assert 'xspct_db_span_duration_seconds_bucket{le="0.0005",span="serialize"}' in body
    assert "xspct_db_foreground_in_flight" in body
