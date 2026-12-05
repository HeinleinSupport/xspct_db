# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Async MySQL backend using aiomysql with connection pooling.

aiomysql is an optional dependency – import errors are caught at query time.
"""

from __future__ import annotations

import asyncio
import logging
import re
import timeit
from typing import Any

from xspct_db import latency, stats
from xspct_db.backends.base import (
    apply_folded_matches,
    collect_folded_matches,
    index_folded_inputs,
    match_attributed_user,
    merge_userdata,
    split_values_into_list,
    translate_entries,
)
from xspct_db.metrics.registry import count_backend_error
from xspct_db.utils import timer

logger = logging.getLogger(__name__)


def _failure_kind(exc: Exception, default: str) -> str:
    timeout_errors = (TimeoutError, asyncio.TimeoutError)
    if isinstance(exc, timeout_errors) or isinstance(exc.__cause__, timeout_errors):
        return "timeout"
    if default == "query":
        from pymysql.constants import CR
        from pymysql.err import OperationalError

        if isinstance(exc, OperationalError) and exc.args and exc.args[0] in (CR.CR_SERVER_GONE_ERROR, CR.CR_SERVER_LOST):
            return "connection"
    return default


_pools: dict[str, Any] = {}


async def create_pools(cfg: dict[str, Any]) -> None:
    """Create one aiomysql connection pool per configured mysql query."""
    try:
        import aiomysql
    except ImportError:
        logger.error("aiomysql is not installed; MySQL backend is unavailable")
        for qk, qv in cfg.get("xspct_db_queries", {}).items():
            if qv.get("db_type") == "mysql":
                count_backend_error(cfg, "mysql", qk, "pool_init")
        return

    for qk, qv in cfg.get("xspct_db_queries", {}).items():
        if qv.get("db_type") != "mysql":
            continue
        try:
            minconn = int(qv.get("pool_minconn", cfg.get("xspct_db_mysql_pool_minconn", 1)))
            maxconn = int(qv.get("pool_maxconn", cfg.get("xspct_db_mysql_pool_maxconn", 20)))
            _pools[qk] = await aiomysql.create_pool(
                host=qv["server"],
                port=qv["port"],
                user=qv["user"],
                password=qv["password"],
                db=qv["database"],
                minsize=minconn,
                maxsize=maxconn,
                autocommit=True,
            )
            logger.info("MySQL pool created for %s: minconn=%d maxconn=%d", qk, minconn, maxconn)
        except Exception as exc:
            count_backend_error(cfg, "mysql", qk, "pool_init")
            logger.exception("Failed to create MySQL pool for %s: %s", qk, exc)


async def close_pools() -> None:
    for qk, pool in _pools.items():
        pool.close()
        await pool.wait_closed()
        logger.info("MySQL pool closed for %s", qk)
    _pools.clear()


# Cache key used to memoise the parsed query on the query_config dict itself.
_PARSED_KEY = "_xspct_parsed_sql"


def _parsed_query(query_config: dict[str, Any]) -> tuple[str, str | None, dict[str, Any]]:
    """Return the memoised ``(select_part, where_template, placeholder_regexes)``.

    Splitting the configured SQL at ``WHERE`` and compiling the per-placeholder
    quoting regex only depends on static configuration, so both are computed
    once per query config instead of once per request.
    """
    parsed = query_config.get(_PARSED_KEY)
    if parsed is not None:
        return parsed

    sql = query_config["query"]
    where_match = re.search(r"\bWHERE\b", sql, re.IGNORECASE)
    select_part = sql[: where_match.start()].rstrip() if where_match else sql
    where_tmpl: str | None = sql[where_match.end() :].strip() if where_match else None

    placeholder_res: dict[str, Any] = {}
    replace_cfg = query_config.get("query_replace")
    if isinstance(replace_cfg, dict):
        for ph in replace_cfg:
            # Match optional SQL quoting: ["'](prefix)placeholder(suffix)["']
            placeholder_res[ph] = re.compile(r'(["\'])(.*?)' + re.escape(ph) + r"(.*?)\1")

    parsed = (select_part, where_tmpl, placeholder_res)
    query_config[_PARSED_KEY] = parsed
    return parsed


def _build_sql_fragment(
    s: str,
    template: str,
    u: dict[str, Any],
    query_config: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[str, list[Any]]:
    """Apply ``query_replace`` substitution to *template* for user *u*.

    Returns ``(sql_fragment_with_%s_placeholders, params_list)``.
    """
    sql = template
    params: list[Any] = []
    if not isinstance(query_config.get("query_replace"), dict):
        return sql, params

    placeholder_res = _parsed_query(query_config)[2]
    active = {ph: field for ph, field in query_config["query_replace"].items() if field in u and ph in sql}
    for placeholder in sorted(active, key=lambda ph: sql.index(ph)):
        field = active[placeholder]
        vals = split_values_into_list(s, u[field], cfg=cfg)
        val = vals[0]
        pat = placeholder_res[placeholder]
        new_params: list[str] = []

        def _replacer(m: re.Match, _val: str = val, _np: list = new_params) -> str:
            _np.append(f"{m.group(2)}{_val}{m.group(3)}")
            return "%s"

        new_sql, n = pat.subn(_replacer, sql)
        if n:
            sql = new_sql
            params.extend(new_params)
        else:
            # No surrounding quotes — bare placeholder
            occurrences = sql.count(placeholder)
            sql = sql.replace(placeholder, "%s")
            params.extend([val] * occurrences)

    return sql, params


async def query(
    s: str,
    query_name: str,
    users: list[dict[str, Any]],
    userdata: dict[str, Any],
    user_to_pkey: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], str | bool]:
    """Execute a single batched SQL for all users and merge results into *userdata*.

    All users are combined into one query using OR-joined WHERE fragments,
    reducing round-trips to one per backend call regardless of user count.
    """
    queries = cfg.get("xspct_db_queries", {})
    try:
        import aiomysql
    except ImportError:
        if queries.get(query_name, {}).get("db_type") == "mysql":
            count_backend_error(cfg, "mysql", query_name, "connection")
        return userdata, user_to_pkey, "500 aiomysql not installed"

    error: str | bool = False

    if query_name not in queries or queries[query_name].get("db_type") != "mysql":
        logger.error("%s (%s) - (%s) - invalid or missing query config", s, timer(), query_name)
        return userdata, user_to_pkey, "500 invalid query config"

    if query_name not in _pools:
        count_backend_error(cfg, "mysql", query_name, "connection")
        logger.error("%s (%s) - (%s) - no MySQL pool available", s, timer(), query_name)
        return userdata, user_to_pkey, "500 MySQL pool not initialised"

    query_config = queries[query_name]
    logger.debug("%s (%s) - (%s) - query users: %s", s, timer(), query_name, users)

    # Split SQL at WHERE so each user's WHERE fragment can be built separately
    # and all fragments combined with OR into a single batched query.  The split
    # is memoised per query config — it never varies between requests.
    select_part, where_tmpl, _ = _parsed_query(query_config)

    # Phase 1: resolve each user (use_result + u-dict rebuild) and build
    # the per-user WHERE fragment with positional %s params.
    user_frags: list[dict[str, Any]] = []
    for u in users:
        orig_username = u["username"]
        query_values: Any = orig_username
        force_prim_key: Any = False

        if query_config.get("use_result") and query_values in user_to_pkey:
            pkey = user_to_pkey[query_values]
            if pkey in userdata["users"]:
                attr = query_config.get("result_object_attr", "")
                if attr in userdata["users"][pkey]:
                    force_prim_key = pkey
                    query_values = userdata["users"][pkey][attr]
                    logger.debug(
                        "%s (%s) - (%s) - use_result matched: pkey=%s attr=%s query_values=%s",
                        s,
                        timer(),
                        query_name,
                        pkey,
                        attr,
                        query_values,
                    )
                else:
                    logger.debug("%s (%s) - (%s) - use_result not matched", s, timer(), query_name)
            else:
                logger.debug("%s (%s) - (%s) - use_result not matched", s, timer(), query_name)
        elif query_config.get("use_result"):
            logger.debug("%s (%s) - (%s) - use_result not matched", s, timer(), query_name)

        logger.debug("%s (%s) - (%s) - new query key %s (%s)", s, timer(), query_name, query_values, type(query_values))

        # Rebuild u if use_result resolved a different value.
        if force_prim_key is not False:
            resolved = query_values[0] if isinstance(query_values, list) else str(query_values)
            u = dict(u)
            u["username"] = resolved
            u["address"] = resolved
            parts = resolved.split("@", 1)
            u["userpart"] = parts[0]
            u["domain"] = parts[1] if len(parts) > 1 else u.get("domain", "")

        if where_tmpl is not None:
            frag_sql, frag_params = _build_sql_fragment(s, where_tmpl, u, query_config, cfg)
        else:
            frag_sql, frag_params = "", []

        user_frags.append(
            {
                "orig_username": orig_username,
                "effective_username": u["username"],
                "force_prim_key": force_prim_key,
                "frag_sql": frag_sql,
                "frag_params": frag_params,
            }
        )

    if not user_frags:
        return userdata, user_to_pkey, error

    # Phase 2: combine all per-user WHERE fragments into a single batched SQL.
    if where_tmpl is not None:
        combined_where = " OR ".join(f"({uf['frag_sql']})" for uf in user_frags)
        combined_sql = f"{select_part} WHERE {combined_where}"
        combined_params: list[Any] = [p for uf in user_frags for p in uf["frag_params"]]
    else:
        combined_sql = select_part
        combined_params = []

    # Logged at DEBUG: the parameters carry the queried mail addresses, which
    # should not land in a production log at INFO level.
    logger.debug("%s (%s) - (%s) - searching for: %s\n params: %s", s, timer(), query_name, combined_sql, combined_params)

    # Phase 3: execute the combined query once.
    try:
        t_pool = timeit.default_timer()
        async with _pools[query_name].acquire() as conn:
            # Time spent waiting for a pooled connection — the first thing to
            # rise when maxsize is too low for the offered load.
            latency.record("mysql.pool_acquire", timeit.default_timer() - t_pool)
            t0 = timeit.default_timer()
            try:
                async with conn.cursor(aiomysql.DictCursor) as cur:
                    await cur.execute(combined_sql, combined_params)
                    search = await cur.fetchall()
                    logger.debug("%s (%s) - (%s) - cursor descr: %s", s, timer(), query_name, cur.description)
                    logger.debug("%s (%s) - (%s) - mysql raw results: %s", s, timer(), query_name, search)
            except aiomysql.Error as exc:
                count_backend_error(cfg, "mysql", query_name, _failure_kind(exc, "query"))
                logger.exception("%s (%s) - (%s) - aiomysql.Error: %s", s, timer(), query_name, exc)
                return userdata, user_to_pkey, "500 MySQL query error"

            elapsed = timeit.default_timer() - t0
            stats.update_query_stats(query_name, elapsed)
            latency.record("mysql.query", elapsed)
            logger.debug("%s (%s) - (%s) - mysql query took %.5fs", s, timer(), query_name, elapsed)

    except Exception as exc:
        count_backend_error(cfg, "mysql", query_name, _failure_kind(exc, "connection"))
        logger.exception("%s (%s) - (%s) - pool error: %s", s, timer(), query_name, exc)
        return userdata, user_to_pkey, "500 MySQL connection error"

    # Phase 4: attribute result rows to input users and merge into userdata.
    # A result row is attributed to the first user whose effective_username
    # appears anywhere in the row's values (handles alias columns containing
    # the input address), with a fallback to a direct primary-key field match.
    pkey_field = query_config.get("primary_key", "mail")
    effective_to_user: dict[str, tuple[str, Any]] = {
        uf["effective_username"]: (uf["orig_username"], uf["force_prim_key"]) for uf in user_frags
    }
    frag_param_to_user: dict[str, tuple[str, Any]] = {}
    for uf in user_frags:
        owner = (uf["orig_username"], uf["force_prim_key"])
        for param in uf["frag_params"]:
            frag_param_to_user.setdefault(str(param), owner)
    folded_inputs = index_folded_inputs(user_frags, "frag_params")
    folded_matches: dict[str, set[str]] = {}

    for entry in search:
        row_values = frozenset(str(v) for v in entry.values() if v is not None)
        orig_username_r, fpk = match_attributed_user(
            row_values,
            effective_to_user,
            str(entry.get(pkey_field, "")),
            frag_param_to_user,
        )

        pk, entries = translate_entries(s, query_config, entry, cfg, fpk)
        pk_is_fallback = False
        if pk is None and orig_username_r is not None:
            logger.warning(
                "%s (%s) - (%s) - primary_key attr %r missing from entry; falling back to query key %r",
                s,
                timer(),
                query_name,
                pkey_field,
                orig_username_r,
            )
            pk = orig_username_r
            pk_is_fallback = True
        if orig_username_r is not None:
            if pk_is_fallback:
                user_to_pkey.setdefault(orig_username_r, pk)
            else:
                user_to_pkey[orig_username_r] = pk
        userdata = merge_userdata(s, pk, entries, userdata)

        # Multi-address attribution: when this result row contains the queried
        # address of another user (e.g. a rcpt that appears in an alias column
        # of the same row as the from address), map that user to the same primary
        # key and store the entry under their original username so it shows up in
        # responses keyed by that address.
        for uf in user_frags:
            if uf["orig_username"] not in user_to_pkey:
                if uf["effective_username"] in row_values or any(str(p) in row_values for p in uf["frag_params"]):
                    user_to_pkey[uf["orig_username"]] = pk
        collect_folded_matches(folded_matches, folded_inputs, row_values, pk)

    for username in apply_folded_matches(folded_matches, user_to_pkey, userdata):
        count_backend_error(cfg, "mysql", query_name, "query")
        logger.error("%s (%s) - (%s) - several rows match %r in another case", s, timer(), query_name, username)
        error = "500 ambiguous MySQL result"
    return userdata, user_to_pkey, error
