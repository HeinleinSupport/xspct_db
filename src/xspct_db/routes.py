# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""aiohttp route handlers – OpenAPI-documented via aiohttp-pydantic."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import unquote

from aiohttp import web
from aiohttp_pydantic import PydanticView
from aiohttp_pydantic.oas.typing import r200, r400, r401, r500, r503, r504
from pydantic import ValidationError

from xspct_db import cache, latency, prefilter, rewrite, stats
from xspct_db.auth import verify_api_key
from xspct_db.schemas import (
    ErrorResponse,
    QueryJsonRequest,
    QueryResponse,
    RspamdSettingsRequest,
    RspamdSettingsResponse,
)
from xspct_db.utils import add_rspamd_id, ascii_lower, generate_session_id, timer

logger = logging.getLogger(__name__)


def _fold(value: Any) -> str:
    return ascii_lower(str(value))


def _lookup_address(address: str, cfg: dict[str, Any]) -> str:
    return ascii_lower(address) if cfg.get("xspct_db_lowercase_keys", False) else address


def _lookup_modes(cfg: dict[str, Any]) -> tuple[bool, bool]:
    return bool(cfg.get("xspct_db_lowercase_keys", False)), bool(cfg.get("xspct_db_subaddress_fallback", False))


def _subaddress_base(address: str) -> str | None:
    local, at, domain = address.partition("@")
    base, plus, _tag = local.partition("+")
    return base + at + domain if base and plus and at and domain else None


def _exported_owners(address: str, users: dict[str, Any], aliases: dict[str, str]) -> set[str]:
    """Return the possible owners under Lua's exact, caseless, then domain lookup order."""
    lower = ascii_lower(address)
    keys = tuple(dict.fromkeys(k for k in (address, lower, _subaddress_base(lower)) if k))
    for key in keys:
        if key in users:
            return {key}
        if aliases.get(key) in users:
            return {aliases[key]}
    for key in keys:
        folded = ascii_lower(key)
        matches = {pkey for pkey in users if ascii_lower(pkey) == folded}
        if matches:
            return matches
        matches = {pkey for alias, pkey in aliases.items() if ascii_lower(alias) == folded and pkey in users}
        if matches:
            return matches
    for key in keys:
        _, at, domain = key.partition("@")
        if at and domain and aliases.get("@" + domain) in users:
            return {aliases["@" + domain]}
    return set()


def _identities_ambiguous(
    users: dict[str, Any],
    settings_data: dict[str, Any],
    user_to_pkey: dict[str, Any],
    addresses: list[str],
    *,
    lowercase: bool = True,
) -> bool:
    """Check that Lua resolves each address matched by the service to the same user."""
    export_key = _fold if lowercase else str
    if lowercase and len({_fold(key) for key in users}) != len(users):
        return True
    exported_users = settings_data.get("users", {})
    exported_aliases = settings_data.get("aliases", {})
    for address in addresses:
        mapped = user_to_pkey.get(address)
        if mapped is None or export_key(mapped) not in exported_users:
            continue
        owners = _exported_owners(address, exported_users, exported_aliases)
        if owners and owners != {export_key(mapped)}:
            return True
    return False


