# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Tests for the MySQL backend using mocked aiomysql."""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from xspct_db import stats
from xspct_db.backends import mysql_backend

# ---------------------------------------------------------------------------
# Shared config
# ---------------------------------------------------------------------------

MYSQL_CFG: dict[str, Any] = {
    "xspct_db_key_translation": {},
    "xspct_db_value_split": {},
    "xspct_db_queries": {
        "mysql_users": {
            "db_type": "mysql",
            "server": "127.0.0.1",
            "port": 3306,
            "user": "test",
            "password": "test",
            "database": "testdb",
            "primary_key": "uid",
            "query": 'SELECT uid, mail FROM users WHERE uid="%u"',
            "query_replace": {"%u": "username"},
        }
    },
    "xspct_db_mysql_pool_minconn": 1,
    "xspct_db_mysql_pool_maxconn": 5,
}

_USER_A = {
    "username": "alice@mailexample.test",
    "address": "alice@mailexample.test",
    "userpart": "alice",
    "domain": "mailexample.test",
}
_USER_B = {
    "username": "bob@mailexample.test",
    "address": "bob@mailexample.test",
    "userpart": "bob",
    "domain": "mailexample.test",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_aiomysql_mock() -> MagicMock:
    mock = MagicMock()
    mock.Error = type("Error", (Exception,), {})
    mock.DictCursor = MagicMock()
    return mock


def _make_pool(cursor_results: list[dict]) -> tuple[MagicMock, MagicMock]:
    """Return ``(pool, cursor_mock)`` where ``cursor_mock.fetchall`` returns *cursor_results*."""
    cursor = AsyncMock()
    cursor.execute = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=cursor_results)
    cursor.description = ()

    cursor_cm = AsyncMock()
    cursor_cm.__aenter__ = AsyncMock(return_value=cursor)
    cursor_cm.__aexit__ = AsyncMock(return_value=None)

    conn = AsyncMock()
    conn.cursor = MagicMock(return_value=cursor_cm)

    conn_cm = AsyncMock()
    conn_cm.__aenter__ = AsyncMock(return_value=conn)
    conn_cm.__aexit__ = AsyncMock(return_value=None)

    pool = MagicMock()
    pool.acquire = MagicMock(return_value=conn_cm)
    return pool, cursor


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_pools():
    mysql_backend._pools.clear()
    yield
    mysql_backend._pools.clear()


@pytest.fixture(autouse=True)
def reset_stats():
    stats.reset()


# ---------------------------------------------------------------------------
# Tests – error paths
# ---------------------------------------------------------------------------


async def test_query_aiomysql_not_installed():
    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", None)
        _, _, error = await mysql_backend.query("s", "mysql_users", [_USER_A], {"users": {}}, {}, MYSQL_CFG)
    assert isinstance(error, str) and "500" in error


async def test_query_invalid_query_name():
    aiomysql_mock = _make_aiomysql_mock()
    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        _, _, error = await mysql_backend.query("s", "nonexistent", [_USER_A], {"users": {}}, {}, MYSQL_CFG)
    assert isinstance(error, str) and "500" in error


async def test_query_pool_not_initialised():
    aiomysql_mock = _make_aiomysql_mock()
    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        _, _, error = await mysql_backend.query("s", "mysql_users", [_USER_A], {"users": {}}, {}, MYSQL_CFG)
    assert isinstance(error, str) and "500" in error


