# Changelog

> **Commit convention:** starting with the release after `0.7.5`, commits follow
> [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/).
> Everything up to and including `0.7.5` uses the older `[Tag] Description`
> form and has not been rewritten retroactively. See `CONTRIBUTING.md`.

## Unreleased

## 0.11.0 — 2026-12-15

### Added
- Length limits for all input values (`xspct_db_input_max_length`, `xspct_db_input_max_lengths`); longer values get 400

### Changed
- `POST /v1/query-json` and `/v1/rspamd-settings` check the API key before the body (401 before 400)
- A request body that is not a JSON object gets 400
- Invalid configuration (wrong top-level shape or value types) aborts startup with a message and exit code 1 instead of a traceback

### Fixed
- Prefilter patterns and rewrite rules whose pattern is not a string are skipped instead of causing an error

## 0.10.2 — 2026-12-05

### Fixed
- The service starts with uvloop on Python 3.16: it runs the event loop with `uvloop.run()` instead of
  `asyncio.set_event_loop_policy()`, which is deprecated since Python 3.14 and removed in 3.16
- `xspct_db_listen_backlog` takes effect. It was passed to the request handler, where aiohttp ignored
  it with a warning at every start, so the listening socket always used aiohttp's default of 128. The
  configured value (default 256) is now used for the listening sockets

### Fixed
- The service starts with uvloop on Python 3.16: it runs the event loop with `uvloop.run()` instead of
  `asyncio.set_event_loop_policy()`, which is deprecated since Python 3.14 and removed in 3.16
- `xspct_db_listen_backlog` takes effect. It was passed to the request handler, where aiohttp ignored
  it with a warning at every start, so the listening socket always used aiohttp's default of 128. The
  configured value (default 256) is now used for the listening sockets

### Fixed
- The service starts with uvloop on Python 3.16: it runs the event loop with `uvloop.run()` instead of
  `asyncio.set_event_loop_policy()`, which is deprecated since Python 3.14 and removed in 3.16

## 0.10.1 — 2026-12-05

### Changed
- The package declares support for Python 3.13 and 3.14 and needs `redis>=5.0.1` for the `redis`
  extra. The `dev` extra pins `ruff` and `pyrefly` exactly and needs `pytest-asyncio>=0.23.5`; the
  test coverage must stay at 80 % or above

### Fixed
- `xspct_db_types_enabled` is derived from the `db_type` of the configured queries. Before, a
  configuration without this undocumented key never created the LDAP and MySQL connection pools and
  every lookup failed with `500 ... pool not initialised`. An explicit entry, including `false`,
  is kept
- The MySQL examples in `example-config.yml` and the configuration guide used `host` and `db`;
  the backend reads `server` and `database`
- The LDAP and MySQL backends attribute a row that the database matched in another case to the
  queried address, with or without `xspct_db_lowercase_keys`. Before, such a user was found by the
  database but silently dropped from the answer. An exact match wins; several rows that differ in
  case only without an exact match fail the query with `500`
- The documentation builds without warnings: wildcard rule docstring, heading anchors and
  autosummary configuration
- The metrics endpoint no longer changes the state of a running aiohttp application, which aiohttp
  deprecates: its response cache and the event-loop-lag task do not live in the application mapping
  any more, and the lag task runs as a `cleanup_ctx` hook
- Redis writes use `SET` with an expiry instead of the deprecated `SETEX`; keys and expiry are unchanged
- The `xspct-db-test-client` script is removed: it pointed to `xspct_db.test_client`, a module that
  does not exist, so the installed script failed on start

## 0.10.0 — 2026-12-05

### Added
- `/v1/rspamd-settings` takes `from-mime` (address of the `From` header) and `user`
  (authenticated user, looked up when it is an address) and returns the users of
  them together with those of the envelope sender and recipients. Both are part of
  the default `rspamd_key_fields`. `from`, `from-mime`, `user` and `rcpts` are always part of
  the response cache key, even in a configuration that lists the fields itself and leaves one out.
  `from-mime` may be `null`
- `xspct_db_rspamd_max_rcpts` (default 500, `0` turns the limit off) limits the recipients
  of a `/v1/rspamd-settings` request
- `xspct_db_lowercase_keys` (default `false`) lowercases ASCII letters in lookup addresses and
  response keys on all three lookup endpoints without changing backend attribute values
