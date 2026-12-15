# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Configuration loading, validation, and default values."""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, NoReturn

import yaml

from xspct_db import auth

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default configuration
# ---------------------------------------------------------------------------

DEFAULTS: dict[str, Any] = {
    "xspct_db_listen_address": ["127.0.0.1", "::1"],
    "xspct_db_listen_port": "11350",
    "xspct_db_listen_backlog": 256,
    # 10:DEBUG, 20:INFO, 30:WARNING, 40:ERROR, 50:CRITICAL
    "xspct_db_log_level": 30,
    "xspct_db_log_prefix": "Xspct_DB",
    "xspct_db_api_header": "X-Api-Key",
    "xspct_db_api_key": "changeme",
    "xspct_db_api_key_verify_fail": True,
    "xspct_db_client_max_size": 1048576,  # 1 MiB
    # Maximum length in characters of every input value (0 = unlimited). Per-field limits in
    # xspct_db_input_max_lengths override it; see routes.INPUT_FIELD_DEFAULTS for the built-in
    # per-field values, which never exceed the global limit.
    "xspct_db_input_max_length": 320,
    "xspct_db_input_max_lengths": {},
    "xspct_db_rspamd_header": "X-Rspamd-ID",
    "xspct_db_request_timeout": 0,
    "xspct_db_request_timeout_header": "",
    "xspct_db_request_timeout_header_max": 120,
    "xspct_db_query_json_max_users": 500,
    "xspct_db_rspamd_max_rcpts": 500,
    # False: lookup addresses and response keys keep their case.  True: all lookup endpoints lowercase
    # the addresses and the keys of the answer (ASCII letters, like Lua's lower()).
    "xspct_db_lowercase_keys": False,
    # True: after an exact miss, retry an address without its +tag before the domain wildcard.
    "xspct_db_subaddress_fallback": False,
    "xspct_db_foreground_slots": 30,
    "xspct_db_background_slots": 5,
    "xspct_db_stats_enabled": True,
    "xspct_db_stats_interval": 60,
    "xspct_db_stats_sample_interval": 10,
    "xspct_db_metrics_enabled": False,
    # Latency tracing: rolling per-span median/p90/p99 + anomaly logging.
    # See xspct_db.latency for the full semantics of each key.
    "xspct_db_latency": {
        "enabled": True,
        "window": 2048,
        "min_samples": 50,
        "anomaly_factor": 4.0,
        "anomaly_floor": 0.05,
        "baseline_interval": 5.0,
        "log_interval": 10.0,
        "slow_request_factor": 4.0,
        "slow_request_floor": 0.1,
    },
    "xspct_db_metrics_cache_ttl": 5,
    # /metrics always requires authentication: a dedicated key (sent in the API
    # key header) or an HTTP Basic user.  Without either, every scrape is rejected.
    "xspct_db_metrics_api_key": [],
    "xspct_db_metrics_auth": {
        "basic_auth_users": {},
    },
    "xspct_db_tls": {
        "tls_enabled": False,
        "tls_cert": "",
        "tls_key": "",
    },
    "xspct_db_key_translation": {},
    "xspct_db_value_split": {},
    "xspct_db_queries": {},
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
        # Seconds a lookup waits for a free pooled connection before erroring.
        "pool_timeout": 2,
        "max_errors": 2,
    },
    "xspct_db_yaml_data": {},
    "xspct_db_rspamd_alias_fields": ["aliases"],
    # Rspamd settings computation
    # SpamAssassin score → Rspamd reject score translation table.
    # Keys are SA score strings; values are integer Rspamd scores.
    # actions["reject"] is only set when ALL rcpts have a mapped reject_level AND
    # the computed minimum differs from xspct_db_reject_level_default.
    # Rcpts without reject_level (or with an unmapped value) suppress the action entirely.
    "xspct_db_reject_level_map": {"5": 13, "6": 15, "6.31": 17},
    # Default (fallback) Rspamd reject score used as reference value.
    # actions["reject"] is omitted when the computed minimum equals this value.
    "xspct_db_reject_level_default": 15,
    # Rules that control which Rspamd symbols/groups are disabled/enabled based
    # on user attributes.  Override to replace the built-in defaults entirely.
    # See routes._DEFAULT_RSPAMD_RULES for the schema.
    "xspct_db_rspamd_rules": None,
    # Address rewrite rules applied to every query address before the prefilter.
    # Each rule is a dict with 'pattern' (regex) and 'replacement' (re.sub string).
    # Rules are evaluated in order; the first rule that changes the address wins.
    # See xspct_db.rewrite for details.
    "xspct_db_rewrite_rules": None,
    "xspct_db_local_cache": {
        "enabled": True,
        "expire": 20,
        "expire_negative": 20,
        "max_entries": 10000,
    },
    "xspct_db_response_cache": {
        "enabled": True,
        "expire": 10,
        "max_entries": 5000,
        "rspamd_key_fields": ["from", "from-mime", "user", "rcpts", "mta-name", "settings-name", "settings-id"],
    },
}

