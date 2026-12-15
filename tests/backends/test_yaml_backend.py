# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Tests for the YAML backend."""

from __future__ import annotations

from typing import Any

from xspct_db.backends.yaml_backend import query


def _cfg(yaml_data: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "xspct_db_key_translation": {},
        "xspct_db_value_split": {},
        "xspct_db_queries": {
            "users": {
                "db_type": "yaml",
                "primary_key": "mail",
                "attr_list": ["*"],
                "search_filter": ["mail", "aliases"],
            }
        },
        "xspct_db_yaml_data": {
            "users": yaml_data
            or {
                "alice@mailexample.test": {
                    "mail": "alice@mailexample.test",
                    "uid": "alice",
                    "aliases": ["a@mailexample.test"],
                },
            }
        },
    }


async def test_yaml_known_user():
    users = [{"username": "alice@mailexample.test"}]
    ud, pkey, err = await query("s", "users", users, {"users": {}}, {}, _cfg())
    assert err is False
    assert len(ud["users"]) == 1


async def test_yaml_unknown_user_returns_empty():
    users = [{"username": "nobody@mailexample.test"}]
    ud, pkey, err = await query("s", "users", users, {"users": {}}, {}, _cfg())
    assert err is False
    assert ud["users"] == {}


async def test_yaml_alias_lookup():
    users = [{"username": "a@mailexample.test"}]
    ud, pkey, err = await query("s", "users", users, {"users": {}}, {}, _cfg())
    assert err is False
    assert len(ud["users"]) == 1


async def test_yaml_scalar_search_filter_lookup():
    cfg = _cfg(
        {
            "alice@mailexample.test": {
                "mail": "alice@mailexample.test",
                "uid": "alice",
                "aliases": ["a@mailexample.test"],
            },
        }
    )
    cfg["xspct_db_queries"]["users"]["search_filter"] = ["uid"]

    users = [{"username": "alice"}]
    ud, pkey, err = await query("s", "users", users, {"users": {}}, {}, cfg)
    assert err is False
    assert len(ud["users"]) == 1
    assert "alice@mailexample.test" in ud["users"]


async def test_yaml_invalid_query_name():
    users = [{"username": "alice@mailexample.test"}]
    _, _, err = await query("s", "nonexistent", users, {"users": {}}, {}, _cfg())
    assert isinstance(err, str) and err.startswith("500")


async def test_yaml_missing_yaml_root_returns_empty():
    """Missing yaml_root key returns empty results without error."""
    cfg = _cfg()
    cfg["xspct_db_yaml_data"] = {}  # data missing entirely
    users = [{"username": "alice@mailexample.test"}]
    ud, _, err = await query("s", "users", users, {"users": {}}, {}, cfg)
    assert err is False
    assert ud["users"] == {}


async def test_yaml_malformed_records_do_not_fail():
    """Non-dict entries, None values and non-string values are tolerated."""
    cfg = _cfg(
        {
            "bad1": "text",
            "bad2": None,
            "bad3": ["x"],
            "ok@mailexample.test": {"mail": 5, "aliases": None, "x": {"a": 1}},
        }
    )
    users = [{"username": "ok@mailexample.test"}, {"username": "5"}]
    _, _, err = await query("s", "users", users, {"users": {}}, {}, cfg)
    assert err is False


async def test_yaml_yaml_root_not_a_mapping():
    cfg = _cfg()
    cfg["xspct_db_yaml_data"] = {"users": ["a", "b"]}
    users = [{"username": "alice@mailexample.test"}]
    ud, _, err = await query("s", "users", users, {"users": {}}, {}, cfg)
    assert err is False
    assert ud["users"] == {}