def _build_settings_data(
    userdata: dict[str, Any],
    cfg: dict[str, Any],
    user_to_pkey: dict[str, Any] | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Build the structured ``settings_data`` block.

    Returns ``{"users": {...}, "aliases": {...}}`` where ``aliases`` is a
    reverse map of alias-value → primary-key, built from the fields named in
    ``xspct_db_rspamd_alias_fields`` and from *user_to_pkey* (query-address →
    primary-key mappings that may not be present in the alias fields themselves,
    e.g. wildcard-matched or directly-queried alias addresses).
    Returns ``{}`` when no users were found.

    The keys keep their case.  With ``xspct_db_lowercase_keys`` they are lowercase (ASCII letters),
    as the consumer asks with lowercase addresses.  Two keys that differ in case only would then silently
    become one: the entry that sorts first is kept and the collision is appended to *errors*, so the
    answer is reported as incomplete instead of exposing an arbitrary one of them.
    """
    if not userdata.get("users"):
        return {}
    errors = errors if errors is not None else []
    fold = _fold if cfg.get("xspct_db_lowercase_keys", False) else str
    alias_fields: list[str] = cfg.get("xspct_db_rspamd_alias_fields", ["aliases"])
    # Several queries may deliver the same alias; the cached entries stay as they are.
    users: dict[str, Any] = {}
    for pkey in sorted(userdata["users"], key=str):
        key = fold(pkey)
        if key in users:
            logger.warning("rspamd settings: users %r and %r differ in case only; the first is kept", key, pkey)
            errors.append("settings_data user keys collide when lowercased")
            continue
        entry = dict(userdata["users"][pkey])
        for field in alias_fields:
            values = entry.get(field)
            if isinstance(values, list):
                entry[field] = list(dict.fromkeys(values))
        users[key] = entry

    aliases: dict[str, str] = {}
    collided = False

    def _alias(key: str, target: str) -> None:
        nonlocal collided
        if aliases.setdefault(key, target) != target and not collided:
            collided = True
            errors.append("settings_data aliases are ambiguous: two users share an alias")

    for pkey, udata in users.items():
        for field in alias_fields:
            for val in udata.get(field, []):
                if fold(val) != pkey:
                    _alias(fold(val), pkey)
    # Also add query-address → primary-key mappings so the consumer can resolve
    # any queried address (e.g. an alias address or wildcard-matched address) back
    # to the primary-key entry in settings_data.users.
    if user_to_pkey:
        for query_addr, pkey in user_to_pkey.items():
            if fold(pkey) in users and fold(query_addr) != fold(pkey):
                _alias(fold(query_addr), fold(pkey))
    return {"users": users, "aliases": aliases}


_MSGPACK_MIMES = frozenset({"application/msgpack", "application/x-msgpack"})
_PARSE_FAILED = object()

try:
    import msgpack as _msgpack  # type: ignore[import-untyped]
except ImportError:
    _msgpack = None  # type: ignore[assignment]


def _parse_body(raw: bytes, content_type: str = "") -> Any:
    """Return a parsed object from *raw* bytes.

    When *content_type* indicates msgpack (``application/msgpack`` or
    ``application/x-msgpack``) the body is decoded with :mod:`msgpack`.
    Otherwise the body must be valid JSON.
    """
    if not raw:
        return None
    # Normalise: strip parameters such as "; charset=utf-8"
    ct = content_type.split(";", 1)[0].strip().lower()
    if ct in _MSGPACK_MIMES:
        try:
            if _msgpack is None:
                return _PARSE_FAILED
            return _msgpack.unpackb(raw, raw=False)
        except Exception:
            return _PARSE_FAILED
    try:
        return json.loads(raw)
    except Exception:
        return _PARSE_FAILED


def _invalid_body_response() -> web.Response:
    """Return a stable 400 response for malformed request payloads."""
    return web.Response(status=400, text="400 Bad Request")


INPUT_FIELD_DEFAULTS = {
    "address": 320,
    "uid": 128,
    "ip": 45,
    "mta_name": 255,
    "mta_host": 255,
    "settings_name": 255,
    "settings_id": 255,
}


def _input_limit(cfg: dict[str, Any], field: str) -> int:
    """Return the maximum length of input *field* (0 = unlimited).

    An explicit per-field limit wins; otherwise the built-in field default is capped by
    the global limit, and a global ``0`` disables the limit.
    """
    limits = cfg.get("xspct_db_input_max_lengths") or {}
    if field in limits:
        return int(float(limits[field]))
    global_limit = int(float(cfg.get("xspct_db_input_max_length", 320)))
    if global_limit == 0:
        return 0
    return min(global_limit, INPUT_FIELD_DEFAULTS.get(field, global_limit))


def _too_long(cfg: dict[str, Any], field: str, *values: Any) -> bool:
    """Return True when any string in *values* exceeds the limit of *field*."""
    limit = _input_limit(cfg, field)
    return limit > 0 and any(isinstance(v, str) and len(v) > limit for v in values)


def _detect_response_format(request: web.Request) -> str:
    """Return ``"msgpack"`` or ``"json"`` for the response body encoding.

    The ``Accept`` header takes precedence; if absent or not ``application/msgpack``
    / ``application/x-msgpack``, the request ``Content-Type`` is mirrored.
    """
    accept = request.headers.get("Accept", "")
    for part in accept.split(","):
        mime = part.split(";", 1)[0].strip().lower()
        if mime in _MSGPACK_MIMES:
            if _msgpack is not None:
                return "msgpack"
            # msgpack not installed – continue to next Accept entry
            continue
        if mime == "application/json":
            return "json"
    ct = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if ct in _MSGPACK_MIMES and _msgpack is not None:
        return "msgpack"
    return "json"


def _serialize_body(data: Any, fmt: str) -> tuple[bytes, str]:
    """Serialise *data* to bytes and return ``(body, content_type)``.

    *fmt* must be ``"json"`` or ``"msgpack"``.
    Raises :class:`aiohttp.web.HTTPNotAcceptable` (406) when *fmt* is
    ``"msgpack"`` but :mod:`msgpack` is not installed.
    """
    with latency.span("serialize"):
        if fmt == "msgpack":
            try:
                if _msgpack is None:
                    raise web.HTTPNotAcceptable(text="msgpack library not installed")
                return _msgpack.packb(data, use_bin_type=True), "application/msgpack"
            except web.HTTPNotAcceptable:
                raise
        return json.dumps(data).encode(), "application/json"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _log_response(s: str, response: web.Response) -> web.Response:
    """Log response status, headers, and body at DEBUG level, then return the response unchanged."""
    if logger.isEnabledFor(logging.DEBUG):
        ct = response.content_type or ""
        body: Any = None
        try:
            if ct in _MSGPACK_MIMES and _msgpack is not None and response.body:
                body = _msgpack.unpackb(response.body, raw=False)
            else:
                body = response.text
        except Exception:
            body = f"<{len(response.body or b'')} bytes>"
        headers = dict(response.headers)
        logger.debug("%s ← %d  headers=%s  body=%s", s, response.status, headers, body)
    return response


def _log_request(s: str, request: web.Request, body: Any = None) -> None:
    """Emit a DEBUG line with method, URL, all headers (API key masked), and optional body."""
    if not logger.isEnabledFor(logging.DEBUG):
        return
    api_header = "X-Api-Key"
    headers: dict[str, str] = {}
    for name, value in request.headers.items():
        if name.lower() == api_header.lower() and len(value) > 4:
            headers[name] = value[:4] + "…"
        else:
            headers[name] = value
    params = dict(request.rel_url.query)
    try:
        matched_path = request.match_info.route.resource.canonical
    except Exception:
        matched_path = "-"
    logger.debug(
        "%s %s %s (matched: %s)  params=%s  headers=%s  body=%s",
        s,
        request.method,
        request.path,
        matched_path,
        params or "-",
        headers,
        body if body is not None else "-",
    )


# ---------------------------------------------------------------------------
# Concurrency – foreground / background query queues
#
# Every query endpoint runs through _run_with_queues() when
# xspct_db_request_timeout > 0.  Two asyncio.Semaphore instances are stored
# on the aiohttp Application object at startup:
#
#   app["fg_sem"]   — limits concurrent *foreground* (client-blocking) queries
#                     (capacity = xspct_db_foreground_slots, default 30)
#   app["bg_sem"]   — limits concurrent *background* tasks that continue after
#                     a timeout has been returned to the client
#                     (capacity = xspct_db_background_slots, default 5)
#   app["bg_tasks"] — set[asyncio.Task] tracking live background tasks for
#                     clean shutdown
#
# Request lifecycle with queues enabled:
#   1. Acquire fg_sem (blocks up to *timeout*).  If full → 503.
#   2. Create task for the backend coroutine.
#   3. asyncio.wait_for(asyncio.shield(task), timeout).
#   4a. Success → release fg_sem, return (result, False).
#   4b. Timeout → try to acquire bg_sem (non-blocking):
#       • slot free  → release fg_sem, hand task to _finalize_background(),
#                      return (None, True)  →  caller returns 504.
#       • no slot    → cancel task, release fg_sem, stats.background_rejected++,
#                      return (None, True)  →  caller returns 504.
# ---------------------------------------------------------------------------


class _ServiceOverloaded(Exception):
    """Raised when no foreground semaphore slot is available within the deadline."""


async def _finalize_background(
    s: str,
    task: asyncio.Task,
    bg_sem: asyncio.Semaphore,
    bg_tasks: set[asyncio.Task],
) -> None:
    """Await a timed-out query task in background; always release *bg_sem*."""
    try:
        await task
        stats.stats["background_completed"] += 1
    except asyncio.CancelledError:
        logger.debug("%s background task cancelled", s)
    except Exception as exc:
        stats.stats["background_errors"] += 1
        logger.exception("%s background task raised: %s", s, exc)
    finally:
        stats.stats["background_in_flight"] -= 1
        bg_sem.release()
        bg_tasks.discard(asyncio.current_task())


async def _run_with_queues(
    app: web.Application,
    s: str,
    coro: Any,
    timeout: float,
) -> tuple[Any, bool]:
    """Execute *coro* with foreground/background semaphore management.

    Returns ``(result, False)`` when *coro* finishes within *timeout*, or
    ``(None, True)`` when the foreground deadline expires.  In the latter case
    the task is promoted to a background slot (or cancelled if no slot is free).

    When *timeout* is ``<= 0`` the coroutine runs directly without semaphores.

    Raises :exc:`_ServiceOverloaded` if no foreground slot can be acquired
    within the deadline (caller should return 503).
    """
    if timeout <= 0:
        return await coro, False

    fg_sem: asyncio.Semaphore = app["fg_sem"]
    bg_sem: asyncio.Semaphore = app["bg_sem"]
    bg_tasks: set[asyncio.Task] = app["bg_tasks"]

    # Acquire a foreground slot (blocking up to *timeout*).  The wait time is
    # the clearest early-warning signal that the service is saturated: it stays
    # near zero until the fg slots run out, then climbs before any 503 appears.
    try:
        async with latency.span("queue.fg_wait"):
            await asyncio.wait_for(fg_sem.acquire(), timeout=timeout)
    except asyncio.TimeoutError:
        stats.stats["foreground_overloaded"] += 1
        coro.close()
        raise _ServiceOverloaded

    stats.stats["foreground_in_flight"] += 1
    task = asyncio.create_task(coro)
    try:
        result = await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        return result, False
    except asyncio.TimeoutError:
        stats.stats["requests_timeout"] += 1
        if bg_sem.locked():
            task.cancel()
            stats.stats["background_rejected"] += 1
            return None, True
        # An unlocked semaphore is acquired without yielding to the event loop.
        await bg_sem.acquire()
        # Hand task to background finalizer.
        stats.stats["background_in_flight"] += 1
        bg_task = asyncio.create_task(_finalize_background(s, task, bg_sem, bg_tasks))
        bg_tasks.add(bg_task)
        return None, True
    finally:
        stats.stats["foreground_in_flight"] -= 1
        fg_sem.release()


# ---------------------------------------------------------------------------
# Rspamd settings computation
# ---------------------------------------------------------------------------

# Default rules that translate user-data attributes into Rspamd settings.
# Each rule has:
#   name        – human-readable identifier (used in log messages)
#   condition   – which user attribute to inspect and how:
#                   attribute  str   user-data key
#                   operator   str   truthy | falsy | eq | ne | present | absent
#                   value      Any   comparison value for eq / ne
#                   default    Any   assumed value when the attribute is absent
#   aggregation str  "all"  → rule fires only when ALL rcpts match the condition
#                    "any"  → rule fires when ANY rcpt matches
#   apply       dict  keys that are merged into the final settings response:
#                   actions         dict[str, float|str]
#                   symbols_disabled list[str]
#                   symbols_enabled  list[str]
#                   groups_disabled  list[str]
#                   groups_enabled   list[str]
#                   symbols         dict[str, float]   (name→score, future)
#                   subject         str                (future)
#
# Override with xspct_db_rspamd_rules in config to replace these entirely.
_DEFAULT_RSPAMD_RULES: list[dict[str, Any]] = [
    {
        "name": "disable_greylisting",
        "condition": {"attribute": "greylisting", "operator": "falsy", "default": True},
        "aggregation": "all",
        "apply": {
            "symbols_disabled": ["GREYLIST_CHECK", "GREYLIST_SAVE", "GREYLIST"],
            "symbols": {"SETTINGS_GREYLIST_DISABLED": 0.0},
            "actions": {"greylist": "null"},
        },
    },
]


def _eval_attr_condition(value: Any, operator: str, cmp_value: Any = None) -> bool:
    """Evaluate *operator* against a single attribute *value*.

    Handles LDAP-style strings (``"TRUE"`` / ``"FALSE"``), Python bools,
    single-element lists (as returned by LDAP / YAML backends), and
    ``None`` (absent).  Callers should substitute the rule ``default`` before
    calling when the attribute is missing from the user dict.
    """
    # Unwrap single-element lists produced by the LDAP/YAML backends.
    scalar: Any = value
    if isinstance(value, list):
        if len(value) == 0:
            scalar = None  # empty list → treat as absent
        else:
            scalar = value[0]

    # Normalise LDAP strings and ints to Python bool for truthy/falsy checks.
    normalised: Any = scalar
    if isinstance(scalar, str):
        upper = scalar.upper()
        if upper == "TRUE":
            normalised = True
        elif upper == "FALSE":
            normalised = False

    if operator == "truthy":
        return bool(normalised)
    if operator == "falsy":
        return not bool(normalised)
    if operator == "present":
        return scalar is not None
    if operator == "absent":
        return scalar is None
    if operator == "eq":
        return normalised == cmp_value
    if operator == "ne":
        return normalised != cmp_value
    return False


def _compute_rcpt_settings(
    userdata: dict[str, Any],
    rcpts: list[str],
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Compute Rspamd actions / symbol lists from recipient user objects.

    Returns a dict with the keys that should be merged into
    :class:`~xspct_db.schemas.RspamdSettingsResponse`:
    ``actions``, ``symbols_disabled``, ``symbols_enabled``,
    ``groups_disabled``, ``groups_enabled``, ``symbols``, ``subject``.

    ``symbols_enabled`` and ``groups_enabled`` are ``None`` when empty so
    callers can use ``exclude_none=True`` cleanly.
    """
    users: dict[str, Any] = userdata.get("users", {})
    rcpt_set = set(rcpts)
    rcpt_users: list[dict[str, Any]] = [v for k, v in users.items() if k in rcpt_set and isinstance(v, dict)]

    # Accumulated result
    actions: dict[str, Any] = {}
    symbols_disabled: list[str] = []
    symbols_enabled: list[str] = []
    groups_disabled: list[str] = []
    groups_enabled: list[str] = []
    symbols_scored: dict[str, float] = {}
    subject: str | None = None
    fired_rules: list[str] = []

    # --- Rules engine ---
    rules: list[dict[str, Any]] = cfg.get("xspct_db_rspamd_rules") or _DEFAULT_RSPAMD_RULES
    for rule in rules:
        cond = rule.get("condition", {})
        attr = cond.get("attribute", "")
        operator = cond.get("operator", "truthy")
        cmp_value = cond.get("value")
        default = cond.get("default")
        aggregation = rule.get("aggregation", "all")
        apply = rule.get("apply", {})

        if not rcpt_users:
            # No known recipients — skip rules; fail-safe handled below.
            continue

        if len(rcpt_users) == 1:
            # Fast path: skip list allocation and all()/any() for the common single-rcpt case.
            raw = rcpt_users[0].get(attr)
            fires = _eval_attr_condition(raw if raw is not None else default, operator, cmp_value)
        else:
            per_rcpt_results = [
                _eval_attr_condition((udata.get(attr) if udata.get(attr) is not None else default), operator, cmp_value)
                for udata in rcpt_users
            ]
            fires = all(per_rcpt_results) if aggregation == "all" else any(per_rcpt_results)
        if not fires:
            continue

        fired_rules.append(rule.get("name", ""))

        # Merge apply block into accumulator.
        for sym in apply.get("symbols_disabled", []):
            if sym not in symbols_disabled:
                symbols_disabled.append(sym)
        for sym in apply.get("symbols_enabled", []):
            if sym not in symbols_enabled:
                symbols_enabled.append(sym)
        for grp in apply.get("groups_disabled", []):
            if grp not in groups_disabled:
                groups_disabled.append(grp)
        for grp in apply.get("groups_enabled", []):
            if grp not in groups_enabled:
                groups_enabled.append(grp)
        for k, v in apply.get("actions", {}).items():
            actions[k] = v
        for sym, score in apply.get("symbols", {}).items():
            symbols_scored[sym] = score
        if apply.get("subject") and subject is None:
            subject = apply["subject"]

    # --- Reject level ---
    # actions["reject"] is set only when ALL rcpts have a reject_level present in the
    # translation map AND the computed minimum differs from the configured default.
    # If any rcpt has no mapped level (missing or unmapped), the action is omitted so
    # Rspamd keeps its own default threshold.
    reject_level_map: dict[str, int] = cfg.get("xspct_db_reject_level_map", {"5": 13, "6": 15, "6.31": 17})
    reject_level_default: int = int(cfg.get("xspct_db_reject_level_default", 15))

    translated_values: list[int] = []
    all_mapped = bool(rcpt_users)  # False when there are no rcpts
    for udata in rcpt_users:
        raw_level = udata.get("reject_level")
        if isinstance(raw_level, list):
            raw_level = raw_level[0] if raw_level else None
        if raw_level is not None and str(raw_level) != "":
            translated = reject_level_map.get(str(raw_level))
            if translated is not None:
                translated_values.append(translated)
                continue
        # Rcpt has no level or unmapped value — abort: leave reject unset.
        all_mapped = False
        break

    if all_mapped and translated_values:
        computed = min(translated_values)
        if computed != reject_level_default:
            actions["reject"] = computed
            fired_rules.append(f"reject({computed})")

    return {
        "actions": actions,
        "symbols_disabled": symbols_disabled,
        "symbols_enabled": symbols_enabled or None,
        "groups_disabled": groups_disabled,
        "groups_enabled": groups_enabled or None,
        "symbols": symbols_scored if symbols_scored else [],
        "subject": subject,
        "fired_rules": fired_rules,
    }


def _rspamd_cache_key(rspamd_req: Any, cfg: dict[str, Any]) -> tuple:
    """Build a cache key tuple for a Rspamd-settings request.

    Fields included in the key are configured via
    ``xspct_db_response_cache.rspamd_key_fields``.  ``from``, ``from-mime``, ``user`` and
    ``rcpts`` are always part of it: they decide which users are looked up, so a list that
    omits one of them (or was written before ``from-mime`` and ``user`` existed) must not
    make requests that differ in it share an entry.
    """
    field_map = {
        "from": rspamd_req.from_addr,
        "from-mime": rspamd_req.from_mime or "",
        "user": rspamd_req.user,
        "rcpts": frozenset(rspamd_req.rcpts),
        "mta-name": rspamd_req.mta_name,
        "settings-name": rspamd_req.settings_name,
        "settings-id": rspamd_req.settings_id,
    }
    key_fields: list[str] = cfg["xspct_db_response_cache"].get(
        "rspamd_key_fields", ["from", "from-mime", "user", "rcpts", "mta-name", "settings-name", "settings-id"]
    )
    key_fields = key_fields + [f for f in ("from", "from-mime", "user", "rcpts") if f not in key_fields]
    values = tuple(field_map.get(f) for f in key_fields) + _lookup_modes(cfg)
    return ("rspamd-settings",) + values


# ---------------------------------------------------------------------------
# Health endpoints
# ---------------------------------------------------------------------------


class HealthView(PydanticView):
    async def get(self) -> r200[dict]:
        """Service liveness check."""
        return web.Response(text="Hello, world", headers={"Connection": "Keep-Alive"})


class PingView(PydanticView):
    async def get(self) -> r200[dict]:
        """Ping → Pong."""
        return web.Response(text="Pong")


# ---------------------------------------------------------------------------
# Query endpoints
# ---------------------------------------------------------------------------


# Default wildcard key pattern: uses the full domain part as the wildcard key.
# ``user@example.com`` → ``@example.com``
_DEFAULT_WILDCARD_PATTERN = r".*@(.+)"
_DEFAULT_WILDCARD_REPLACEMENT = r"@\1"


# A compiled wildcard key-derivation rule: (pattern, replacement-or-None).
WildcardRule = tuple[re.Pattern[str], str | None]


def compile_wildcard_rules(cfg: dict[str, Any]) -> list[WildcardRule]:
    """Compile the distinct wildcard key derivations of all wildcard queries.

    Two modes per query:

    - **Match mode** (only ``wildcard_key_pattern`` set): the regex is applied
      with :meth:`re.Pattern.search`.  The first capture group is used when one
      is present, the full match otherwise.  No match yields no key.
    - **Substitution mode** (both ``wildcard_key_pattern`` and
      ``wildcard_key_replacement`` set): :meth:`re.Pattern.sub` transforms the
      whole address into the wildcard key.  A result equal to the input yields
      no key.

    When a wildcard query configures neither option, the built-in defaults
    :data:`_DEFAULT_WILDCARD_PATTERN` / :data:`_DEFAULT_WILDCARD_REPLACEMENT`
    apply, using the full domain part as the wildcard key::

        user@example.com  →  @example.com

    Rules are deduplicated because several queries commonly share the same
    derivation, and compiled once at startup so the request path never touches
    :func:`re.compile` or the ``re`` module cache.
    """
    rules: list[WildcardRule] = []
    seen: set[tuple[str, str | None]] = set()
    for qk, qv in cfg.get("xspct_db_queries", {}).items():
        if not qv.get("wildcard_domain_query"):
            continue
        pattern: str | None = qv.get("wildcard_key_pattern")
        replacement: str | None = qv.get("wildcard_key_replacement")
        if not pattern:
            pattern = _DEFAULT_WILDCARD_PATTERN
            replacement = _DEFAULT_WILDCARD_REPLACEMENT
        if (pattern, replacement) in seen:
            continue
        seen.add((pattern, replacement))
        try:
            rules.append((re.compile(pattern), replacement))
        except re.error as exc:
            logger.warning("query %s: wildcard_key_pattern %r is not a valid regex (%s)", qk, pattern, exc)
    return rules


def _wildcard_rules(app: web.Application) -> list[WildcardRule]:
    """Return the app's compiled wildcard rules.

    ``server._on_startup()`` precompiles them onto the app; the fallback only
    covers apps built without running the startup hooks.
    """
    rules = app.get("wildcard_rules")
    if rules is None:
        return compile_wildcard_rules(app["config"])
    return rules


def _compute_wildcard_keys(address: str, rules: list[WildcardRule]) -> list[str]:
    """Return all distinct wildcard lookup keys for *address*."""
    keys: list[str] = []
    for pattern, replacement in rules:
        if replacement is not None:
            result = pattern.sub(replacement, address)
            key: str | None = result if result != address else None
        else:
            m = pattern.search(address)
            key = None if m is None else (m.group(1) if m.lastindex else m.group(0))
        if key is not None and key not in keys:
            keys.append(key)
    return keys


async def _probe_cache_keys(
    s: str,
    keys: list[str],
    cfg: dict[str, Any],
) -> list[tuple[Any, str, str | None]]:
    """Look several cache keys up in one batch, preserving input order."""
    return await cache.get_objects_with_source(s, keys, cfg)


async def _probe_cached_addresses(
    s: str,
    addresses: list[str],
    cfg: dict[str, Any],
    rules: list[WildcardRule],
) -> list[tuple[Any, dict[str, Any] | None]]:
    """Resolve *addresses* from L1/L2, falling back to their wildcard domain keys.

    Returns one ``(primary_key, user_object)`` per input address, in order;
    ``(None, None)`` marks an address that has to go to the backend.

    The whole batch costs a bounded number of Redis round-trips — two for the
    direct addresses and two more for the wildcard keys — rather than a pair
    per address, because :func:`cache.get_objects_with_source` pipelines each
    round.  Wildcard keys are deduplicated first, since a batch of recipients
    usually shares only a handful of domains.
    """
    results: list[tuple[Any, dict[str, Any] | None]] = []
    missed: list[int] = []

    for i, (obj, _source, canonical) in enumerate(await cache.get_objects_with_source(s, addresses, cfg)):
        if isinstance(obj, dict):
            results.append((canonical if canonical is not None else addresses[i], obj))
        else:
            results.append((None, None))
            missed.append(i)

    if not missed or not rules:
        return results

    # Wildcard fallback: probe every distinct domain key of every missed
    # address in one further batch.
    keys_for: dict[int, list[str]] = {}
    for i in missed:
        if cfg.get("xspct_db_subaddress_fallback", False) and _subaddress_base(addresses[i]):
            continue
        keys = _compute_wildcard_keys(addresses[i], rules)
        if keys:
            keys_for[i] = keys
    unique_keys = list(dict.fromkeys(k for keys in keys_for.values() for k in keys))
    if not unique_keys:
        return results

    hits: dict[str, tuple[Any, dict[str, Any]]] = {}
    for key, (obj, _source, canonical) in zip(unique_keys, await cache.get_objects_with_source(s, unique_keys, cfg)):
        if isinstance(obj, dict):
            hits[key] = (canonical if canonical is not None else key, obj)

    for i, keys in keys_for.items():
        # First matching key wins, preserving per-query rule precedence.
        for key in keys:
            hit = hits.get(key)
            if hit is not None:
                results[i] = hit
                break

    return results


async def _resolve_subaddresses(
    s: str,
    addresses: list[str],
    userdata: dict[str, Any],
    user_to_pkey: dict[str, Any],
    app: web.Application,
) -> str | bool:
    """Resolve direct misses via one batched, non-wildcard lookup of their base addresses."""
    cfg = app["config"]
    if not cfg.get("xspct_db_subaddress_fallback", False):
        return False
    bases = {
        address: base
        for address in addresses
        if address not in user_to_pkey and (base := _subaddress_base(address)) is not None
    }
    if not bases:
        return False

    from xspct_db.backends import run_queries

    eligible = prefilter.filter_addresses(s, list(dict.fromkeys(bases.values())), app)
    base_data: dict[str, Any] = {"users": {}}
    base_to_pkey: dict[str, Any] = {}
    backend_users = []
    for base, (obj, _, pkey) in zip(eligible, await _probe_cache_keys(s, eligible, cfg)):
        if isinstance(obj, dict):
            key = pkey if pkey is not None else base
            base_data["users"][key] = obj
            base_to_pkey[base] = key
        elif obj is not False:
            local, _, domain = base.partition("@")
            backend_users.append({"username": base, "address": base, "userpart": local, "domain": domain})
    if backend_users:
        base_data, base_to_pkey, error = await run_queries(s, "", False, backend_users, base_data, base_to_pkey, cfg)
        if isinstance(error, str):
            return error
    for address, base in bases.items():
        pkey = base_to_pkey.get(base)
        if pkey is not None and pkey in base_data["users"]:
            userdata["users"].setdefault(pkey, base_data["users"][pkey])
            user_to_pkey[address] = pkey
    return False


class QueryView(PydanticView):
    async def get(self, user: str, /) -> r200[QueryResponse] | r401[ErrorResponse] | r500[ErrorResponse] | r504[ErrorResponse]:
        """
        Look up a single user across all configured backends.

        The ``user`` path segment is URL-decoded before lookup.
        The L1 in-process cache is consulted first, then Redis (L2) when enabled,
        then the backend.

        **Example curl**::

            curl -s -H "X-Api-Key: your-key" \
                 http://localhost:11350/v1/query/alice@mailexample.test | python3 -m json.tool

        **Example request**::

            GET /v1/query/alice@mailexample.test
            X-Api-Key: your-key

        **Example response (user found)**::

            {
                "users": {
                    "alice@mailexample.test": {
                        "mail": "alice@mailexample.test",
                        "uid": "alice",
                        "aliases": ["a.smith@mailexample.test"]
                    }
                }
            }

        **Example response (user not found)**::

            {"users": {}}

        Returns ``504`` if the backend query exceeds the configured timeout.
        """
        timer("start")
        stats.stats["requests_total"] += 1

        cfg: dict[str, Any] = self.request.app["config"]
        s_id = generate_session_id()
        s = add_rspamd_id(s_id, self.request.headers.get(cfg["xspct_db_rspamd_header"]))
        latency.set_tag(s)

        _log_request(s, self.request)

        if not verify_api_key(s, self.request.headers.get(cfg["xspct_db_api_header"]), cfg):
            return _log_response(s, web.Response(status=401, text="401 Unauthorized"))

        fmt = _detect_response_format(self.request)
        user = _lookup_address(unquote(user), cfg)
        if _too_long(cfg, "address", user):
            return _log_response(s, _invalid_body_response())
        # Apply address rewrite rules before prefilter and cache lookup.
        # query_user is the canonical address used for cache + backend;
        # user (original) is preserved as the response key.
        rewrite_rules = self.request.app.get("rewrite_rules", [])
        query_user = _lookup_address(rewrite.apply_rewrite_rules(user, rewrite_rules), cfg)

        with latency.span("prefilter"):
            passed = prefilter.filter_user(s, query_user, self.request.app)
        if not passed:
            stats.stats["requests_unknown"] += 1
            _body, _ctype = _serialize_body({"users": {}}, fmt)
            return _log_response(
                s,
                web.Response(
                    body=_body,
                    content_type=_ctype,
                    headers={"Connection": "Keep-Alive"},
                ),
            )

        userdata: dict[str, Any] = {"users": {}}
        user_to_pkey: dict[str, Any] = {}
        use_redis = cfg["xspct_db_redis_cache"]["enabled"] and cache.connection is not None
        use_local = cfg["xspct_db_local_cache"].get("enabled", True)

        # --- L1 / L2 cache lookup ---
        cache_object = None
        if use_local or use_redis:
            cache_object, cache_source, _cc = await cache.get_object_with_source(s, query_user, cfg)
            if isinstance(cache_object, dict):
                if cache_source == "local":
                    stats.stats["local_cache_hits"] += 1
                else:
                    stats.stats["redis_hits"] += 1
            elif isinstance(cache_object, bool) and not cache_object:
                if cache_source == "local":
                    stats.stats["local_cache_hits"] += 1
                else:
                    stats.stats["redis_negative_hits"] += 1
            else:
                if use_redis:
                    stats.stats["redis_misses"] += 1
                stats.stats["local_cache_misses"] += 1

        if isinstance(cache_object, dict):
            stats.stats["requests_known"] += 1
            userdata["users"][user] = cache_object
            _body, _ctype = _serialize_body(userdata, fmt)
            return _log_response(
                s,
                web.Response(
                    body=_body,
                    content_type=_ctype,
                    headers={"Connection": "Keep-Alive"},
                ),
            )

        # Wildcard key derivations are compiled once at startup.
        wildcard_rules = _wildcard_rules(self.request.app)
        domain_keys = _compute_wildcard_keys(query_user, wildcard_rules) if wildcard_rules else []
        wildcard_enabled = bool(domain_keys)
        subaddress = cfg.get("xspct_db_subaddress_fallback", False) and _subaddress_base(query_user)
        logger.debug("%s - wildcard_enabled=%s domain_keys=%s", s, wildcard_enabled, domain_keys)

        # Negative cache hit: return empty unless wildcard fallback is possible.
        if isinstance(cache_object, bool) and not cache_object:
            if not wildcard_enabled and not subaddress:
                stats.stats["requests_unknown"] += 1
                _body, _ctype = _serialize_body(userdata, fmt)
                return _log_response(
                    s,
                    web.Response(
                        body=_body,
                        content_type=_ctype,
                        headers={"Connection": "Keep-Alive"},
                    ),
                )
            # Negative cache for the full address is already set; skip the user
            # backend and go straight to the domain wildcard lookup.
            skip_user_backend = True
        else:
            skip_user_backend = False

        # --- Backend query ---
        user_parts = query_user.split("@", 1)
        domain = user_parts[-1]
        # domain_key is already computed above via _compute_wildcard_key; assert non-None
        # here is safe because wildcard_enabled guards all code paths that use domain_key.

        # Only short-circuit to the wildcard cache when a negative cache hit has
        # already proven the full address absent. Otherwise a cached wildcard
        # entry could mask a real backend record for the specific address.
        if skip_user_backend and wildcard_enabled and not subaddress and (use_local or use_redis):
            all_negative = True
            for dom_cache_object, _, _dc in await _probe_cache_keys(s, domain_keys, cfg):
                if isinstance(dom_cache_object, dict):
                    stats.stats["wildcard_domain_hits"] += 1
                    stats.stats["requests_known"] += 1
                    userdata["users"][user] = dom_cache_object
                    _body, _ctype = _serialize_body(userdata, fmt)
                    return _log_response(
                        s,
                        web.Response(
                            body=_body,
                            content_type=_ctype,
                            headers={"Connection": "Keep-Alive"},
                        ),
                    )
                if not (isinstance(dom_cache_object, bool) and not dom_cache_object):
                    all_negative = False
            if all_negative:
                stats.stats["wildcard_domain_misses"] += 1
                stats.stats["requests_unknown"] += 1
                _body, _ctype = _serialize_body(userdata, fmt)
                return _log_response(
                    s,
                    web.Response(
                        body=_body,
                        content_type=_ctype,
                        headers={"Connection": "Keep-Alive"},
                    ),
                )

        users = [
            {
                "username": query_user,
                "address": query_user,
                "userpart": user_parts[0],
                "domain": domain,
            }
        ]
        domain_users = [
            {
                "username": domain_key,
                "address": domain_key,
                "userpart": "",
                "domain": domain,
            }
            for domain_key in domain_keys
        ]

        request_timeout = float(cfg.get("xspct_db_request_timeout", 0))
        timeout_header = cfg.get("xspct_db_request_timeout_header", "")
        if timeout_header:
            header_val = self.request.headers.get(timeout_header)
            if header_val is not None:
                try:
                    header_timeout = float(header_val)
                    if header_timeout > 0:
                        max_timeout = float(cfg.get("xspct_db_request_timeout_header_max", 120))
                        request_timeout = min(header_timeout, max_timeout)
                    else:
                        logger.warning("%s - ignoring invalid timeout header value: %s", s, header_val)
                except (ValueError, TypeError):
                    pass

        from xspct_db.backends import run_queries

        async def _query_task() -> tuple[dict[str, Any], dict[str, Any], str | bool, bool]:
            """Run the user query, then a domain wildcard query when needed.

            Returns ``(userdata, user_to_pkey, query_error, used_wildcard)`` where
            *used_wildcard* indicates whether the result came from the domain
            fallback rather than a direct user match.
            """
            _ud: dict[str, Any] = {"users": {}}
            _u2p: dict[str, Any] = {}
            _err: str | bool = False

            if not skip_user_backend:
                _ud, _u2p, _err = await run_queries(s, query_user, use_redis, users, _ud, _u2p, cfg)
                if isinstance(_err, str):
                    return _ud, _u2p, _err, False
                if query_user in _u2p:
                    logger.debug(
                        "%s - user backend matched query_user=%r -> pkey=%r; skipping wildcard", s, query_user, _u2p[query_user]
                    )
                    # Register the original address as an alias for the canonical
                    # query address so subsequent cache lookups on either form hit.
                    if user != query_user:
                        _u2p[user] = _u2p[query_user]
                        _ud["users"][user] = _ud["users"][_u2p[query_user]]
                    if cfg.get("xspct_db_lowercase_keys", False):
                        return {"users": {user: _ud["users"][_u2p[query_user]]}}, _u2p, _err, False
                    return _ud, _u2p, _err, False
                logger.debug("%s - user backend returned no match for query_user=%r", s, query_user)
                if cfg.get("xspct_db_lowercase_keys", False):
                    _ud = {"users": {}}

            if subaddress:
                _err = await _resolve_subaddresses(s, [query_user], _ud, _u2p, self.request.app)
                if isinstance(_err, str):
                    return _ud, _u2p, _err, False
                if query_user in _u2p:
                    return {"users": {user: _ud["users"][_u2p[query_user]]}}, {user: _u2p[query_user]}, False, False

            if not wildcard_enabled:
                logger.debug("%s - wildcard disabled; returning user-backend result", s)
                return _ud, _u2p, _err, False

            # Domain wildcard pass — only queries with wildcard_domain_query: true.
            logger.debug("%s - starting wildcard pass for domain_keys=%s", s, domain_keys)
            _dom_ud: dict[str, Any] = {"users": {}}
            _dom_u2p: dict[str, Any] = {}
            _dom_ud, _dom_u2p, _dom_err = await run_queries(s, "", False, domain_users, _dom_ud, _dom_u2p, cfg, wildcard=True)
            if isinstance(_dom_err, str):
                return _ud, _u2p, _dom_err, False
            if use_redis and _dom_ud.get("users"):
                await cache.set_cache(s, _dom_ud, _dom_u2p, cfg)
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug("%s - wildcard pass done: dom_u2p=%s dom_ud_keys=%s", s, _dom_u2p, list(_dom_ud.get("users", {})))
            matched_domain_key = next((domain_key for domain_key in domain_keys if domain_key in _dom_u2p), None)
            if matched_domain_key is not None:
                wildcard_pkey = _dom_u2p[matched_domain_key]
                logger.debug("%s - wildcard matched: domain_key=%r -> pkey=%r", s, matched_domain_key, wildcard_pkey)
                _ud["users"][user] = _dom_ud["users"][wildcard_pkey]
                _u2p[user] = user
                if user != query_user:
                    _u2p[query_user] = user
                return _ud, _u2p, False, True

            logger.debug("%s - wildcard pass found no match for domain_keys=%s", s, domain_keys)
            return _ud, _u2p, _err, False

        try:
            result, timed_out = await _run_with_queues(
                self.request.app,
                s,
                _query_task(),
                request_timeout,
            )
        except _ServiceOverloaded:
            return _log_response(s, web.Response(status=503, text="503 Service Overloaded"))

        if timed_out:
            return _log_response(s, web.Response(status=504, text="504 Request Timeout"))

        userdata, user_to_pkey, query_error, used_wildcard = result

        if isinstance(query_error, str):
            return _log_response(s, web.Response(status=500, text=query_error))

        # When the address was rewritten, strip the canonical key so only the
        # original address appears in the response.
        if user != query_user and query_user in userdata["users"]:
            userdata["users"].pop(query_user, None)

        if user in user_to_pkey:
            stats.stats["requests_known"] += 1
            if used_wildcard:
                stats.stats["wildcard_domain_hits"] += 1
        else:
            stats.stats["requests_unknown"] += 1
            if wildcard_enabled:
                stats.stats["wildcard_domain_misses"] += 1

        _body, _ctype = _serialize_body(userdata, fmt)
        return _log_response(
            s,
            web.Response(
                body=_body,
                content_type=_ctype,
                headers={"Connection": "Keep-Alive"},
            ),
        )


class QueryJsonView(PydanticView):
    async def post(self) -> r200[QueryResponse] | r401[ErrorResponse] | r500[ErrorResponse]:
        """
        Batch user lookup.

        Accepts a list of users and queries all configured backends for each.
        The response cache (``xspct_db_response_cache``) is consulted first when enabled;
        on a miss the result is stored for subsequent identical requests.
        Redis (L2) is **not** consulted or populated on batch requests.

        **Example curl**::

            curl -s -X POST http://localhost:11350/v1/query-json \
                 -H "X-Api-Key: your-key" \
                 -H "Content-Type: application/json" \
                 -d '{"users": ["alice@mailexample.test", "bob@mailexample.test"]}' | python3 -m json.tool

        **Example request**::

            POST /v1/query-json
            Content-Type: application/json
            X-Api-Key: your-key

            {
                "users": [
                    "alice@mailexample.test",
                    "bob@mailexample.test"
                ]
            }

        **Example response**::

            {
                "users": {
                    "alice@mailexample.test": {
                        "mail": "alice@mailexample.test",
                        "uid": "alice",
                        "aliases": ["a.smith@mailexample.test"]
                    },
                    "bob@mailexample.test": {}
                }
            }

        Users not found in any backend are returned with an empty dict.
        """
        timer("start")
        cfg: dict[str, Any] = self.request.app["config"]
        s_id = generate_session_id()
        s = add_rspamd_id(s_id, self.request.headers.get(cfg["xspct_db_rspamd_header"]))
        latency.set_tag(s)

        if not verify_api_key(s, self.request.headers.get(cfg["xspct_db_api_header"]), cfg):
            return _log_response(s, web.Response(status=401, text="401 Unauthorized"))

        raw_body = await self.request.read()
        parsed_body: Any = _parse_body(raw_body, self.request.headers.get("Content-Type", ""))
        if raw_body and (parsed_body is _PARSE_FAILED or not isinstance(parsed_body, dict)):
            return _log_response(s, _invalid_body_response())

        try:
            query_req = QueryJsonRequest.model_validate(parsed_body if isinstance(parsed_body, dict) else {})
        except ValidationError:
            return _log_response(s, _invalid_body_response())

        _log_request(s, self.request, body=parsed_body)

        max_users = int(cfg.get("xspct_db_query_json_max_users", 500))
        if len(query_req.users) > max_users:
            logger.warning("%s - query-json user count %d exceeds limit %d", s, len(query_req.users), max_users)
            return _log_response(s, web.Response(status=400, text="400 Bad Request: too many users"))
        if _too_long(cfg, "address", *query_req.users):
            return _log_response(s, web.Response(status=400, text="400 Bad Request: value too long"))

        # Apply rewrite rules then prefilter on the canonical (rewritten) addresses.
        # rewrite_map: original -> canonical; originals are the response keys.
        rewrite_rules = self.request.app.get("rewrite_rules", [])
        input_users = (_lookup_address(u, cfg) for u in query_req.users)
        rewrite_map = {u: _lookup_address(rewrite.apply_rewrite_rules(u, rewrite_rules), cfg) for u in input_users}
        # Deduplicated canonical addresses passed through prefilter.
        canonical_users = list(dict.fromkeys(rewrite_map.values()))
        with latency.span("prefilter"):
            filtered_canonical = prefilter.filter_addresses(s, canonical_users, self.request.app)
        # Keep only originals whose canonical form survived the prefilter.
        filtered_set = set(filtered_canonical)
        filtered_users = [u for u in rewrite_map if rewrite_map[u] in filtered_set]
        if not filtered_users:
            logger.debug("%s prefilter: all users filtered out, returning empty result", s)
            _body, _ctype = _serialize_body({"users": {}}, _detect_response_format(self.request))
            return _log_response(
                s,
                web.Response(
                    body=_body,
                    content_type=_ctype,
                    headers={"Connection": "Keep-Alive"},
                ),
            )

        fmt = _detect_response_format(self.request)

        # --- Response cache lookup ---
        response_cache_key = ("query-json", tuple(sorted(filtered_users)), fmt, *_lookup_modes(cfg))
        cached = cache.get_response(response_cache_key, cfg, s)
        if cached is not None:
            stats.stats["response_cache_hits"] += 1
            cached_body, cached_ctype = cached
            return _log_response(
                s,
                web.Response(
                    body=cached_body,
                    content_type=cached_ctype,
                    headers={"Connection": "Keep-Alive"},
                ),
            )
        stats.stats["response_cache_misses"] += 1

        # Build users list from deduplicated canonical addresses.
        query_users = list(dict.fromkeys(rewrite_map[u] for u in filtered_users))
        users = [
            {
                "username": u,
                "address": u,
                "userpart": u.split("@", 1)[0],
                "domain": u.split("@", 1)[-1],
            }
            for u in query_users
        ]

        async def _qj_task() -> tuple[bytes, str, str | bool]:
            """Run backend queries and cache the response body."""
            from xspct_db.backends import run_queries

            userdata: dict[str, Any] = {"users": {}}
            user_to_pkey: dict[str, Any] = {}

            # Wildcard key derivations, compiled once at startup.  Probing the
            # domain key on a direct-address miss lets a cached domain wildcard
            # resolve without a backend round-trip, and avoids writing
            # per-address aliases for wildcard resolutions.
            wildcard_rules = _wildcard_rules(self.request.app)

            # Per-address L1/L2 cache lookup — query the backend only for misses.
            backend_users = []
            async with latency.span("cache.probe"):
                probed = await _probe_cached_addresses(s, [u["username"] for u in users], cfg, wildcard_rules)
            for u, (effective_pkey, cached_obj) in zip(users, probed):
                if cached_obj is None:
                    backend_users.append(u)
                    continue
                userdata["users"][effective_pkey] = cached_obj
                user_to_pkey[u["username"]] = effective_pkey

            query_error: str | bool = False
            if backend_users:
                userdata, user_to_pkey, query_error = await run_queries(
                    s, "", False, backend_users, userdata, user_to_pkey, cfg
                )
                if isinstance(query_error, str):
                    return b"", "application/json", query_error
                await cache.set_cache(s, userdata, user_to_pkey, cfg)

            query_error = await _resolve_subaddresses(s, query_users, userdata, user_to_pkey, self.request.app)
            if isinstance(query_error, str):
                return b"", "application/json", query_error

            # Re-key results under original (pre-rewrite) query addresses for the
            # response.  Handles both rewritten addresses (orig != canon) and
            # non-rewritten addresses whose backend primary key differs from the
            # query address (e.g. LDAP uid differs from the mail attribute).
            for orig in filtered_users:
                canon = rewrite_map[orig]
                pkey = user_to_pkey.get(orig) or user_to_pkey.get(canon)
                if pkey is not None and pkey in userdata["users"] and orig not in userdata["users"]:
                    userdata["users"][orig] = userdata["users"][pkey]

            # Remove any canonical-address entries not requested under that name.
            requested_originals = set(filtered_users)
            userdata["users"] = {k: v for k, v in userdata["users"].items() if k in requested_originals}

            # Wildcard domain fallback for users not found by any direct query.
            if wildcard_rules:
                missing = [u for u in filtered_users if u not in user_to_pkey and rewrite_map[u] not in user_to_pkey]
                if missing:
                    logger.debug("%s - query-json wildcard fallback: missing=%s", s, missing)
                    # Map each missing original address to the wildcard key
                    # derived from its canonical rewritten address.
                    addr_to_wks = {u: _compute_wildcard_keys(rewrite_map[u], wildcard_rules) for u in missing}
                    addr_to_wks = {u: wks for u, wks in addr_to_wks.items() if wks}
                    unique_domain_keys = list(dict.fromkeys(dk for wks in addr_to_wks.values() for dk in wks))
                    logger.debug(
                        "%s - query-json wildcard pass: addr_to_wks=%s unique_domain_keys=%s",
                        s,
                        addr_to_wks,
                        unique_domain_keys,
                    )
                    dom_users = [
                        {
                            "username": dk,
                            "address": dk,
                            "userpart": "",
                            "domain": dk[1:] if dk.startswith("@") else dk,
                        }
                        for dk in unique_domain_keys
                    ]
                    dom_ud: dict[str, Any] = {"users": {}}
                    dom_u2p: dict[str, Any] = {}
                    backend_dom_users = []
                    async with latency.span("cache.probe"):
                        probed_dom = await _probe_cache_keys(s, unique_domain_keys, cfg)
                    for du, (cached_dom, _src, canonical_dk) in zip(dom_users, probed_dom):
                        dk = du["username"]
                        if isinstance(cached_dom, dict):
                            effective_dk_pkey = canonical_dk if canonical_dk is not None else dk
                            dom_ud["users"][effective_dk_pkey] = cached_dom
                            dom_u2p[dk] = effective_dk_pkey
                        else:
                            backend_dom_users.append(du)
                    dom_err: str | bool = False
                    if backend_dom_users:
                        dom_ud, dom_u2p, dom_err = await run_queries(
                            s, "", False, backend_dom_users, dom_ud, dom_u2p, cfg, wildcard=True
                        )
                        if not isinstance(dom_err, str):
                            await cache.set_cache(s, dom_ud, dom_u2p, cfg)
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.debug(
                            "%s - query-json wildcard pass done: dom_u2p=%s dom_ud_keys=%s dom_err=%s",
                            s,
                            dom_u2p,
                            list(dom_ud.get("users", {})),
                            dom_err,
                        )
                    if not isinstance(dom_err, str):
                        for u, domain_keys in addr_to_wks.items():
                            matched_domain_key = next((dk for dk in domain_keys if dk in dom_u2p), None)
                            if matched_domain_key is not None:
                                wildcard_pkey = dom_u2p[matched_domain_key]
                                logger.debug(
                                    "%s - query-json wildcard matched: addr=%r domain_key=%r -> pkey=%r",
                                    s,
                                    u,
                                    matched_domain_key,
                                    wildcard_pkey,
                                )
                                userdata["users"][u] = dom_ud["users"][wildcard_pkey]
                                user_to_pkey[u] = wildcard_pkey
                            else:
                                logger.debug(
                                    "%s - query-json wildcard no match for addr=%r domain_keys=%s", s, u, addr_to_wks[u]
                                )

            body, ctype = _serialize_body(userdata, fmt)
            cache.set_response(response_cache_key, (body, ctype), cfg)
            return body, ctype, False

        request_timeout = float(cfg.get("xspct_db_request_timeout", 0))
        try:
            result, timed_out = await _run_with_queues(
                self.request.app,
                s,
                _qj_task(),
                request_timeout,
            )
        except _ServiceOverloaded:
            return _log_response(s, web.Response(status=503, text="503 Service Overloaded"))

        if timed_out:
            return _log_response(s, web.Response(status=504, text="504 Request Timeout"))

        response_body, response_ctype, query_error = result

        if isinstance(query_error, str):
            return _log_response(s, web.Response(status=500, text=query_error))

        return _log_response(
            s,
            web.Response(
                body=response_body,
                content_type=response_ctype,
                headers={"Connection": "Keep-Alive"},
            ),
        )


# The responses of POST /v1/rspamd-settings, as shown in the OpenAPI description.  The errors are plain text,
# so 400, 503 and 504 carry no JSON schema.  aiohttp_pydantic builds r200 and friends dynamically, so the
# type checker cannot subscript them.
_RspamdSettingsReply = (
    r200[RspamdSettingsResponse]  # type: ignore[unsupported-operation]
    | r400
    | r401[ErrorResponse]  # type: ignore[unsupported-operation]
    | r503
    | r504
)


class RspamdSettingsView(PydanticView):
    async def post(self) -> _RspamdSettingsReply:
        """
        Rspamd settings endpoint.

        Returns an Rspamd settings blob for use with the Rspamd HTTP settings module.
        The response ``Content-Type`` is ``application/json``.

        **Example curl**::

            curl -s -X POST http://localhost:11350/v1/rspamd-settings \
                 -H "X-Api-Key: your-key" \
                 -H "Content-Type: application/json" \
                 -d '{"from": "alice@mailexample.test", "rcpts": ["bob@mailexample.test"]}' | python3 -m json.tool

        **Example request**::

            POST /v1/rspamd-settings
            X-Api-Key: your-key

        **Example response**::

            {
                "actions": {
                    "reject": 15,
                    "greylist": 8,
                    "add header": 13
                },
                "flags": [],
                "groups_disabled": [],
                "symbols_disabled": ["DKIM_SIGNED"],
                "symbols": ["SETTINGS_API_TEST_RESPONSE"],
                "settings_data": {
                    "users": {
                        "alice@mailexample.test": {
                            "mail": "alice@mailexample.test",
                            "uid": "alice",
                            "aliases": ["a.smith@mailexample.test"]
                        }
                    },
                    "aliases": {
                        "a.smith@mailexample.test": "alice@mailexample.test"
                    }
                },
                "settings_error": []
            }

        """
        timer("start")
        cfg: dict[str, Any] = self.request.app["config"]
        s_id = generate_session_id()

        if not verify_api_key(
            add_rspamd_id(s_id, self.request.headers.get(cfg["xspct_db_rspamd_header"])),
            self.request.headers.get(cfg["xspct_db_api_header"]),
            cfg,
        ):
            return _log_response(f"<{s_id}>", web.Response(status=401, text="401 Unauthorized"))

        # Read and parse body first so uid is available for the session tag.
        raw_body = await self.request.read()
        parsed_body: Any = _parse_body(raw_body, self.request.headers.get("Content-Type", ""))
        if raw_body and (parsed_body is _PARSE_FAILED or not isinstance(parsed_body, dict)):
            return _log_response(f"<{s_id}>", _invalid_body_response())

        # Construct the model explicitly from the parsed dict to avoid any
        # alias-resolution issues caused by aiohttp_pydantic's model introspection.
        try:
            if isinstance(parsed_body, dict):
                rspamd_req = RspamdSettingsRequest(
                    uid=parsed_body.get("uid", ""),
                    from_addr=parsed_body.get("from", ""),
                    from_mime=parsed_body.get("from-mime"),
                    user=parsed_body.get("user"),
                    rcpts=parsed_body.get("rcpts", []),
                    mta_name=parsed_body.get("mta-name"),
                    mta_host=parsed_body.get("mta-host"),
                    ip=parsed_body.get("ip"),
                    settings_name=parsed_body.get("settings-name"),
                    settings_id=parsed_body.get("settings-id"),
                )
            else:
                rspamd_req = RspamdSettingsRequest()
        except ValidationError:
            return _log_response(f"<{s_id}>", _invalid_body_response())

        # Prefer uid from body, fall back to X-Rspamd-ID header
        rspamd_id = rspamd_req.uid or self.request.headers.get(cfg["xspct_db_rspamd_header"])
        s = add_rspamd_id(s_id, rspamd_id)
        latency.set_tag(s)

        _log_request(s, self.request, body=parsed_body)

        if any(
            _too_long(cfg, field, *values)
            for field, values in (
                ("address", (rspamd_req.from_addr, rspamd_req.from_mime, rspamd_req.user, *rspamd_req.rcpts)),
                ("uid", (rspamd_req.uid,)),
                ("ip", (rspamd_req.ip,)),
                ("mta_name", (rspamd_req.mta_name,)),
                ("mta_host", (rspamd_req.mta_host,)),
                ("settings_name", (rspamd_req.settings_name,)),
                ("settings_id", (rspamd_req.settings_id,)),
            )
        ):
            return _log_response(s, web.Response(status=400, text="400 Bad Request: value too long"))

        max_rcpts = int(cfg.get("xspct_db_rspamd_max_rcpts", 500))
        if max_rcpts > 0 and len(rspamd_req.rcpts) > max_rcpts:
            return _log_response(
                s,
                web.Response(status=400, text=f"400 Bad Request: more than {max_rcpts} recipients"),
            )

        lowercase = bool(cfg.get("xspct_db_lowercase_keys", False))
        if lowercase:
            # Everything is processed in lowercase: backend queries, caches, rewrite rules and the keys of the answer.
            rspamd_req = rspamd_req.model_copy(
                update={
                    "from_addr": _fold(rspamd_req.from_addr),
                    "from_mime": _fold(rspamd_req.from_mime) if rspamd_req.from_mime else rspamd_req.from_mime,
                    "user": _fold(rspamd_req.user) if rspamd_req.user else rspamd_req.user,
                    "rcpts": [_fold(rcpt) for rcpt in rspamd_req.rcpts],
                }
            )

        fmt = _detect_response_format(self.request)

        # --- Response cache lookup ---
        response_cache_key = _rspamd_cache_key(rspamd_req, cfg) + (fmt,)
        cached = cache.get_response(response_cache_key, cfg, s)
        if cached is not None:
            stats.stats["response_cache_hits"] += 1
            cached_body, cached_ctype = cached
            return _log_response(
                s,
                web.Response(
                    body=cached_body,
                    content_type=cached_ctype,
                    headers={"Connection": "Keep-Alive"},
                ),
            )
        stats.stats["response_cache_misses"] += 1

        # Look up all addresses from envelope sender + recipients.
        # Apply rewrite rules before the prefilter so the domain whitelist sees
        # the canonical address.  Original addresses are kept as response keys.
        # The user is looked up when it is an address; a login name is not.
        participants = [rspamd_req.from_addr, rspamd_req.from_mime, *rspamd_req.rcpts]
        if rspamd_req.user and "@" in rspamd_req.user:
            participants.append(rspamd_req.user)
        raw_addresses = list(dict.fromkeys(addr for addr in participants if addr))
        rs_rewrite_rules = self.request.app.get("rewrite_rules", [])
        rs_rewrite_map = {
            addr: _lookup_address(rewrite.apply_rewrite_rules(addr, rs_rewrite_rules), cfg) for addr in raw_addresses
        }
        canonical_addresses = list(dict.fromkeys(rs_rewrite_map.values()))
        with latency.span("prefilter"):
            canonical_addresses = prefilter.filter_addresses(s, canonical_addresses, self.request.app)
        filtered_canonical_set = set(canonical_addresses)
        # Originals whose canonical form passed the prefilter.
        addresses = [a for a in rs_rewrite_map if rs_rewrite_map[a] in filtered_canonical_set]

        async def _rs_task() -> tuple[bytes, str, bool]:
            """Run backend queries and build the Rspamd settings response.

            The last item is ``True`` when the backend failed and nothing could be answered, or when the
            answer would be ambiguous (see :func:`_identities_ambiguous`).  A partial failure is reported in
            ``settings_error`` of the answer.  Neither is cached.
            """
            settings_errors: list[str] = []
            # Backend results are written to the object caches only once the answer is known to be usable.
            pending_cache_writes: list[tuple[dict[str, Any], dict[str, Any]]] = []
            userdata: dict[str, Any] = {"users": {}}
            user_to_pkey: dict[str, Any] = {}
            if addresses:
                from xspct_db.backends import run_queries

                # Build users list from deduplicated canonical (rewritten) addresses.
                query_addresses = list(dict.fromkeys(rs_rewrite_map[a] for a in addresses))
                users = [
                    {
                        "username": addr,
                        "address": addr,
                        "userpart": addr.split("@", 1)[0],
                        "domain": addr.split("@", 1)[-1],
                    }
                    for addr in query_addresses
                ]

                # Wildcard key derivations, compiled once at startup.  Probing the
                # domain key on a direct-address miss lets a cached domain wildcard
                # resolve without a backend round-trip, and avoids writing
                # per-address aliases for wildcard resolutions.
                wildcard_rules = _wildcard_rules(self.request.app)

                # Per-address L1/L2 cache lookup — query the backend only for misses.
                backend_users = []
                async with latency.span("cache.probe"):
                    probed = await _probe_cached_addresses(s, [u["username"] for u in users], cfg, wildcard_rules)
                for u, (effective_pkey, cached_obj) in zip(users, probed):
                    if cached_obj is None:
                        backend_users.append(u)
                        continue
                    userdata["users"][effective_pkey] = cached_obj
                    user_to_pkey[u["username"]] = effective_pkey

                direct_failed = False
                if backend_users:
                    userdata, user_to_pkey, backend_err = await run_queries(
                        s, "", False, backend_users, userdata, user_to_pkey, cfg
                    )
                    if isinstance(backend_err, str):
                        direct_failed = True
                        settings_errors.append(f"user query failed: {backend_err}")
                    else:
                        pending_cache_writes.append(({"users": dict(userdata["users"])}, dict(user_to_pkey)))
                if not direct_failed:
                    fallback_error = await _resolve_subaddresses(s, query_addresses, userdata, user_to_pkey, self.request.app)
                    if isinstance(fallback_error, str):
                        direct_failed = True
                        settings_errors.append(f"subaddress query failed: {fallback_error}")
                # Re-key results for rewritten addresses: update user_to_pkey so the
                # original (pre-rewrite) address resolves to the same primary key as
                # the canonical address.  Do NOT copy user objects under the original
                # address — settings_data.users is keyed by primary key only.
                for orig, canon in rs_rewrite_map.items():
                    if orig != canon and canon in user_to_pkey and orig in addresses:
                        user_to_pkey[orig] = user_to_pkey[canon]

                # Wildcard domain fallback for addresses not found by any direct query.
                if wildcard_rules:
                    missing = [addr for addr in addresses if addr not in user_to_pkey]
                    if missing:
                        logger.debug("%s - rspamd wildcard fallback: missing=%s", s, missing)
                        addr_to_wks = {addr: _compute_wildcard_keys(rs_rewrite_map[addr], wildcard_rules) for addr in missing}
                        addr_to_wks = {addr: wks for addr, wks in addr_to_wks.items() if wks}
                        unique_domain_keys = list(dict.fromkeys(dk for wks in addr_to_wks.values() for dk in wks))
                        logger.debug(
                            "%s - rspamd wildcard pass: addr_to_wks=%s unique_domain_keys=%s",
                            s,
                            addr_to_wks,
                            unique_domain_keys,
                        )
                        dom_users = [
                            {
                                "username": dk,
                                "address": dk,
                                "userpart": "",
                                "domain": dk[1:] if dk.startswith("@") else dk,
                            }
                            for dk in unique_domain_keys
                        ]
                        from xspct_db.backends import run_queries as _run_queries_wc

                        dom_ud: dict[str, Any] = {"users": {}}
                        dom_u2p: dict[str, Any] = {}
                        backend_dom_users = []
                        async with latency.span("cache.probe"):
                            probed_dom = await _probe_cache_keys(s, unique_domain_keys, cfg)
                        for du, (cached_dom, _src, canonical_dk) in zip(dom_users, probed_dom):
                            dk = du["username"]
                            if isinstance(cached_dom, dict):
                                effective_dk_pkey = canonical_dk if canonical_dk is not None else dk
                                dom_ud["users"][effective_dk_pkey] = cached_dom
                                dom_u2p[dk] = effective_dk_pkey
                            else:
                                backend_dom_users.append(du)
                        dom_err: str | bool = False
                        if backend_dom_users:
                            dom_ud, dom_u2p, dom_err = await _run_queries_wc(
                                s, "", False, backend_dom_users, dom_ud, dom_u2p, cfg, wildcard=True
                            )
                            if isinstance(dom_err, str):
                                settings_errors.append(f"wildcard query failed: {dom_err}")
                            elif not direct_failed:
                                # A wildcard answer found while a direct query failed must not be cached: the
                                # next request would find it, skip the failing query and look complete.
                                pending_cache_writes.append(({"users": dict(dom_ud["users"])}, dict(dom_u2p)))
                        if logger.isEnabledFor(logging.DEBUG):
                            logger.debug(
                                "%s - rspamd wildcard pass done: dom_u2p=%s dom_ud_keys=%s dom_err=%s",
                                s,
                                dom_u2p,
                                list(dom_ud.get("users", {})),
                                dom_err,
                            )
                        # What the successful wildcard queries found is used even when another one failed
                        for addr, domain_keys in addr_to_wks.items():
                            matched_domain_key = next(
                                (dk for dk in domain_keys if dk in dom_u2p and dom_u2p[dk] in dom_ud["users"]), None
                            )
                            if matched_domain_key is not None:
                                wildcard_pkey = dom_u2p[matched_domain_key]
                                logger.debug(
                                    "%s - rspamd wildcard matched: addr=%r domain_key=%r -> pkey=%r",
                                    s,
                                    addr,
                                    matched_domain_key,
                                    wildcard_pkey,
                                )
                                # Store under primary key so settings_data.users is keyed correctly.
                                if wildcard_pkey not in userdata["users"]:
                                    userdata["users"][wildcard_pkey] = dom_ud["users"][wildcard_pkey]
                                user_to_pkey[addr] = wildcard_pkey
                            else:
                                logger.debug(
                                    "%s - rspamd wildcard no match for addr=%r domain_keys=%s", s, addr, addr_to_wks[addr]
                                )

            # Keep only primary-key entries for users that were actually found.
            # This removes alias-keyed copies added by the multi-address attribution
            # fix and any canonical-address entries that differ from the primary key.
            found_primary_keys: set[Any] = {user_to_pkey[addr] for addr in addresses if addr in user_to_pkey}
            userdata["users"] = {k: v for k, v in userdata["users"].items() if k in found_primary_keys}

            if settings_errors and not userdata["users"]:
                logger.error("%s - rspamd settings: %s", s, "; ".join(settings_errors))
                return b"", "text/plain", True
            sd = _build_settings_data(userdata, cfg, user_to_pkey, settings_errors)
            if _identities_ambiguous(userdata["users"], sd, user_to_pkey, raw_addresses, lowercase=lowercase):
                logger.error("%s - rspamd settings: an address would resolve to another user than the rules ran for", s)
                return b"", "text/plain", True

            # Resolve rcpt query addresses to the primary keys used in userdata["users"].
            # This handles cases where the backend primary_key differs from the query address
            # (e.g. LDAP primary_key: uid, or a normalised mail attribute value).
            rcpt_primary_keys = [user_to_pkey.get(r, r) for r in rspamd_req.rcpts]
            computed = _compute_rcpt_settings(userdata, rcpt_primary_keys, cfg)
            fired_rules: list[str] = computed.pop("fired_rules", [])
            if sd:
                sd["profile"] = {"applied_rules": fired_rules}
            elif fired_rules:
                sd = {"profile": {"applied_rules": fired_rules}}
            reply = RspamdSettingsResponse(
                **computed,
                settings_data=sd,
                settings_error=settings_errors,
            )
            reply_dict = reply.model_dump(exclude_none=True)
            body, ctype = _serialize_body(reply_dict, fmt)
            for written_userdata, written_user_to_pkey in pending_cache_writes:
                await cache.set_cache(s, written_userdata, written_user_to_pkey, cfg)
            if settings_errors:
                logger.error("%s - rspamd settings are incomplete: %s", s, "; ".join(settings_errors))
                return body, ctype, False
            cache.set_response(response_cache_key, (body, ctype), cfg)
            return body, ctype, False

        request_timeout = float(cfg.get("xspct_db_request_timeout", 0))
        try:
            result, timed_out = await _run_with_queues(
                self.request.app,
                s,
                _rs_task(),
                request_timeout,
            )
        except _ServiceOverloaded:
            return _log_response(s, web.Response(status=503, text="503 Service Overloaded"))

        if timed_out:
            return _log_response(s, web.Response(status=504, text="504 Request Timeout"))

        result_body, result_ctype, backend_failed = result
        if backend_failed:
            return _log_response(s, web.Response(status=503, text="503 Backend Unavailable"))
        return _log_response(
            s,
            web.Response(
                body=result_body,
                content_type=result_ctype,
                headers={"Connection": "Keep-Alive"},
            ),
        )


# ---------------------------------------------------------------------------
# Route registration
# ---------------------------------------------------------------------------


def setup_routes(app: web.Application) -> None:
    """Register all route views on *app*."""
    _routes: list[tuple[str, type]] = [
        ("/", HealthView),
        ("/ping", PingView),
        ("/ping/", PingView),
        ("/v1/query/{user}", QueryView),
        ("/v1/query/{user}/", QueryView),
        ("/query/v1/{user}", QueryView),
        ("/query/v1/{user}/", QueryView),
        ("/v1/query-json", QueryJsonView),
        ("/v1/query-json/", QueryJsonView),
        ("/query-json/v1", QueryJsonView),
        ("/query-json/v1/", QueryJsonView),
        ("/v1/rspamd-settings", RspamdSettingsView),
        ("/v1/rspamd-settings/", RspamdSettingsView),
        ("/rspamd-settings/v1", RspamdSettingsView),
        ("/rspamd-settings/v1/", RspamdSettingsView),
    ]
    for path, view in _routes:
        logger.debug("registering route: %s → %s", path, view.__name__)
        app.router.add_view(path, view)
