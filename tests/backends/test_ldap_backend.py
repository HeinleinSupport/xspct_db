# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Tests for the LDAP backend using mocked bonsai."""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from xspct_db import stats
from xspct_db.backends import ldap_backend

# ---------------------------------------------------------------------------
# Shared config
# ---------------------------------------------------------------------------

LDAP_CFG: dict[str, Any] = {
    "xspct_db_key_translation": {},
    "xspct_db_value_split": {},
    "xspct_db_queries": {
        "ldap_users": {
            "db_type": "ldap",
            "server": "ldap://localhost",
            "bind_dn": "cn=admin,dc=example,dc=com",
            "bind_dn_pw": "secret",
            "base_dn": "ou=users,dc=example,dc=com",
            "search_filter": "(mail=alice@mailexample.test)",
            "primary_key": "mail",
            "attr_list": ["mail", "uid"],
        }
    },
    "xspct_db_ldap_pool_minconn": 2,
    "xspct_db_ldap_pool_maxconn": 20,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bonsai_mock() -> MagicMock:
    """Return a minimal mock of the bonsai module."""
    mock = MagicMock()
    # Make LDAPError and AuthenticationError actual Exception subclasses so
    # they work as exception types in except clauses.
    mock.errors = MagicMock()
    mock.errors.LDAPError = type("LDAPError", (Exception,), {})
    mock.errors.TimeoutError = type("TimeoutError", (mock.errors.LDAPError,), {})
    mock.errors.ConnectionError = type("ConnectionError", (mock.errors.LDAPError,), {})
    mock.errors.ClosedConnection = type("ClosedConnection", (mock.errors.LDAPError,), {})
    mock.errors.AuthenticationError = type("AuthenticationError", (Exception,), {})
    mock.escape_filter_exp = lambda s: s
    return mock


def _make_pool(conn: AsyncMock) -> MagicMock:
    """Return a mock pool whose spawn() context manager yields *conn*."""
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.spawn.return_value = cm
    return pool


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_pools():
    ldap_backend._pools.clear()
    yield
    ldap_backend._pools.clear()


@pytest.fixture(autouse=True)
def reset_stats():
    stats.reset()


# ---------------------------------------------------------------------------
# Tests – query()
# ---------------------------------------------------------------------------


async def test_query_bonsai_not_installed():
    """query() returns a 500 error string when bonsai cannot be imported."""
    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", None)
        mp.setitem(sys.modules, "bonsai.asyncio", None)
        _, _, error = await ldap_backend.query(
            "s",
            "ldap_users",
            [{"username": "alice@mailexample.test"}],
            {"users": {}},
            {},
            LDAP_CFG,
        )
    assert isinstance(error, str) and "500" in error


async def test_query_invalid_query_name():
    """query() returns 500 when the query name is absent from config."""
    bonsai_mock = _make_bonsai_mock()
    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        _, _, error = await ldap_backend.query(
            "s",
            "nonexistent",
            [{"username": "alice@mailexample.test"}],
            {"users": {}},
            {},
            LDAP_CFG,
        )
    assert isinstance(error, str) and "500" in error


async def test_query_pool_not_initialised():
    """query() returns 500 when no pool has been created for the query name."""
    bonsai_mock = _make_bonsai_mock()
    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        _, _, error = await ldap_backend.query(
            "s",
            "ldap_users",
            [{"username": "alice@mailexample.test"}],
            {"users": {}},
            {},
            LDAP_CFG,
        )
    assert isinstance(error, str) and "500" in error


async def test_query_success():
    """query() merges LDAP search results into userdata on success."""
    bonsai_mock = _make_bonsai_mock()
    conn = AsyncMock()
    conn.search = AsyncMock(
        return_value=[
            {"mail": "alice@mailexample.test", "uid": "alice"},
        ]
    )
    ldap_backend._pools["ldap_users"] = _make_pool(conn)

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        result_ud, result_u2p, error = await ldap_backend.query(
            "s",
            "ldap_users",
            [{"username": "alice@mailexample.test"}],
            {"users": {}},
            {},
            LDAP_CFG,
        )

    assert error is False
    assert "alice@mailexample.test" in result_ud["users"]
    assert result_ud["users"]["alice@mailexample.test"]["uid"] == ["alice"]
    assert result_u2p["alice@mailexample.test"] == "alice@mailexample.test"


async def test_query_ldap_error_during_search():
    """LDAPError inside conn.search() is caught; query returns a 500 error."""
    bonsai_mock = _make_bonsai_mock()
    conn = AsyncMock()
    conn.search = AsyncMock(side_effect=bonsai_mock.errors.LDAPError("boom"))
    ldap_backend._pools["ldap_users"] = _make_pool(conn)

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        _, _, error = await ldap_backend.query(
            "s",
            "ldap_users",
            [{"username": "alice@mailexample.test"}],
            {"users": {}},
            {},
            LDAP_CFG,
        )

    assert isinstance(error, str) and "500" in error


async def test_query_connection_error():
    """Exception from pool.spawn() is caught; query returns a 500 error."""
    bonsai_mock = _make_bonsai_mock()
    pool = MagicMock()
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(side_effect=Exception("connection refused"))
    cm.__aexit__ = AsyncMock(return_value=None)
    pool.spawn.return_value = cm
    ldap_backend._pools["ldap_users"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        _, _, error = await ldap_backend.query(
            "s",
            "ldap_users",
            [{"username": "alice@mailexample.test"}],
            {"users": {}},
            {},
            LDAP_CFG,
        )

    assert isinstance(error, str) and "500" in error


# ---------------------------------------------------------------------------
# Tests – create_pools() / close_pools()
# ---------------------------------------------------------------------------


async def test_create_pools_skips_non_ldap_queries():
    """create_pools() ignores queries whose db_type is not 'ldap'."""
    bonsai_mock = _make_bonsai_mock()
    cfg = {**LDAP_CFG, "xspct_db_queries": {"q": {"db_type": "dummy"}}}
    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        await ldap_backend.create_pools(cfg)
    assert ldap_backend._pools == {}


async def test_create_pools_bonsai_not_installed():
    """create_pools() exits silently when bonsai is not importable."""
    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", None)
        mp.setitem(sys.modules, "bonsai.asyncio", None)
        await ldap_backend.create_pools(LDAP_CFG)
    assert ldap_backend._pools == {}


def test_close_pools():
    """close_pools() calls close() on every pool and empties the registry."""
    pool = MagicMock()
    ldap_backend._pools["ldap_users"] = pool
    ldap_backend.close_pools()
    pool.close.assert_called_once()
    assert ldap_backend._pools == {}


async def test_query_multiple_users_batched():
    """Multiple users are combined into a single LDAP search with an OR filter."""
    bonsai_mock = _make_bonsai_mock()
    conn = AsyncMock()
    conn.search = AsyncMock(
        return_value=[
            {"mail": "alice@mailexample.test", "uid": "alice"},
            {"mail": "bob@mailexample.test", "uid": "bob"},
        ]
    )
    ldap_backend._pools["ldap_users"] = _make_pool(conn)

    cfg_with_replace = {
        **LDAP_CFG,
        "xspct_db_queries": {
            "ldap_users": {
                **LDAP_CFG["xspct_db_queries"]["ldap_users"],
                "search_filter": "(mail=%u)",
                "search_filter_replace": {"%u": "username"},
            }
        },
    }
    users = [
        {
            "username": "alice@mailexample.test",
            "address": "alice@mailexample.test",
            "userpart": "alice",
            "domain": "mailexample.test",
        },
        {
            "username": "bob@mailexample.test",
            "address": "bob@mailexample.test",
            "userpart": "bob",
            "domain": "mailexample.test",
        },
    ]

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        ud, u2p, error = await ldap_backend.query(
            "s",
            "ldap_users",
            users,
            {"users": {}},
            {},
            cfg_with_replace,
        )

    assert error is False
    # Only ONE search() call regardless of user count.
    conn.search.assert_called_once()
    filter_arg = conn.search.call_args[1]["filter_exp"]
    assert filter_arg.startswith("(|")
    assert "alice@mailexample.test" in filter_arg
    assert "bob@mailexample.test" in filter_arg
    assert "alice@mailexample.test" in ud["users"]
    assert "bob@mailexample.test" in ud["users"]


# ---------------------------------------------------------------------------
# Tests – third attribution fallback (frag_values)
# ---------------------------------------------------------------------------


async def test_query_attribution_via_frag_values():
    """Third fallback: user is attributed when effective_username appears in frag_values.

    For LDAP, frag_values is derived from query_values (= effective_username),
    so this fallback is a safety-net duplicate of the first check.  The test
    verifies that a row whose primary-key differs from both the input username
    and every effective_username is still correctly attributed when the input
    username appears somewhere in the row's attribute values (triggering the
    first OR third fallback path).
    """
    bonsai_mock = _make_bonsai_mock()
    conn = AsyncMock()
    # Row: primary key is different from the input username, but the input
    # username appears in a secondary attribute (mailLocalAddress), so the
    # first fallback (effective_username in row_values) fires.
    conn.search = AsyncMock(
        return_value=[
            {"mail": "cr-primary@mailexample.test", "mailLocalAddress": "cr@mailexample.test"},
        ]
    )
    ldap_backend._pools["ldap_users"] = _make_pool(conn)

    cfg_with_replace = {
        **LDAP_CFG,
        "xspct_db_queries": {
            "ldap_users": {
                **LDAP_CFG["xspct_db_queries"]["ldap_users"],
                "search_filter": "(mailLocalAddress=%u)",
                "search_filter_replace": {"%u": "username"},
                "primary_key": "mail",
            }
        },
    }
    users = [
        {"username": "cr@mailexample.test", "address": "cr@mailexample.test", "userpart": "cr", "domain": "mailexample.test"}
    ]

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        ud, u2p, error = await ldap_backend.query(
            "s",
            "ldap_users",
            users,
            {"users": {}},
            {},
            cfg_with_replace,
        )

    assert error is False
    assert "cr-primary@mailexample.test" in ud["users"]
    assert u2p.get("cr@mailexample.test") == "cr-primary@mailexample.test"


# ---------------------------------------------------------------------------
# Tests – multi-address attribution (alias-in-same-row)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored_local", "competing_local"),
    [("cr", None), ("CR", None), ("CR", "Cr"), ("cr", "CR")],
)
async def test_query_multi_address_attribution_alias_in_row(stored_local, competing_local):
    """Both from-address (primary mail) and rcpt-address (alias) map to the same entry.

    LDAP matches case-insensitively and returns the stored spelling, so rows stored in
    another case are attributed to the queried address too, unless several rows compete
    for it and no exact match exists.
    """
    bonsai_mock = _make_bonsai_mock()
    conn = AsyncMock()
    entries = [
        {
            "mail": f"{local}@mailexample.test",
            "uid": "cr",
            "mailLocalAddress": f"{local}-alias@mailexample.test",
        }
        for local in (stored_local, competing_local)
        if local is not None
    ]
    conn.search = AsyncMock(return_value=entries)
    ldap_backend._pools["ldap_users"] = _make_pool(conn)

    cfg = {
        **LDAP_CFG,
        "xspct_db_queries": {
            "ldap_users": {
                **LDAP_CFG["xspct_db_queries"]["ldap_users"],
                "search_filter": "(|(mail=%u)(mailLocalAddress=%u))",
                "search_filter_replace": {"%u": "username"},
                "primary_key": "mail",
                "attr_list": ["*"],
            }
        },
    }
    users = [
        {"username": "cr@mailexample.test", "address": "cr@mailexample.test", "userpart": "cr", "domain": "mailexample.test"},
        {
            "username": "cr-alias@mailexample.test",
            "address": "cr-alias@mailexample.test",
            "userpart": "cr-alias",
            "domain": "mailexample.test",
        },
    ]

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "bonsai", bonsai_mock)
        mp.setitem(sys.modules, "bonsai.asyncio", bonsai_mock)
        ud, u2p, error = await ldap_backend.query(
            "s",
            "ldap_users",
            users,
            {"users": {}},
            {},
            cfg,
        )

    assert set(ud["users"]) == {entry["mail"] for entry in entries}
    if competing_local and stored_local != "cr":
        assert error == "500 ambiguous LDAP result"
        assert u2p == {}
        return

    assert error is False
    pkey = f"{stored_local}@mailexample.test"
    assert u2p == {"cr@mailexample.test": pkey, "cr-alias@mailexample.test": pkey}


@pytest.mark.parametrize("value", ["a)(uid=*", "*)(|(uid=*", "a\\b", "a\x00b", "(", ")"])
def test_filter_value_is_escaped_by_real_bonsai(value):
    """Filter metacharacters in the user value must never reach the filter unescaped."""
    bonsai = pytest.importorskip("bonsai")
    qc = {"search_filter": "(mail=<U>)", "search_filter_replace": {"<U>": "mail"}}
    result = ldap_backend._build_ldap_filter("s", {"mail": value}, qc, {}, bonsai)
    inner = result[len("(mail=") : -1]
    assert not any(c in inner for c in "()*\x00")
    assert result.count("(") == 1 and result.count(")") == 1