# Keys whose sub-dicts are deep-merged instead of replaced wholesale.
_DEEP_MERGE_KEYS = (
    "xspct_db_redis_cache",
    "xspct_db_tls",
    "xspct_db_metrics_auth",
    "xspct_db_latency",
    "xspct_db_local_cache",
    "xspct_db_response_cache",
    "xspct_db_input_max_lengths",
)


def _normalise_metrics_credentials(cfg: dict[str, Any]) -> None:
    """Keep only usable /metrics credentials and warn about ignored entries.

    Values are never logged, so a malformed secret does not end up in the log.
    """
    if not isinstance(cfg["xspct_db_metrics_auth"], dict):  # e.g. set through a top-level !!omap
        cfg["xspct_db_metrics_auth"] = dict(DEFAULTS["xspct_db_metrics_auth"])

    raw_keys = cfg["xspct_db_metrics_api_key"]
    keys = auth.metrics_api_keys(cfg)
    expected = len(raw_keys) if isinstance(raw_keys, list) else 0 if raw_keys in (None, "") else 1
    if len(keys) != expected or (expected and not isinstance(raw_keys, (str, list))):
        logger.warning(
            "xspct_db_metrics_api_key: only non-empty strings are accepted (quote numeric keys); other entries are ignored"
        )
    cfg["xspct_db_metrics_api_key"] = keys

    raw_users = cfg["xspct_db_metrics_auth"].get("basic_auth_users")
    users = auth.metrics_basic_users(cfg)
    if raw_users not in (None, {}) and (not isinstance(raw_users, dict) or len(users) != len(raw_users)):
        logger.warning(
            "xspct_db_metrics_auth.basic_auth_users: expected a mapping of non-empty string user names to "
            "non-empty string passwords (quote numbers); other entries are ignored"
        )
    cfg["xspct_db_metrics_auth"]["basic_auth_users"] = users


def _derive_types_enabled(cfg: dict[str, Any]) -> None:
    """Enable every backend type that a configured query uses.

    The LDAP and MySQL pools, their statistics and the pool metrics depend on
    ``xspct_db_types_enabled``.  Deriving the entries from ``db_type`` means a
    configuration needs no second switch; an explicit entry, including ``false``,
    stays as configured.
    """
    explicit = cfg.get("xspct_db_types_enabled")
    if explicit is not None and not isinstance(explicit, dict):
        logger.warning("xspct_db_types_enabled must be a mapping of backend type to true/false; the setting is ignored")
        explicit = None
    types: dict[str, Any] = dict(explicit or {})
    queries = cfg.get("xspct_db_queries")
    for query in queries.values() if isinstance(queries, dict) else ():
        db_type = query.get("db_type") if isinstance(query, dict) else None
        if isinstance(db_type, str):
            types.setdefault(db_type, True)
    cfg["xspct_db_types_enabled"] = types


