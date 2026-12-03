<!-- SPDX-License-Identifier: EUPL-1.2 -->
<!-- SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de> -->

# Prometheus metrics

## Enable metrics

Install the optional Prometheus client:

```bash
pip install 'xspct-db[metrics]'
```

In the service configuration:

```yaml
xspct_db_metrics_enabled: true
xspct_db_metrics_cache_ttl: 5  # seconds; 0 disables scrape caching
xspct_db_metrics_auth:
  enabled: true
  api_key: false
  basic_auth_users:
    monitor: "<same password as the Prometheus password file>"
```

Metrics authentication is optional and disabled by default. With `api_key: true`,
an existing API key is also accepted via the configured API key header.
Use TLS if the scrape crosses an untrusted network.

Example Prometheus configuration for a local service:

```yaml
scrape_configs:
  - job_name: xspct_db
    metrics_path: /metrics
    static_configs:
      - targets: ["127.0.0.1:11350"]
    basic_auth:
      username: monitor
      password_file: /etc/prometheus/secrets/xspct-db
```

## Metric reference

Application metrics use the `xspct_db_` prefix. Standard Prometheus client
metrics keep their `process_` and `python_` prefixes.
See the [API guide](api.md) for existing request, cache and query counters.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `xspct_db_http_requests_total` | Counter | `method`, `route`, `status` | HTTP requests (excluding scrapes); `route` is the route template, not the request URL. |
| `xspct_db_http_request_duration_seconds` | Histogram | `method`, `route` | HTTP request latency. |
| `xspct_db_http_requests_in_flight` | Gauge | None | HTTP requests currently being handled. |
| `xspct_db_event_loop_lag_seconds` | Gauge | None | Most recently measured event loop lag. |
| `xspct_db_backend_errors_total` | Counter | `backend`, `query`, `kind` | LDAP, MySQL and YAML errors by configured query name. Kinds: `pool_init`, `connection`, `query`, `timeout`. |
| `xspct_db_redis_errors_total` | Counter | `op` | Redis operation failures: `get`, `set`, `connect`, `pubsub`, `other` (`delete` is reserved for delete operations). |
| `xspct_db_pool_connections` | Gauge | `pool` | Current pool size as reported by the client library. |
| `xspct_db_pool_connections_max` | Gauge | `pool` | Configured pool capacity, if known. |
| `xspct_db_pool_connections_free` | Gauge | `pool` | Current idle connections, if available. |
| `xspct_db_prefilter_domains` | Gauge | None | Number of domains in the last applied set. |
| `xspct_db_prefilter_domain_set_active` | Gauge | None | `1` when the domain filter is active; `0` when disabled or bypassed. |
| `xspct_db_prefilter_domain_set_age_seconds` | Gauge | None | Seconds since the last valid load, even after expiry; `-1` if disabled or never loaded. |
| `xspct_db_prefilter_reloads_total` | Counter | `source`, `result` | File and Redis load attempts: `ok`, `defunct` (combined set below the configured minimum), or `error` (source could not be read). Inline-only loads do not increment this counter. |
| `xspct_db_prefilter_max_age_seconds` | Gauge | None | Configured domain set lifetime; `0` disables expiry. |
| `xspct_db_build_info` | Gauge | `version`, `python`, `backends` | Always `1`; `backends` is the sorted, comma-separated list of enabled backend types. |
| `xspct_db_start_time_seconds` | Gauge | None | Service start timestamp (Unix seconds). |
| `xspct_db_span_duration_seconds` | Histogram | `span` | Latency distribution, suitable for aggregation across instances. |
| `xspct_db_span_median_seconds`, `xspct_db_span_p90_seconds`, `xspct_db_span_p99_seconds`, `xspct_db_span_max_seconds` | Gauge | `span` | Rolling latency statistics matching the service logs. These are **per instance**; do not aggregate them across instances. |

Pool labels are `redis`, `ldap:<query>` or `mysql:<query>`. Pool and prefilter
gauges read live state when generating a scrape, subject to the scrape cache TTL.
An unreadable pool is omitted without blocking the other metrics. Backend
`timeout` means the backend reported a timeout; request deadlines that cannot
be attributed to a backend remain in `xspct_db_requests_timeout_total`.
`connection` includes a lost pooled connection and a request that cannot run
because its driver is missing. A missing driver also increments `pool_init`
for each affected query at startup. Backend failures are not counted as unknown users.
LDAP result-processing errors count as `query`, even when the existing HTTP
error text says `500 LDAP connection error`.

## PromQL examples

Backend errors per second, including pool initialization failures:

```promql
sum by (backend) (rate(xspct_db_backend_errors_total[5m]))
```

Failure ratio for an LDAP backend with queries `directory` and `aliases`.
Use the configured query names in both selectors. The span histogram counts
completed attempts, including failed queries, and requires latency metrics to
be enabled:

```promql
sum(rate(xspct_db_backend_errors_total{backend="ldap",query=~"directory|aliases",kind!="pool_init"}[5m]))
/
sum(rate(xspct_db_span_duration_seconds_count{span=~"backend\\.(directory|aliases)"}[5m]))
```

Pool occupancy as a fraction of configured capacity. Subtract idle connections
when measuring utilization rather than the size of the open pool:

```promql
(xspct_db_pool_connections - xspct_db_pool_connections_free)
/ xspct_db_pool_connections_max
```

Prefilter approaching expiry (80% of its configured lifetime):

```promql
(xspct_db_prefilter_domain_set_age_seconds > 0.8 * xspct_db_prefilter_max_age_seconds)
and (xspct_db_prefilter_max_age_seconds > 0)
```

For deployments with domain filtering enabled, monitor
`xspct_db_prefilter_domain_set_active == 0` for bypass.

Fleet-wide p95 latency per span:

```promql
histogram_quantile(0.95, sum by (span, le) (rate(xspct_db_span_duration_seconds_bucket[5m])))
```