async def test_query_mysql_error_returns_500():
    """aiomysql.Error during execute() is caught and returns a 500 error."""
    aiomysql_mock = _make_aiomysql_mock()

    cursor = AsyncMock()
    cursor.execute = AsyncMock(side_effect=aiomysql_mock.Error("boom"))
    cursor.description = ()
    cursor_cm = AsyncMock()
    cursor_cm.__aenter__ = AsyncMock(return_value=cursor)
    cursor_cm.__aexit__ = AsyncMock(return_value=None)
    conn = AsyncMock()
    conn.cursor = MagicMock(return_value=cursor_cm)
    conn_cm = AsyncMock()
    conn_cm.__aenter__ = AsyncMock(return_value=conn)
    conn_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=conn_cm)
    mysql_backend._pools["mysql_users"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        _, _, error = await mysql_backend.query("s", "mysql_users", [_USER_A], {"users": {}}, {}, MYSQL_CFG)

    assert isinstance(error, str) and "500" in error


# ---------------------------------------------------------------------------
# Tests – single user (baseline)
# ---------------------------------------------------------------------------


async def test_query_single_user_merges_result():
    """Single user: execute called once, result merged, user_to_pkey set."""
    aiomysql_mock = _make_aiomysql_mock()
    pool, cursor = _make_pool([{"uid": "alice@mailexample.test", "mail": "alice@mailexample.test"}])
    mysql_backend._pools["mysql_users"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        ud, u2p, error = await mysql_backend.query("s", "mysql_users", [_USER_A], {"users": {}}, {}, MYSQL_CFG)

    assert error is False
    cursor.execute.assert_called_once()
    assert "alice@mailexample.test" in ud["users"]
    assert u2p["alice@mailexample.test"] == "alice@mailexample.test"


async def test_query_single_user_params_correct():
    """Single user: the SQL param contains the username value."""
    aiomysql_mock = _make_aiomysql_mock()
    pool, cursor = _make_pool([{"uid": "alice@mailexample.test", "mail": "alice@mailexample.test"}])
    mysql_backend._pools["mysql_users"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        await mysql_backend.query("s", "mysql_users", [_USER_A], {"users": {}}, {}, MYSQL_CFG)

    _, params = cursor.execute.call_args[0]
    assert "alice@mailexample.test" in params


# ---------------------------------------------------------------------------
# Tests – multi-user batching
# ---------------------------------------------------------------------------


async def test_query_multiple_users_single_execute():
    """Two users produce exactly one execute() call."""
    aiomysql_mock = _make_aiomysql_mock()
    pool, cursor = _make_pool(
        [
            {"uid": "alice@mailexample.test", "mail": "alice@mailexample.test"},
            {"uid": "bob@mailexample.test", "mail": "bob@mailexample.test"},
        ]
    )
    mysql_backend._pools["mysql_users"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        ud, u2p, error = await mysql_backend.query("s", "mysql_users", [_USER_A, _USER_B], {"users": {}}, {}, MYSQL_CFG)

    assert error is False
    cursor.execute.assert_called_once()
    sql, params = cursor.execute.call_args[0]
    assert " OR " in sql
    assert "alice@mailexample.test" in params
    assert "bob@mailexample.test" in params
    assert "alice@mailexample.test" in ud["users"]
    assert "bob@mailexample.test" in ud["users"]


async def test_query_multiple_users_user_to_pkey():
    """user_to_pkey is correctly set for each input user after a batch query."""
    aiomysql_mock = _make_aiomysql_mock()
    pool, cursor = _make_pool(
        [
            {"uid": "alice@mailexample.test", "mail": "alice@mailexample.test"},
            {"uid": "bob@mailexample.test", "mail": "bob@mailexample.test"},
        ]
    )
    mysql_backend._pools["mysql_users"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        ud, u2p, error = await mysql_backend.query("s", "mysql_users", [_USER_A, _USER_B], {"users": {}}, {}, MYSQL_CFG)

    assert error is False
    # Each input user's orig_username maps to their result pk.
    assert u2p.get("alice@mailexample.test") == "alice@mailexample.test"
    assert u2p.get("bob@mailexample.test") == "bob@mailexample.test"


async def test_query_no_results_returns_empty_userdata():
    """Query returning no rows leaves userdata empty."""
    aiomysql_mock = _make_aiomysql_mock()
    pool, cursor = _make_pool([])
    mysql_backend._pools["mysql_users"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        ud, u2p, error = await mysql_backend.query("s", "mysql_users", [_USER_A, _USER_B], {"users": {}}, {}, MYSQL_CFG)

    assert error is False
    assert ud["users"] == {}
    assert u2p == {}


# ---------------------------------------------------------------------------
# Tests – wildcard / catch-all attribution (third fallback)
# ---------------------------------------------------------------------------

# Config whose WHERE includes a domain wildcard param: "@domain.tld".
_WILDCARD_CFG: dict[str, Any] = {
    "xspct_db_key_translation": {},
    "xspct_db_value_split": {},
    "xspct_db_queries": {
        "mysql_wc": {
            "db_type": "mysql",
            "server": "127.0.0.1",
            "port": 3306,
            "user": "test",
            "password": "test",
            "database": "testdb",
            "primary_key": "uid",
            # WHERE produces params [username, username, @domain] per user.
            "query": "SELECT destination AS uid, email AS mailLocalAddress"
            ' FROM view_aliases WHERE (destination="%u" OR email="%u" OR email="@%d")',
            "query_replace": {"%u": "username", "%d": "domain"},
        }
    },
}

_USER_WILDCARD = {
    "username": "cr@mailexample.test",
    "address": "cr@mailexample.test",
    "userpart": "cr",
    "domain": "mailexample.test",
}


async def test_query_wildcard_catchall_attribution():
    """Third fallback: row matched by a domain wildcard param is attributed correctly.

    The result row has uid=cr-primary@mailexample.test and mailLocalAddress=@mailexample.test.
    Neither the effective username (cr@mailexample.test) nor the pk field value
    (cr-primary@mailexample.test) appear as a key in effective_to_user, so the first two
    attribution fallbacks miss.  The third fallback detects that the frag
    param @mailexample.test is present in the row values and correctly attributes
    the row to user cr@mailexample.test, setting
    user_to_pkey["cr@mailexample.test"] = "cr-primary@mailexample.test".
    """
    aiomysql_mock = _make_aiomysql_mock()
    # Row: the catch-all alias maps @mailexample.test → cr-primary@mailexample.test.
    pool, cursor = _make_pool(
        [
            {"uid": "cr-primary@mailexample.test", "mailLocalAddress": "@mailexample.test"},
        ]
    )
    mysql_backend._pools["mysql_wc"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        ud, u2p, error = await mysql_backend.query("s", "mysql_wc", [_USER_WILDCARD], {"users": {}}, {}, _WILDCARD_CFG)

    assert error is False
    # The row must be merged under its primary key.
    assert "cr-primary@mailexample.test" in ud["users"]
    # The input username must map to the resolved primary key.
    assert u2p.get("cr@mailexample.test") == "cr-primary@mailexample.test"


async def test_query_wildcard_catchall_multiple_users():
    """Third fallback works correctly when multiple users are batched.

    Only the user whose domain param matches the catch-all row should be
    attributed; the other user (with no matching row) must not appear in
    user_to_pkey.
    """
    _USER_OTHER = {
        "username": "test@other.mailexample.test",
        "address": "test@other.mailexample.test",
        "userpart": "test",
        "domain": "other.mailexample.test",
    }
    aiomysql_mock = _make_aiomysql_mock()
    pool, cursor = _make_pool(
        [
            {"uid": "cr-primary@mailexample.test", "mailLocalAddress": "@mailexample.test"},
        ]
    )
    mysql_backend._pools["mysql_wc"] = pool

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        ud, u2p, error = await mysql_backend.query(
            "s", "mysql_wc", [_USER_OTHER, _USER_WILDCARD], {"users": {}}, {}, _WILDCARD_CFG
        )

    assert error is False
    assert u2p.get("cr@mailexample.test") == "cr-primary@mailexample.test"
    assert "test@other.mailexample.test" not in u2p


# ---------------------------------------------------------------------------
# Tests – multi-address attribution (alias-in-same-row)
# ---------------------------------------------------------------------------


async def test_query_multi_address_attribution_alias_in_row():
    """Both from-address (primary mail) and rcpt-address (alias column) resolve from one row.

    Scenario: querying alice@mailexample.test (from) and alias@mailexample.test (rcpt).
    MySQL returns one row where uid=alice@mailexample.test and aliases=alias@mailexample.test.
    Both addresses must appear in user_to_pkey so the rules engine can look up the rcpt.
    """
    alias_cfg: dict[str, Any] = {
        **MYSQL_CFG,
        "xspct_db_queries": {
            "mysql_users": {
                **MYSQL_CFG["xspct_db_queries"]["mysql_users"],
                "primary_key": "uid",
                "query": "SELECT uid, aliases FROM users WHERE uid=%s OR aliases=%s",
                "query_replace": None,
                "where_params": ["username", "username"],
            }
        },
    }
    aiomysql_mock = _make_aiomysql_mock()
    pool, cursor = _make_pool([{"uid": "alice@mailexample.test", "aliases": "alias@mailexample.test"}])
    mysql_backend._pools["mysql_users"] = pool

    users = [
        {
            "username": "alice@mailexample.test",
            "address": "alice@mailexample.test",
            "userpart": "alice",
            "domain": "mailexample.test",
        },
        {
            "username": "alias@mailexample.test",
            "address": "alias@mailexample.test",
            "userpart": "alias",
            "domain": "mailexample.test",
        },
    ]

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", aiomysql_mock)
        ud, u2p, error = await mysql_backend.query("s", "mysql_users", users, {"users": {}}, {}, alias_cfg)

    assert error is False
    # Primary address attributed directly.
    assert u2p.get("alice@mailexample.test") == "alice@mailexample.test"
    # Alias address must also be attributed to the same primary key.
    assert u2p.get("alias@mailexample.test") == "alice@mailexample.test"
    # User is stored only under its primary key; re-keying for responses is the
    # responsibility of the route handler, not the backend.
    assert "alice@mailexample.test" in ud["users"]
    assert "alias@mailexample.test" not in ud["users"]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([{"uid": "Alice@mailexample.test"}], {"alice@mailexample.test": "Alice@mailexample.test"}),
        (
            [{"uid": "alice@mailexample.test"}, {"uid": "ALICE@mailexample.test"}],
            {"alice@mailexample.test": "alice@mailexample.test"},
        ),
        ([{"uid": "Alice@mailexample.test"}, {"uid": "ALICE@mailexample.test"}], None),
    ],
)
async def test_query_attributes_rows_matched_in_another_case(rows, expected):
    """A case-insensitive collation returns the stored spelling; it still belongs to the queried address.

    An exact match wins over a case variant, and several case variants without an exact one are an error.
    """
    cfg: dict[str, Any] = {
        **MYSQL_CFG,
        "xspct_db_queries": {
            "mysql_users": {
                **MYSQL_CFG["xspct_db_queries"]["mysql_users"],
                "primary_key": "uid",
                "query": "SELECT uid FROM users WHERE uid=%s",
                "query_replace": None,
                "where_params": ["username"],
            }
        },
    }
    pool, _cursor = _make_pool(rows)
    mysql_backend._pools["mysql_users"] = pool
    users = [
        {
            "username": "alice@mailexample.test",
            "address": "alice@mailexample.test",
            "userpart": "alice",
            "domain": "mailexample.test",
        }
    ]

    with pytest.MonkeyPatch().context() as mp:
        mp.setitem(sys.modules, "aiomysql", _make_aiomysql_mock())
        ud, u2p, error = await mysql_backend.query("s", "mysql_users", users, {"users": {}}, {}, cfg)

    if expected is None:
        assert error == "500 ambiguous MySQL result"
        assert u2p == {}
    else:
        assert error is False
        assert u2p == expected
    assert set(ud["users"]) == {row["uid"] for row in rows}


@pytest.mark.parametrize("value", ["'", "a' OR '1'='1", "%", ";", "-- x", "a\x00b", "\\"])
def test_sql_fragment_values_only_become_parameters(value):
    """Hostile values must end up in the parameter list, never in the SQL text."""
    qc = {"query": "SELECT * FROM t WHERE mail = '<U>'", "query_replace": {"<U>": "mail"}}
    sql, params = mysql_backend._build_sql_fragment("s", "mail = '<U>'", {"mail": value}, qc, {})
    assert sql == "mail = %s"
    assert params == [value]