- `xspct_db_subaddress_fallback` (default `false`) lets all three lookup endpoints retry a tagged
  address without `+tag` after an exact miss and before a configured domain wildcard

### Changed
- **Breaking:** `/v1/rspamd-settings` reports failing backend queries: `503 Backend Unavailable`
  when nothing could be answered, `settings_error` in the response when only some
  queries failed. Neither is stored in the response cache. Before, the failure was dropped: the answer could be
  empty or incomplete without a hint, an empty answer was cached and `settings_error` was always
  empty. An empty `settings_error` means that no error was detected
- **Breaking:** `/v1/rspamd-settings` answers `400` for a request with more than
  `xspct_db_rspamd_max_rcpts` recipients, and for `from-mime` or `user` that are neither a string
  nor `null`
- **Breaking:** when two users share the same alias, the conflict is reported in `settings_error`
  and the alias points to the user whose primary key sorts first (before, the last user found won);
  aliases from the alias fields take precedence over the addresses that were looked up
- Alias lists in `settings_data` have no duplicates
- The independent queries of a parallel phase are all merged even when one of them fails; the first
  error is still reported, and a failed phase still stops the dependent phases that follow.
  `/v1/rspamd-settings` uses what the others found, whatever their order in the configuration
- A wildcard answer that was found while a direct query failed is not cached, so a retry
  asks the failing query again instead of looking complete. Users found by a request that is
  refused as ambiguous are not cached either
- A lookup no longer changes users held by the cache, whatever its outcome
- The OpenAPI description of `/v1/rspamd-settings` lists `400`, `503` and `504`

### Fixed
- Requests that time out continue in the background when a slot is available
- In lowercase mode, LDAP attributes a uniquely matching result to its queried address even
  when the stored address uses different casing
- The Rspamd consistency check follows Lua's `+tag` and `@domain` fallback order. It refuses
  responses that could associate a matched address with a different user than the service used

### Security
- Require patched `aiohttp`, `multidict` and optional `msgpack` versions on supported Python runtimes

## 0.9.1 — 2026-12-04

### Added
- `xspct_db_metrics_api_key`: dedicated key (string or list, for rotation) that
  authenticates `/metrics` in the API key header. Keys, Basic user names and
  passwords must be non-empty strings; invalid entries are ignored with a warning
  and never act as a credential
- The `/metrics` response carries `Cache-Control: no-store`, so a shared HTTP cache
  cannot serve a scrape to a client without credentials. A cache that already
  stored `/metrics` responses is not invalidated by the header: keep caching of
  `/metrics` disabled during the rollout and purge the cache after the last old
  instance has stopped

### Changed
- **Breaking:** `/metrics` always requires authentication, either a key from
  `xspct_db_metrics_api_key` or an HTTP Basic user from
  `xspct_db_metrics_auth.basic_auth_users`. Before, it was open unless
  `xspct_db_metrics_auth.enabled` was set. If neither is configured, every
  request is rejected with `401` and an error is logged at startup
- **Breaking:** the query API keys (`xspct_db_api_key`) no longer authenticate
  `/metrics`; the scraper needs the dedicated metrics key or Basic credentials.
  Permissive mode (`xspct_db_api_key_verify_fail: false`) never applied to
  `/metrics` and still does not

### Removed
- `xspct_db_metrics_auth.enabled` and `xspct_db_metrics_auth.api_key`. They are
  ignored with a warning when still present in the configuration

## 0.9.0 — 2026-12-03

### Added
- Prometheus metrics for backend errors (`xspct_db_backend_errors_total`, by
  backend, query and kind) and Redis errors (`xspct_db_redis_errors_total`)
- Live connection pool gauges for Redis, LDAP and MySQL
  (`xspct_db_pool_connections`, `_max` and `_free`), read at scrape time
- Domain prefilter health: `xspct_db_prefilter_domain_set_active`,
  `_domain_set_age_seconds`, `_max_age_seconds` and
  `xspct_db_prefilter_reloads_total` by source and result
- `xspct_db_build_info` and `xspct_db_start_time_seconds`
- Metrics reference with activation steps, a scrape example and PromQL examples
  in `docs/guide/metrics.md`

### Changed
- **Breaking:** the HTTP and event-loop lag metrics now carry the `xspct_db_`
  prefix: `xspct_db_http_requests_total`, `xspct_db_http_request_duration_seconds`,
  `xspct_db_http_requests_in_flight` and `xspct_db_event_loop_lag_seconds`. The
  previous names are no longer exported; update dashboards and alert rules
