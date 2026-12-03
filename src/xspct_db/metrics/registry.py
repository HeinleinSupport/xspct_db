# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2024 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Prometheus registry and metric-factory helpers.

All symbols in this module guard the ``prometheus_client`` import with a
try/except so that the rest of the package can be imported safely even when
``prometheus_client`` is not installed.  When the library is absent every
factory function returns a no-op stub instead of a real metric object.
"""

from __future__ import annotations

from typing import Any
from weakref import WeakKeyDictionary

DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

try:
    from prometheus_client import (
        CollectorRegistry,
        Counter,
        Gauge,
        Histogram,
        PlatformCollector,
        ProcessCollector,
    )
    from prometheus_client.metrics_core import (
        CounterMetricFamily,
        GaugeMetricFamily,
    )

    _HAS_PROMETHEUS = True
except ImportError:  # pragma: no cover
    _HAS_PROMETHEUS = False
    CollectorRegistry = None  # type: ignore[assignment,misc]
    Counter = None  # type: ignore[assignment,misc]
    Gauge = None  # type: ignore[assignment,misc]
    Histogram = None  # type: ignore[assignment,misc]
    PlatformCollector = None  # type: ignore[assignment,misc]
    ProcessCollector = None  # type: ignore[assignment,misc]
    CounterMetricFamily = None  # type: ignore[assignment,misc]
    GaugeMetricFamily = None  # type: ignore[assignment,misc]


# ---------------------------------------------------------------------------
# No-op stubs
# ---------------------------------------------------------------------------


class _NoOpLabels:
    """Returned by _NoOpMetric.labels() — also a no-op."""

    def inc(self, amount: float = 1) -> None:  # noqa: ARG002
        pass

    def set(self, value: float) -> None:  # noqa: ARG002
        pass

    def observe(self, amount: float) -> None:  # noqa: ARG002
        pass


class _NoOpMetric:
    """Silent no-op metric used when prometheus_client is not installed."""

    def inc(self, amount: float = 1) -> None:  # noqa: ARG002
        pass

    def set(self, value: float) -> None:  # noqa: ARG002
        pass

    def observe(self, amount: float) -> None:  # noqa: ARG002
        pass

    def labels(self, **kwargs: Any) -> "_NoOpLabels":  # noqa: ARG002
        return _NoOpLabels()


# ---------------------------------------------------------------------------
# Global registry (None when prometheus_client absent)
# ---------------------------------------------------------------------------

if _HAS_PROMETHEUS:
    REGISTRY: Any = CollectorRegistry()
    ProcessCollector(registry=REGISTRY)
    PlatformCollector(registry=REGISTRY)
else:  # pragma: no cover
    REGISTRY = None


# ---------------------------------------------------------------------------
# Idempotent metric factories
# ---------------------------------------------------------------------------


def _get_existing(registry: Any, name: str) -> Any:
    """Return an already-registered collector by name, or None."""
    try:
        return registry._names_to_collectors.get(name)
    except AttributeError:
        return None


def counter(
    name: str,
    doc: str,
    labels: list[str] | None = None,
    registry: Any = None,
) -> Any:
    """Create (or return existing) Counter in *registry*.

    Returns a :class:`_NoOpMetric` when ``prometheus_client`` is not installed.
    """
    if not _HAS_PROMETHEUS:  # pragma: no cover
        return _NoOpMetric()
    reg = registry if registry is not None else REGISTRY
    total_name = name.removesuffix("_total") + "_total"
    existing = _get_existing(reg, total_name)
    if existing is not None:
        return existing
    try:
        return Counter(name, doc, labels or [], registry=reg)
    except ValueError:
        return _get_existing(reg, total_name) or _NoOpMetric()


def gauge(
    name: str,
    doc: str,
    labels: list[str] | None = None,
    registry: Any = None,
) -> Any:
    """Create (or return existing) Gauge in *registry*.

    Returns a :class:`_NoOpMetric` when ``prometheus_client`` is not installed.
    """
    if not _HAS_PROMETHEUS:  # pragma: no cover
        return _NoOpMetric()
    reg = registry if registry is not None else REGISTRY
    existing = _get_existing(reg, name)
    if existing is not None:
        return existing
    try:
        return Gauge(name, doc, labels or [], registry=reg)
    except ValueError:
        return _get_existing(reg, name) or _NoOpMetric()


def histogram(
    name: str,
    doc: str,
    labels: list[str] | None = None,
    buckets: tuple[float, ...] = DEFAULT_BUCKETS,
    registry: Any = None,
) -> Any:
    """Create (or return existing) Histogram in *registry*.

    Returns a :class:`_NoOpMetric` when ``prometheus_client`` is not installed.
    """
    if not _HAS_PROMETHEUS:  # pragma: no cover
        return _NoOpMetric()
    reg = registry if registry is not None else REGISTRY
    existing = _get_existing(reg, name + "_bucket")
    if existing is None:
        existing = _get_existing(reg, name + "_count")
    if existing is not None:
        return existing
    try:
        return Histogram(name, doc, labels or [], buckets=buckets, registry=reg)
    except ValueError:
        return _get_existing(reg, name + "_count") or _NoOpMetric()


# ---------------------------------------------------------------------------
# Custom collector: bridges stats.stats dict → Prometheus exposition
# ---------------------------------------------------------------------------


_backend_errors: Any = _NoOpMetric()
_redis_errors: Any = _NoOpMetric()
_prefilter_reloads: Any = _NoOpMetric()


def register_event_counters(registry: Any = None) -> None:
    global _backend_errors, _redis_errors, _prefilter_reloads
    _backend_errors = counter(
        "xspct_db_backend_errors_total",
        "Backend errors",
        ["backend", "query", "kind"],
        registry=registry,
    )
    _redis_errors = counter(
        "xspct_db_redis_errors_total",
        "Redis operation errors",
        ["op"],
        registry=registry,
    )
    _prefilter_reloads = counter(
        "xspct_db_prefilter_reloads_total",
        "Domain prefilter reload outcomes",
        ["source", "result"],
        registry=registry,
    )


def count_backend_error(cfg: dict[str, Any], backend: str, query: str, kind: str) -> None:
    if cfg.get("xspct_db_metrics_enabled", False):
        _backend_errors.labels(backend=backend, query=query, kind=kind).inc()


def count_redis_error(cfg: dict[str, Any], op: str) -> None:
    if cfg.get("xspct_db_metrics_enabled", False):
        _redis_errors.labels(op=op).inc()


def count_prefilter_reload(cfg: dict[str, Any], source: str, result: str) -> None:
    if cfg.get("xspct_db_metrics_enabled", False):
        _prefilter_reloads.labels(source=source, result=result).inc()


class _StatsCollector:
    """A prometheus_client Collector that reads xspct_db stats on demand."""

    def __init__(self) -> None:
        self.cfg: dict[str, Any] = {}

    def describe(self) -> list[Any]:
        # Return empty to avoid metric name conflicts; collect() is authoritative.
        return []

    def collect(self) -> list[Any]:  # type: ignore[return]
        if GaugeMetricFamily is None or CounterMetricFamily is None:  # pragma: no cover
            return []
        try:
            from xspct_db import prefilter
            from xspct_db import stats as _stats
        except ImportError:  # pragma: no cover
            return []

        s = _stats.stats
        metrics: list[Any] = []

        _simple: list[tuple[str, str, str, str]] = [
            ("xspct_db_requests_total", "counter", "Total client requests", "requests_total"),
            ("xspct_db_requests_known_total", "counter", "Requests where user was found", "requests_known"),
            ("xspct_db_requests_unknown_total", "counter", "Requests where user was not found", "requests_unknown"),
            ("xspct_db_local_cache_hits_total", "counter", "Local in-process cache hits", "local_cache_hits"),
            ("xspct_db_local_cache_misses_total", "counter", "Local in-process cache misses", "local_cache_misses"),
            (
                "xspct_db_response_cache_hits_total",
                "counter",
                "Response cache hits",
                "response_cache_hits",
            ),
            (
                "xspct_db_response_cache_misses_total",
                "counter",
                "Response cache misses",
                "response_cache_misses",
            ),
            ("xspct_db_redis_hits_total", "counter", "Redis cache hits", "redis_hits"),
            ("xspct_db_redis_misses_total", "counter", "Redis cache misses", "redis_misses"),
            (
                "xspct_db_redis_negative_hits_total",
                "counter",
                "Redis negative cache hits",
                "redis_negative_hits",
            ),
            (
                "xspct_db_foreground_overloaded_total",
                "counter",
                "Foreground slot acquire failures",
                "foreground_overloaded",
            ),
            (
                "xspct_db_requests_timeout_total",
                "counter",
                "Requests that exceeded timeout",
                "requests_timeout",
            ),
            (
                "xspct_db_background_completed_total",
                "counter",
                "Background tasks completed",
                "background_completed",
            ),
            (
                "xspct_db_background_rejected_total",
                "counter",
                "Background tasks rejected",
                "background_rejected",
            ),
            (
                "xspct_db_background_errors_total",
                "counter",
                "Background tasks that raised errors",
                "background_errors",
            ),
            (
                "xspct_db_foreground_in_flight",
                "gauge",
                "Queries currently holding a foreground slot",
                "foreground_in_flight",
            ),
            (
                "xspct_db_background_in_flight",
                "gauge",
                "Timed-out queries still running in a background slot",
                "background_in_flight",
            ),
            (
                "xspct_db_wildcard_domain_hits_total",
                "counter",
                "Wildcard domain fallback hits",
                "wildcard_domain_hits",
            ),
            (
                "xspct_db_wildcard_domain_misses_total",
                "counter",
                "Wildcard domain fallback misses",
                "wildcard_domain_misses",
            ),
            (
                "xspct_db_prefilter_domains",
                "gauge",
                "Current number of domains in the prefilter set",
                "prefilter_domain_count",
            ),
            (
                "xspct_db_prefilter_domain_hits_total",
                "counter",
                "Addresses allowed by domain filter",
                "prefilter_domain_hits",
            ),
            (
                "xspct_db_prefilter_domain_misses_total",
                "counter",
                "Addresses blocked by domain filter",
                "prefilter_domain_misses",
            ),
            (
                "xspct_db_prefilter_pattern_hits_total",
                "counter",
                "Addresses allowed by pattern filter",
                "prefilter_pattern_hits",
            ),
            (
                "xspct_db_prefilter_pattern_misses_total",
                "counter",
                "Addresses blocked by pattern filter",
                "prefilter_pattern_misses",
            ),
        ]

        for prom_name, mtype, doc, stat_key in _simple:
            val = s.get(stat_key, 0)
            if mtype == "counter":
                m = CounterMetricFamily(prom_name, doc)
                m.add_metric([], float(val))
            else:
                m = GaugeMetricFamily(prom_name, doc)
                m.add_metric([], float(val))
            metrics.append(m)

        active, age, max_age = prefilter.prefilter_state(self.cfg)
        metrics.extend(
            [
                GaugeMetricFamily("xspct_db_prefilter_domain_set_active", "Domain prefilter is active", value=int(active)),
                GaugeMetricFamily("xspct_db_prefilter_domain_set_age_seconds", "Seconds since last valid load", value=age),
                GaugeMetricFamily("xspct_db_prefilter_max_age_seconds", "Configured domain prefilter lifetime", value=max_age),
            ]
        )

        connections = GaugeMetricFamily("xspct_db_pool_connections", "Current pool connections", labels=["pool"])
        maximum = GaugeMetricFamily("xspct_db_pool_connections_max", "Configured pool capacity", labels=["pool"])
        free = GaugeMetricFamily("xspct_db_pool_connections_free", "Idle pool connections", labels=["pool"])
        for backend, query, size, limit, idle in _stats.iter_pool_connections(self.cfg):
            if size < 0:
                continue
            label = [f"{backend}:{query}" if query is not None else backend]
            connections.add_metric(label, size)
            if limit is not None:
                maximum.add_metric(label, limit)
            if idle is not None:
                free.add_metric(label, idle)
        metrics.extend(family for family in (connections, maximum, free) if family.samples)

        # Per-span rolling latency baselines (median / p90 / p99 / max) plus the
        # anomaly counter.  These come from xspct_db.latency, which keeps a
        # bounded rolling window per span — the same numbers the periodic STATS
        # lines print, so log and scrape never disagree.
        try:
            from xspct_db import latency as _latency
        except ImportError:  # pragma: no cover
            _latency = None  # type: ignore[assignment]

        if _latency is not None and _latency.enabled():
            snap = _latency.snapshot()
            if snap:
                families = {
                    "median": GaugeMetricFamily(
                        "xspct_db_span_median_seconds",
                        "Rolling median latency per instrumented span",
                        labels=["span"],
                    ),
                    "p90": GaugeMetricFamily(
                        "xspct_db_span_p90_seconds",
                        "Rolling 90th percentile latency per instrumented span",
                        labels=["span"],
                    ),
                    "p99": GaugeMetricFamily(
                        "xspct_db_span_p99_seconds",
                        "Rolling 99th percentile latency per instrumented span",
                        labels=["span"],
                    ),
                    "max": GaugeMetricFamily(
                        "xspct_db_span_max_seconds",
                        "Highest latency observed per instrumented span",
                        labels=["span"],
                    ),
                }
                anomalies_m = CounterMetricFamily(
                    "xspct_db_span_anomalies_total",
                    "Samples exceeding the anomaly factor over the rolling median",
                    labels=["span"],
                )
                observed_m = CounterMetricFamily(
                    "xspct_db_span_observations_total",
                    "Latency samples recorded per instrumented span",
                    labels=["span"],
                )
                for span_name, values in snap.items():
                    for key, family in families.items():
                        family.add_metric([span_name], float(values[key]))
                    anomalies_m.add_metric([span_name], float(values["anomalies"]))
                    observed_m.add_metric([span_name], float(values["count"]))
                metrics.extend(families.values())
                metrics.append(anomalies_m)
                metrics.append(observed_m)

        # Per-query timing
        queries = s.get("queries", {})
        if queries:
            count_m = CounterMetricFamily(
                "xspct_db_query_requests_total",
                "Queries executed per backend",
                labels=["query"],
            )
            duration_m = CounterMetricFamily(
                "xspct_db_query_duration_seconds_total",
                "Accumulated query time per backend",
                labels=["query"],
            )
            for qk, qs in queries.items():
                count_m.add_metric([qk], float(qs.get("count", 0)))
                duration_m.add_metric([qk], float(qs.get("time_total", 0.0)))
            metrics.append(count_m)
            metrics.append(duration_m)

        return metrics


_stats_collectors: WeakKeyDictionary[Any, _StatsCollector] = WeakKeyDictionary()


def register_stats_collector(registry: Any = None, *, cfg: dict[str, Any] | None = None) -> None:
    """Register the :class:`_StatsCollector` with *registry* (default: REGISTRY)."""
    if not _HAS_PROMETHEUS:  # pragma: no cover
        return
    reg = registry if registry is not None else REGISTRY
    collector = _stats_collectors.get(reg)
    if collector is None:
        collector = _StatsCollector()
        reg.register(collector)
        _stats_collectors[reg] = collector
    if cfg is not None:
        collector.cfg = cfg