def _fail(message: str) -> NoReturn:
    print(f"Invalid configuration: {message}", file=sys.stderr)
    sys.exit(1)


def _is_number(value: Any) -> bool:
    """Accept numbers and numeric strings (consumers coerce with int()/float())."""
    if isinstance(value, bool) or value is None:
        return False
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return True


def _validate(extra: Any) -> None:
    """Abort with a clear message when *extra* has the wrong shape or value types."""
    if not isinstance(extra, dict):
        _fail("the top level must be a mapping of settings")
    for key in _DEEP_MERGE_KEYS:
        if key != "xspct_db_metrics_auth" and key in extra and not isinstance(extra[key], dict):
            _fail(f"{key} must be a mapping")
    for key, default in DEFAULTS.items():
        if key not in extra or isinstance(default, (bool, dict)):
            continue
        value = extra[key]
        if _is_number(default) and not _is_number(value):
            _fail(f"{key} must be a number")
    api_key = extra.get("xspct_db_api_key")
    if api_key is not None and not (
        isinstance(api_key, str) or (isinstance(api_key, list) and all(isinstance(k, str) for k in api_key))
    ):
        _fail("xspct_db_api_key must be a string or a list of strings")
    lengths = list(extra.get("xspct_db_input_max_lengths", {}).values())
    lengths.append(extra.get("xspct_db_input_max_length", 0))
    if not all(_is_number(v) and float(v) >= 0 for v in lengths):
        _fail("xspct_db_input_max_length(s) must contain non-negative numbers")


def load(config_path: str) -> dict[str, Any]:
    """Load configuration from *config_path* and merge it over the defaults.

    Raises ``SystemExit`` on unrecoverable errors (missing file, YAML parse
    errors) so the process exits cleanly without a traceback.
    """
    cfg: dict[str, Any] = dict(DEFAULTS)
    # Deep-copy the nested dicts so mutations don't bleed between calls.
    for key in _DEEP_MERGE_KEYS:
        cfg[key] = dict(DEFAULTS[key])

    if not os.path.isfile(config_path):
        print(f"Config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    try:
        with open(config_path) as fh:
            extra: dict[str, Any] = yaml.safe_load(fh) or {}
    except PermissionError as exc:
        logger.exception("PermissionError reading config: %s", exc)
        sys.exit(1)
    except yaml.YAMLError as exc:
        logger.exception("YAML parse error in config: %s", exc)
        sys.exit(1)

    if isinstance(extra, list) and all(isinstance(i, tuple) and len(i) == 2 for i in extra):
        extra = dict(extra)  # top-level !!omap
    _validate(extra)

    # A missing or malformed auth block must not stop the service; /metrics then stays
    # closed. Other blocks (e.g. xspct_db_tls) keep failing loudly on malformed values.
    if isinstance(extra, dict) and not isinstance(extra.get("xspct_db_metrics_auth", {}), dict):
        if extra["xspct_db_metrics_auth"] is not None:
            logger.warning("xspct_db_metrics_auth must be a mapping; the setting is ignored")
        del extra["xspct_db_metrics_auth"]

    for key in _DEEP_MERGE_KEYS:
        if key in extra:
            merged = dict(cfg[key])
            merged.update(extra.pop(key))
            cfg[key] = merged

    cfg.update(extra)

    # Normalise api key to a list for uniform iteration in auth checks.
    if isinstance(cfg["xspct_db_api_key"], str):
        cfg["xspct_db_api_key"] = [cfg["xspct_db_api_key"]]

    _normalise_metrics_credentials(cfg)
    _derive_types_enabled(cfg)

    for legacy in ("enabled", "api_key"):
        if legacy in cfg["xspct_db_metrics_auth"]:
            del cfg["xspct_db_metrics_auth"][legacy]
            logger.warning(
                "xspct_db_metrics_auth.%s is no longer supported and is ignored: /metrics always requires "
                "xspct_db_metrics_api_key or xspct_db_metrics_auth.basic_auth_users",
                legacy,
            )

    return cfg