- **Breaking:** `xspct_db_prefilter_domain_count` is now
  `xspct_db_prefilter_domains`, because Promtool reserves the `_count` suffix for
  histograms and summaries

## 0.8.1 (2026-10-13)

### Project
- Static type checking with [pyrefly](https://pyrefly.org): configured under
  `[tool.pyrefly]` in `pyproject.toml`, with the findings that predate it
  recorded in `.pyrefly-baseline.json` so only new type errors fail the check;
  a `typecheck` CI job runs it and `pyrefly` joins the `dev` extra
- `/check-code`, `/prepare-commit` and the release checklist now include the
  pyrefly check

### Fixes
- Annotated subscript assignment of `app["bg_tasks"]` in the server startup hook
  was rejected by type checkers as invalid syntax; it is now a plain assignment

### Documentation
- README rewritten around what the service does and how its pieces fit
  together, with the project logo
- The logos and icons in `docs/_static` are licensed CC-BY-ND-4.0
  (© 2026 Heinlein Support GmbH); everything else stays EUPL-1.2

## 0.8.0 (2026-08-26)

### Performance
- Batch endpoints resolve every address in two pipelined Redis round-trips on a
  single connection instead of a pair of round-trips per address; a
  500-recipient batch drops from ~1000 round-trips to 2
- Redis now uses a `BlockingConnectionPool` so a burst waits for a free
  connection instead of erroring and tripping the cache circuit breaker
- Wildcard key derivations are compiled once at startup, the MySQL query split
  and placeholder regexes are memoised per query config, and backend dispatch
  keeps a lazy module table
- Per-request `INFO` logging demoted to `DEBUG` across the wildcard paths and
  the LDAP/MySQL backends; the MySQL line also carried queried mail addresses

### Features
- Per-span latency tracing (`xspct_db_latency`): rolling median/p90/p99 per
  span, automatic anomaly warnings, and a slow-request log line carrying the
  full per-span breakdown
- Latency percentiles and an `xspct_db_span_duration_seconds` histogram are
  exported to Prometheus, alongside new
  `xspct_db_{foreground,background}_in_flight` gauges

### Fixes
- `dependency-review` CI used nine invalid SPDX identifiers, so its copyleft
  deny list was never in effect

## 0.7.5 (2026-07-14)

### Features
- Multi-address attribution in the LDAP and MySQL backends: when a single result row
  carries the queried address of another user (e.g. a rcpt alias that shares an entry with
  the from address), that user is now mapped to the same primary key so the rules engine can
  resolve both addresses from one lookup
- Per-address L1/L2 cache lookup in `/v1/query-json` and `/v1/rspamd-settings`: cached
  addresses are served without a backend round-trip and only the misses are queried; on a
  direct miss the wildcard domain key is probed so a cached domain wildcard resolves from
  cache
- Wildcard domain query results are now written back to the cache, so repeated wildcard
  fallbacks are served from L1/L2 instead of re-querying the backend

### Changes
- Default wildcard key pattern changed from `.*@[^.]+\.(.+)` (strip one subdomain level) to
  `.*@(.+)` (use the full domain part): `user@example.com` → `@example.com`. To keep the old
  subdomain-stripping behaviour, set `wildcard_key_pattern: '.*@[^.]+\.(.+)'` per query
- `settings_data.users` in `/v1/rspamd-settings` is now keyed strictly by primary key;
  queried, rewritten, and wildcard-matched addresses appear in the `settings_data.aliases`
  reverse map pointing to that primary key

### Fixes
- `translate_entries` derives the `primary_key` from the translated key field when the raw
  primary-key attribute is absent (e.g. a `mail` → `uid` translation) and coerces the primary
  key to `str`
- Backends fall back to the query key as the primary key when the configured `primary_key`
  attribute is missing from an entry (logged as WARNING) without overwriting an
  already-resolved primary key
- `cache.set_cache` and `get_object_with_source` coerce user keys and alias values to `str`
  to avoid mixed-type cache keys

### Internal
- `cache.get_object_with_source` now returns a 3-tuple `(value, source, canonical_key)`; the
  canonical key drives per-address cache probing in the batch and rspamd handlers

### Documentation
- Wildcard default-pattern reference updated in `docs/guide/configuration.md`, `README.md`,
  and `example-config.yml`

## 0.7.4 (2026-05-13)

### Features
- Wildcard domain query fallback: when a user address is not found by the regular backend
  queries, a configurable wildcard key (e.g. `@example.com`) is looked up and the result is
  returned under the original address — enabled per query with `wildcard_domain_query: true`
- Wildcard key computation is driven by a `re.sub`-based pattern configurable per query:
  - `wildcard_key_pattern` (default `.*@[^.]+\.(.+)`) — regex applied to the address
  - `wildcard_key_replacement` (default `@\1`) — replacement string; omit for match-only mode
  - Default behaviour strips one subdomain level: `user@sub.example.com` → `@example.com`
- New stats counters `wildcard_domain_hits` and `wildcard_domain_misses` track fallback outcomes
- Enhanced L1 / Redis cache debug logging: cache hit/miss details included in DEBUG-level log lines

### Fixes
- Reject level computation in `_compute_rcpt_settings`: use `min()` across all translated
  recipient reject scores instead of requiring all values to be identical — ensures the most
  restrictive score is applied when recipients have different reject levels
- `reject_level` entry now included in `settings_data.profile.applied_rules` when a reject
  score is set
- Improved error handling for missing `prometheus-client`; response logging enhanced with
  status code and `Content-Type` in DEBUG output

### Documentation
- New **Wildcard Domain Query** section in `docs/guide/configuration.md` with quick example,
  key computation reference, stats counters, and full LDAP example
- README: new Wildcard Domain Query paragraph with link to configuration reference
- Installation instructions updated throughout to use GitHub source URL
- Project layout and API endpoint descriptions updated in reference docs

## 0.7.3 (2026-05-08)

### Features
- Prometheus metrics integration via `prometheus_client` (optional extra `[metrics]`):
  - New package `xspct_db/metrics/` with `setup_metrics(app)` entry point
  - HTTP middleware records `http_requests_total{method,route,status}`, `http_request_duration_seconds{method,route}`, and `http_requests_in_flight`
  - Background task measures `event_loop_lag_seconds` with WARNING log above 100 ms threshold
  - `/metrics` handler with per-app TTL cache (`xspct_db_metrics_cache_ttl`, default 5 s) and optional auth
  - Custom `_StatsCollector` bridges existing `stats.stats` counters into the Prometheus registry on every scrape (zero-overhead when not enabled)
  - `ProcessCollector` and `PlatformCollector` included by default (process CPU, memory, open FDs)
  - Enabled via `xspct_db_metrics_enabled: true`; without the extra the service starts normally with metrics disabled
- Old hand-rolled `/metrics` endpoint (`MetricsView`, `_prometheus_lines()`) removed; route is now registered by `setup_metrics()`
- Periodic `log_stats_periodically` background task removed from startup/shutdown; Prometheus scrape replaces it

### Fix
- `_detect_response_format()`: skip msgpack MIME types in the `Accept` header when the `msgpack` library is not installed instead of returning `"msgpack"` unconditionally — prevents 406 responses from clients (e.g. rspamd) that advertise msgpack support but can fall back to JSON
- `_log_response()`: now includes response headers in the DEBUG log line
- `_rs_task()`: rspamd-settings response DEBUG log now includes HTTP status code and `Content-Type`

### Configuration
- New top-level config keys:
  - `xspct_db_metrics_enabled: false` — enable the Prometheus `/metrics` endpoint
  - `xspct_db_metrics_cache_ttl: 5` — TTL in seconds for the cached `generate_latest()` output

### Project
- New optional dependency extra: `metrics = ["prometheus-client>=0.19"]`
- `all` extra extended with `prometheus-client>=0.19`
- Startup WARNING when `msgpack` library is not installed
- New test package `tests/metrics/` (middleware, loop-lag, handler, integration)

## 0.7.2 (2026-05-08)

### Features
- Dynamic Rspamd settings rules engine in `POST /v1/rspamd-settings`:
  - Data-driven rule evaluation replaces hardcoded static settings
  - Per-recipient attribute conditions (`truthy`, `falsy`, `eq`, `ne`, `present`, `absent`) with per-rule aggregation (`all` = AND, `any` = OR)
  - Built-in default rule: `disable_greylisting` — disables greylisting symbols and sets `actions.greylist: null` when all recipients have `greylisting=FALSE`
  - Override default rules entirely via `xspct_db_rspamd_rules` in config (YAML list of rule dicts)
  - Single-recipient fast path: skips list allocation and `all()`/`any()` aggregation
  - Handles LDAP string booleans (`"TRUE"` / `"FALSE"`) and single-element lists returned by all backends
  - SA → Rspamd reject-score translation via `xspct_db_reject_level_map`; `actions.reject` is only set when **all** recipients have a mapped `reject_level` and the result differs from `xspct_db_reject_level_default`
- `settings_data` extended with a `profile` section when at least one user was found:
  - `settings_data.profile.applied_rules` — list of rule names that fired for this request
- `RspamdSettingsResponse` schema extended:
  - `subject: str | None` — Rspamd subject rewrite field
  - `symbols: list[str] | dict[str, float]` — supports scored symbol map alongside plain list
  - `actions: dict[str, float | str]` — widened to allow `"null"` string value for greylist passthrough

### Configuration
- New top-level config keys (with defaults):
  - `xspct_db_reject_level_map: {"5": 13, "6": 15, "6.31": 17}`
  - `xspct_db_reject_level_default: 15`
  - `xspct_db_rspamd_rules: null` (use built-in default when null)

### Project
- Dependency SBOM (`bom.json`) generated via `cyclonedx-bom` (CycloneDX JSON) and committed alongside each release
- New hatch scripts: `hatch run sbom-deps` / `hatch run sbom`
- New dev dependencies: `reuse>=4.0`, `cyclonedx-bom>=5.0`
- `/generate-sbom` VS Code Copilot slash command added

### Debug
- Removed noisy per-merge `DEBUG merge_userdata` log line from `backends/base.py`
- Added `DEBUG` log of the computed Rspamd settings response before serialisation in `_rs_task()`


## 0.7.1 (2026-05-07)

### Features
- Address prefilter: reject addresses before any cache or backend lookup
  - Domain whitelist (`xspct_db_prefilter_domains`): frozenset built from inline list, file, and/or Redis SET; background watchers reload on file mtime change and Redis pub/sub signal
  - Pattern filter (`xspct_db_prefilter_patterns`): per-address regex matching (Python `re.search`)
  - Master switch `xspct_db_prefilter.enabled`; each sub-filter has its own `enabled` flag
  - Last-known-good state machine: failed reloads keep the previous valid set; `min_domains` guard; `max_age` TTL with bypass on expiry
  - Filtered requests return `200 {"users": {}}` without hitting any backend

### Stats / Metrics
- New stats counters: `prefilter_domain_count` (gauge), `prefilter_domain_hits`, `prefilter_domain_misses`, `prefilter_pattern_hits`, `prefilter_pattern_misses`
- Periodic log emits `STATS prefilter_domains` and `STATS prefilter_patterns` lines with hit rate
- All five metrics exposed on `/metrics` as Prometheus counters/gauge

### Renamed
- `settings_extra_data` → `settings_data` in `RspamdSettingsResponse` schema and all related code

## 0.7.0 (2026-05-06)

### Security
- Clamp client-controlled per-request timeout header to a configurable maximum (`xspct_db_request_timeout_header_max`, default 120 s); values ≤ 0 are rejected with a warning
- Added configurable limit for batch user lookups (`xspct_db_query_json_max_users`, default 500); exceeding it returns `400 Bad Request`
- Log a `WARNING` at startup when API key verification is disabled (`xspct_db_api_key_verify_fail: false`)
- Explicit configurable request body size limit (`xspct_db_client_max_size`, default 1 MiB)

### Performance
- Stats background task reference stored on the app object; properly cancelled on shutdown
- `msgpack` imported once at module level instead of on every request
- `POST /v1/query-json` response cache key uses a sorted tuple instead of `frozenset`
- Periodic proactive Redis health-check PING resets the circuit-breaker on recovery without waiting for a real query
- Prometheus `/metrics` output cached with a 5 s TTL to avoid rebuilding the payload on every scrape

## 0.6.0 (2026-04-27)

- Updated copyright year to 2026
- Added Redis cache tests using `fakeredis`
- Added LDAP backend tests using mocked `bonsai`
- Created SPDX `LICENSES/` folder with canonical EUPL-1.2 text and `LICENSE` symlink
- Added Sphinx documentation

## Earlier releases

See the repository history for changes prior to 0.6.0.
