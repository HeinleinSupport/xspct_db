# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Tests for aiohttp HTTP routes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from aiohttp import encode_basic_auth
from multidict import CIMultiDict

from xspct_db import cache as xcache
from xspct_db import config
from xspct_db.server import create_app

# ---------------------------------------------------------------------------
# Health / utility
# ---------------------------------------------------------------------------


async def test_health_endpoint(app_client):
    resp = await app_client.get("/")
    assert resp.status == 200
    text = await resp.text()
    assert "Hello" in text


async def test_ping_endpoint(app_client):
    resp = await app_client.get("/ping")
    assert resp.status == 200
    assert await resp.text() == "Pong"


async def test_metrics_key_does_not_open_the_query_api(base_cfg, aiohttp_client):
    base_cfg["xspct_db_metrics_enabled"] = True
    client = await aiohttp_client(create_app(base_cfg))
    metrics_key = {"X-Api-Key": "metrics-key"}
    assert (await client.get("/metrics", headers=metrics_key)).status == 200
    assert (await client.get("/v1/query/alice@mailexample.test", headers=metrics_key)).status == 401
    resp = await client.post("/v1/query-json", json={"users": ["alice@mailexample.test"]}, headers=metrics_key)
    assert resp.status == 401


async def test_unencodable_metrics_key_does_not_turn_scrapes_into_errors(tmp_path, base_cfg, aiohttp_client):
    """A lone-surrogate key from YAML is dropped; the valid key keeps working."""
    path = tmp_path / "xspct-db.yml"
    path.write_text('xspct_db_metrics_enabled: true\nxspct_db_metrics_api_key: ["\\ud800", "good-key"]\n')
    loaded = config.load(str(path))
    cfg = {**base_cfg, **{k: loaded[k] for k in ("xspct_db_metrics_enabled", "xspct_db_metrics_api_key")}}
    client = await aiohttp_client(create_app(cfg))
    assert (await client.get("/metrics", headers={"X-Api-Key": "good-key"})).status == 200
    assert (await client.get("/metrics", headers={"X-Api-Key": "other"})).status == 401


async def test_metrics_key_header_follows_configuration_and_ignores_case(base_cfg, aiohttp_client):
    base_cfg["xspct_db_metrics_enabled"] = True
    base_cfg["xspct_db_api_header"] = "X-Custom-Key"
    client = await aiohttp_client(create_app(base_cfg))
    assert (await client.get("/metrics", headers={"x-custom-key": "metrics-key"})).status == 200
    assert (await client.get("/metrics", headers={"X-Api-Key": "metrics-key"})).status == 401


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ([("X-Api-Key", "wrong"), ("X-Api-Key", "metrics-key")], 401),
        ([("X-Api-Key", "metrics-key"), ("X-Api-Key", "wrong")], 200),
    ],
)
async def test_metrics_duplicate_key_headers_use_the_first_value(base_cfg, aiohttp_client, headers, status):
    base_cfg["xspct_db_metrics_enabled"] = True
    client = await aiohttp_client(create_app(base_cfg))
    assert (await client.get("/metrics", headers=CIMultiDict(headers))).status == status


async def test_malformed_metrics_credentials_from_yaml_keep_the_endpoint_closed(tmp_path, base_cfg, aiohttp_client):
    """YAML that could be coerced into credentials must not open /metrics."""
    path = tmp_path / "xspct-db.yml"
    path.write_text(
        "xspct_db_metrics_enabled: true\n"
        "xspct_db_metrics_api_key: 12345\n"
        "xspct_db_metrics_auth:\n"
        "  basic_auth_users:\n"
        "    monitor: ~\n"
        "    7: secret\n"
    )
    loaded = config.load(str(path))
    cfg = {**base_cfg}
    for key in ("xspct_db_metrics_enabled", "xspct_db_metrics_api_key", "xspct_db_metrics_auth"):
        cfg[key] = loaded[key]
    client = await aiohttp_client(create_app(cfg))

    assert (await client.get("/metrics")).status == 401
    assert (await client.get("/metrics", headers={"X-Api-Key": "12345"})).status == 401
    assert (await client.get("/metrics", headers={"Authorization": encode_basic_auth("monitor", "None")})).status == 401
    assert (await client.get("/metrics", headers={"Authorization": encode_basic_auth("7", "secret")})).status == 401


async def test_metrics_requires_authentication(base_cfg, aiohttp_client):
    base_cfg["xspct_db_metrics_enabled"] = True
    app = create_app(base_cfg)
    client = await aiohttp_client(app)

    assert (await client.get("/metrics")).status == 401
    # The key for the query endpoints is not accepted on /metrics.
    assert (await client.get("/metrics", headers={"X-Api-Key": "test-key"})).status == 401

    resp = await client.get("/metrics", headers={"X-Api-Key": "metrics-key"})
    assert resp.status == 200
    text = await resp.text()
    assert "xspct_db_requests_total" in text


# ---------------------------------------------------------------------------
# /v1/query/{user}
# ---------------------------------------------------------------------------


async def test_query_missing_api_key(app_client):
    resp = await app_client.get("/v1/query/user@mailexample.test")
    assert resp.status == 401


async def test_query_wrong_api_key(app_client):
    resp = await app_client.get("/v1/query/user@mailexample.test", headers={"X-Api-Key": "wrong"})
    assert resp.status == 401


async def test_query_dummy_backend(app_client):
    resp = await app_client.get("/v1/query/user@mailexample.test", headers={"X-Api-Key": "test-key"})
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "users" in data


# ---------------------------------------------------------------------------
# /v1/query/{user} with YAML backend
# ---------------------------------------------------------------------------


async def test_query_yaml_known_user(yaml_app_client):
    resp = await yaml_app_client.get("/v1/query/alice@mailexample.test", headers={"X-Api-Key": "test-key"})
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "alice@mailexample.test" in data["users"] or any("alice" in str(v) for v in data["users"].values())


async def test_query_yaml_unknown_user_returns_empty(yaml_app_client):
    resp = await yaml_app_client.get("/v1/query/nobody@mailexample.test", headers={"X-Api-Key": "test-key"})
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["users"] == {}


async def test_query_alias_lookup(yaml_app_client):
    """Query by alias should resolve to the canonical user."""
    resp = await yaml_app_client.get("/v1/query/a@mailexample.test", headers={"X-Api-Key": "test-key"})
    assert resp.status == 200


# ---------------------------------------------------------------------------
# /v1/rspamd-settings
# ---------------------------------------------------------------------------


async def test_rspamd_settings_auth_required(app_client):
    resp = await app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({}),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status == 401


async def test_rspamd_settings_valid(app_client):
    resp = await app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "actions" in data
    assert "flags" in data


async def test_rspamd_settings_empty_body_has_settings_data(app_client):
    resp = await app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "settings_data" in data
    assert data["settings_data"] == {}


async def test_rspamd_settings_with_body(yaml_app_client):
    """from + rcpts addresses are looked up and returned in settings_data."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps(
            {
                "uid": "abc123",
                "from": "alice@mailexample.test",
                "rcpts": ["nobody@mailexample.test"],
            }
        ),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "settings_data" in data
    # alice should be found; nobody should not appear or be empty
    extra = data["settings_data"]
    assert "users" in extra
    assert any("alice" in str(v) for v in extra["users"].values())


async def test_rspamd_settings_deduplication(yaml_app_client):
    """Sender appearing in rcpts is only looked up once."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps(
            {
                "from": "alice@mailexample.test",
                "rcpts": ["alice@mailexample.test", "nobody@mailexample.test"],
            }
        ),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    # alice must appear at most once in settings_data
    alice_keys = [k for k in data["settings_data"].get("users", {}) if "alice" in k]
    assert len(alice_keys) <= 1


async def test_query_json_python_repr_body_returns_400(app_client):
    """Python-literal bodies are rejected; only JSON/msgpack are accepted."""
    resp = await app_client.post(
        "/v1/query-json",
        data="{'users': ['alice@mailexample.test']}",
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 400


async def test_rspamd_settings_malformed_json_returns_400(app_client):
    """Malformed non-empty JSON bodies return 400 Bad Request."""
    resp = await app_client.post(
        "/v1/rspamd-settings",
        data='{"from": ',
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 400


# ---------------------------------------------------------------------------
# Response cache integration tests
# ---------------------------------------------------------------------------


async def test_query_json_response_cache_hit(response_cache_app_client):
    """Second identical POST /v1/query-json is served from the response cache."""
    from xspct_db import stats as xstats

    payload = json.dumps({"users": ["alice@mailexample.test"]})
    headers = {"Content-Type": "application/json", "X-Api-Key": "test-key"}

    resp1 = await response_cache_app_client.post("/v1/query-json", data=payload, headers=headers)
    assert resp1.status == 200

    resp2 = await response_cache_app_client.post("/v1/query-json", data=payload, headers=headers)
    assert resp2.status == 200
    assert xstats.stats["response_cache_hits"] == 1
    assert json.loads(await resp1.text()) == json.loads(await resp2.text())


HEADERS = {"Content-Type": "application/json", "X-Api-Key": "test-key"}


@pytest.fixture
async def failing_client(yaml_cfg, aiohttp_client):
    """A YAML backend that finds alice, plus a second query that always fails; the response cache is on."""
    from xspct_db import stats as xstats

    xstats.reset()
    xcache._response_cache_clear()
    cfg = dict(yaml_cfg)
    cfg["xspct_db_queries"] = {**yaml_cfg["xspct_db_queries"], "broken": {"db_type": "error"}}
    cfg["xspct_db_response_cache"] = {"enabled": True, "expire": 10, "max_entries": 1000}
    return await aiohttp_client(create_app(cfg))


@pytest.fixture
async def broken_client(base_cfg, aiohttp_client):
    """Every query fails; the response cache is on."""
    from xspct_db import stats as xstats

    xstats.reset()
    xcache._response_cache_clear()
    cfg = dict(base_cfg)
    cfg["xspct_db_queries"] = {"broken": {"db_type": "error"}}
    cfg["xspct_db_response_cache"] = {"enabled": True, "expire": 10, "max_entries": 1000}
    return await aiohttp_client(create_app(cfg))


async def test_rspamd_settings_backend_down_is_a_503_and_not_cached(broken_client):
    payload = json.dumps({"from": "alice@mailexample.test", "rcpts": ["bob@mailexample.test"]})
    for _ in range(2):
        resp = await broken_client.post("/v1/rspamd-settings", data=payload, headers=HEADERS)
        assert resp.status == 503
    from xspct_db import stats as xstats

    assert xstats.stats["response_cache_hits"] == 0


async def test_rspamd_settings_partial_failure_reports_settings_error_and_is_not_cached(failing_client):
    payload = json.dumps({"from": "alice@mailexample.test", "rcpts": ["alice@mailexample.test"]})
    for _ in range(2):
        resp = await failing_client.post("/v1/rspamd-settings", data=payload, headers=HEADERS)
        assert resp.status == 200
        data = json.loads(await resp.text())
        assert data["settings_error"]
        assert "500 raise custom error" in data["settings_error"][0]
    from xspct_db import stats as xstats

    assert xstats.stats["response_cache_hits"] == 0


async def test_rspamd_settings_success_has_no_settings_error(yaml_app_client):
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings", data=json.dumps({"rcpts": ["alice@mailexample.test"]}), headers=HEADERS
    )
    assert json.loads(await resp.text())["settings_error"] == []


async def test_rspamd_settings_looks_up_mime_sender_and_user(yaml_app_client):
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"from": "", "from-mime": "alice@mailexample.test", "user": "bob@mailexample.test", "rcpts": []}),
        headers=HEADERS,
    )
    users = json.loads(await resp.text())["settings_data"]["users"]
    assert set(users) == {"alice@mailexample.test", "bob@mailexample.test"}


async def test_rspamd_settings_user_that_is_no_address_is_not_looked_up(yaml_cfg, aiohttp_client):
    from xspct_db import stats as xstats

    xstats.reset()
    cfg = dict(yaml_cfg)
    # A user entry named like the login exists, so a lookup of "alice" would find it.
    cfg["xspct_db_yaml_data"] = {"users": {"alice": {"mail": "alice", "uid": "alice"}}}
    client = await aiohttp_client(create_app(cfg))
    resp = await client.post("/v1/rspamd-settings", data=json.dumps({"user": "alice", "rcpts": []}), headers=HEADERS)
    assert json.loads(await resp.text())["settings_data"] == {}
    # The same entry is found when "alice" is asked for as a recipient.
    resp = await client.post("/v1/rspamd-settings", data=json.dumps({"rcpts": ["alice"]}), headers=HEADERS)
    assert "alice" in json.loads(await resp.text())["settings_data"]["users"]


async def test_rspamd_settings_alias_lists_have_no_duplicates(yaml_cfg, aiohttp_client):
    from xspct_db import stats as xstats

    xstats.reset()
    cfg = dict(yaml_cfg)
    cfg["xspct_db_yaml_data"] = {
        "users": {
            "alice@mailexample.test": {
                "mail": "alice@mailexample.test",
                "aliases": ["a@mailexample.test", "a@mailexample.test"],
            }
        }
    }
    client = await aiohttp_client(create_app(cfg))
    resp = await client.post("/v1/rspamd-settings", data=json.dumps({"rcpts": ["alice@mailexample.test"]}), headers=HEADERS)
    data = json.loads(await resp.text())["settings_data"]
    assert data["users"]["alice@mailexample.test"]["aliases"] == ["a@mailexample.test"]
    assert data["aliases"] == {"a@mailexample.test": "alice@mailexample.test"}


@pytest.mark.parametrize("failing_first", [True, False])
async def test_rspamd_settings_failed_wildcard_query_keeps_what_the_others_found(
    wildcard_yaml_cfg, aiohttp_client, failing_first
):
    from xspct_db import stats as xstats

    xstats.reset()
    healthy = wildcard_yaml_cfg["xspct_db_queries"]
    broken = {"broken": {"db_type": "error", "wildcard_domain_query": True}}
    cfg = dict(wildcard_yaml_cfg)
    cfg["xspct_db_queries"] = {**broken, **healthy} if failing_first else {**healthy, **broken}
    client = await aiohttp_client(create_app(cfg))
    resp = await client.post("/v1/rspamd-settings", data=json.dumps({"rcpts": ["unknown@mailexample.test"]}), headers=HEADERS)
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert any("wildcard query failed" in error for error in data["settings_error"])
    assert "@mailexample.test" in data["settings_data"]["users"]


async def test_rspamd_settings_wildcard_cached_after_a_direct_failure_does_not_hide_it(wildcard_yaml_cfg, aiohttp_client):
    """A wildcard answer found while the direct lookup failed must not satisfy the retry."""
    from xspct_db import stats as xstats

    xstats.reset()
    xcache._local_clear()
    xcache._response_cache_clear()
    cfg = dict(wildcard_yaml_cfg)
    cfg["xspct_db_queries"] = {"broken": {"db_type": "error"}, **wildcard_yaml_cfg["xspct_db_queries"]}
    cfg["xspct_db_local_cache"] = {"enabled": True, "expire": 20, "expire_negative": 20, "max_entries": 100}
    cfg["xspct_db_response_cache"] = {"enabled": True, "expire": 10, "max_entries": 1000}
    client = await aiohttp_client(create_app(cfg))
    payload = json.dumps({"rcpts": ["unknown@mailexample.test"]})
    for _ in range(2):
        resp = await client.post("/v1/rspamd-settings", data=payload, headers=HEADERS)
        assert resp.status == 200
        data = json.loads(await resp.text())
        assert any("user query failed" in error for error in data["settings_error"])
        assert "@mailexample.test" in data["settings_data"]["users"]
    assert xstats.stats["response_cache_hits"] == 0


async def test_rspamd_settings_more_recipients_than_the_limit_are_refused(yaml_cfg, aiohttp_client):
    from xspct_db import stats as xstats

    xstats.reset()
    cfg = dict(yaml_cfg)
    cfg["xspct_db_rspamd_max_rcpts"] = 2
    client = await aiohttp_client(create_app(cfg))
    rcpts = ["a@mailexample.test", "b@mailexample.test", "c@mailexample.test"]
    resp = await client.post("/v1/rspamd-settings", data=json.dumps({"rcpts": rcpts[:2]}), headers=HEADERS)
    assert resp.status == 200
    resp = await client.post("/v1/rspamd-settings", data=json.dumps({"rcpts": rcpts}), headers=HEADERS)
    assert resp.status == 400


async def test_rspamd_settings_keys_are_lowercase_when_switched_on(yaml_cfg, aiohttp_client):
    from xspct_db import stats as xstats

    xstats.reset()
    cfg: dict[str, Any] = {**yaml_cfg, "xspct_db_lowercase_keys": True}
    cfg["xspct_db_yaml_data"] = {
        "users": {
            "alice@mailexample.test": {"mail": "Alice@MailExample.test", "aliases": ["A.Smith@MailExample.test"]},
        }
    }
    client = await aiohttp_client(create_app(cfg))
    resp = await client.post("/v1/rspamd-settings", data=json.dumps({"rcpts": ["Alice@MailExample.test"]}), headers=HEADERS)
    data = json.loads(await resp.text())["settings_data"]
    assert list(data["users"]) == ["alice@mailexample.test"]
    assert data["users"]["alice@mailexample.test"]["mail"] == ["Alice@MailExample.test"]
    assert data["aliases"] == {"a.smith@mailexample.test": "alice@mailexample.test"}


async def test_rspamd_settings_lowercases_the_request_when_switched_on(yaml_cfg, aiohttp_client):
    """The whole processing runs on lowercase addresses: a case-sensitive backend finds the user."""
    from xspct_db import stats as xstats

    xstats.reset()
    cfg: dict[str, Any] = {**yaml_cfg, "xspct_db_lowercase_keys": True}
    client = await aiohttp_client(create_app(cfg))
    payload = {
        "from": "ALICE@MailExample.test",
        "from-mime": "Bob@MAILEXAMPLE.test",
        "user": "CAROL@mailexample.test",
        "rcpts": ["DAVE@mailexample.test"],
    }
    resp = await client.post("/v1/rspamd-settings", data=json.dumps(payload), headers=HEADERS)
    data = json.loads(await resp.text())["settings_data"]
    assert set(data["users"]) == {f"{who}@mailexample.test" for who in ("alice", "bob", "carol", "dave")}
    assert data["users"]["dave@mailexample.test"]["uid"] == ["dave"]


async def test_rspamd_settings_keeps_the_case_by_default(yaml_cfg, aiohttp_client):
    """The default is fully case-sensitive: the request and the keys of the answer are used as they are."""
    from xspct_db import stats as xstats

    xstats.reset()
    cfg = dict(yaml_cfg)
    cfg["xspct_db_yaml_data"] = {
        "users": {
            "Alice@MailExample.test": {"mail": "Alice@MailExample.test", "aliases": ["A.Smith@MailExample.test"]},
        }
    }
    client = await aiohttp_client(create_app(cfg))
    resp = await client.post(
        "/v1/rspamd-settings", data=json.dumps({"rcpts": ["Alice@MailExample.test", "alice@mailexample.test"]}), headers=HEADERS
    )
    body = json.loads(await resp.text())
    assert resp.status == 200 and body["settings_error"] == []
    data = body["settings_data"]
    assert list(data["users"]) == ["Alice@MailExample.test"]
    assert data["aliases"] == {"A.Smith@MailExample.test": "Alice@MailExample.test"}


async def test_rspamd_settings_by_default_users_that_differ_in_case_only_stay_two_users(yaml_cfg, aiohttp_client):
    from xspct_db import stats as xstats

    xstats.reset()
    cfg = dict(yaml_cfg)
    cfg["xspct_db_yaml_data"] = {
        "users": {
            "Bob@mailexample.test": {"mail": "Bob@mailexample.test", "aliases": [], "reject_level": "5"},
            "bob@mailexample.test": {"mail": "bob@mailexample.test", "aliases": [], "reject_level": "6"},
        }
    }
    client = await aiohttp_client(create_app(cfg))
    payload = {"from": "Bob@mailexample.test", "rcpts": ["bob@mailexample.test"]}
    resp = await client.post("/v1/rspamd-settings", data=json.dumps(payload), headers=HEADERS)
    body = json.loads(await resp.text())
    assert resp.status == 200 and body["settings_error"] == []
    assert set(body["settings_data"]["users"]) == {"Bob@mailexample.test", "bob@mailexample.test"}


def test_the_lowercase_switch_is_off_by_default():
    from xspct_db import config

    assert config.DEFAULTS["xspct_db_lowercase_keys"] is False


def test_settings_data_case_collisions_are_reported_and_deterministic():
    from xspct_db.routes import _build_settings_data

    for keys in (("Alice@mailexample.test", "alice@mailexample.test"), ("alice@mailexample.test", "Alice@mailexample.test")):
        errors: list[str] = []
        userdata = {"users": {key: {"mail": key, "aliases": []} for key in keys}}
        data = _build_settings_data(userdata, {"xspct_db_lowercase_keys": True}, None, errors)
        assert list(data["users"]) == ["alice@mailexample.test"]
        assert data["users"]["alice@mailexample.test"]["mail"] == "Alice@mailexample.test"
        assert any("lowercase" in error for error in errors)


def test_settings_data_alias_that_folds_onto_another_users_alias_is_reported():
    from xspct_db.routes import _build_settings_data

    for keys in (("a@mailexample.test", "b@mailexample.test"), ("b@mailexample.test", "a@mailexample.test")):
        errors: list[str] = []
        aliases = {"a@mailexample.test": ["Shared@mailexample.test"], "b@mailexample.test": ["shared@mailexample.test"]}
        userdata = {"users": {key: {"mail": key, "aliases": aliases[key]} for key in keys}}
        data = _build_settings_data(userdata, {"xspct_db_lowercase_keys": True}, None, errors)
        assert data["aliases"] == {"shared@mailexample.test": "a@mailexample.test"}
        assert any("alias" in error for error in errors)


@pytest.mark.parametrize("field", ["from", "from-mime", "user", "rcpts"])
async def test_rspamd_settings_cache_key_always_tells_the_lookup_fields_apart(yaml_cfg, aiohttp_client, field):
    """A key list that omits a field that decides which users are looked up must not share entries."""
    from xspct_db import stats as xstats

    xstats.reset()
    xcache._response_cache_clear()
    cfg = dict(yaml_cfg)
    cfg["xspct_db_response_cache"] = {"enabled": True, "expire": 10, "max_entries": 1000, "rspamd_key_fields": ["mta-name"]}
    client = await aiohttp_client(create_app(cfg))
    for who in ("alice", "bob"):
        address = f"{who}@mailexample.test"
        resp = await client.post(
            "/v1/rspamd-settings", data=json.dumps({field: [address] if field == "rcpts" else address}), headers=HEADERS
        )
        assert set(json.loads(await resp.text())["settings_data"]["users"]) == {address}
    assert xstats.stats["response_cache_hits"] == 0


async def test_rspamd_settings_openapi_lists_the_new_statuses(app_client):
    resp = await app_client.get("/oas/spec")
    responses = json.loads(await resp.text())["paths"]["/v1/rspamd-settings"]["post"]["responses"]
    assert {"200", "400", "401", "503", "504"} <= set(responses)
    # The new errors are plain text, so they promise no JSON schema.
    assert all(not responses[code]["content"] for code in ("400", "503", "504"))
    assert "application/json" in responses["200"]["content"]


@pytest.fixture
def case_cfg(yaml_cfg):
    """Two users that differ in case only, with different policies; the first one also owns the alias bobby@..."""
    cfg: dict[str, Any] = {**yaml_cfg, "xspct_db_lowercase_keys": True}
    cfg["xspct_db_response_cache"] = {"enabled": True, "expire": 10, "max_entries": 1000}
    cfg["xspct_db_local_cache"] = {"enabled": True, "expire": 20, "expire_negative": 20, "max_entries": 100}
    cfg["xspct_db_yaml_data"] = {
        "users": {
            "Bob@mailexample.test": {
                "mail": "Bob@mailexample.test",
                "aliases": ["bobby@mailexample.test"],
                "reject_level": "5",
            },
            "bob@mailexample.test": {"mail": "bob@mailexample.test", "aliases": [], "reject_level": "6"},
        }
    }
    return cfg


async def test_rspamd_settings_refuses_users_that_would_share_a_key_when_lowercased(case_cfg, aiohttp_client):
    """Lowercase keys would let the consumer read one Bob's attributes while the rules ran for the other."""
    from xspct_db import stats as xstats

    xstats.reset()
    xcache._response_cache_clear()
    xcache._local_clear()
    client = await aiohttp_client(create_app(case_cfg))
    payload = json.dumps({"from": "bob@mailexample.test", "rcpts": ["bobby@mailexample.test"]})
    for _ in range(2):
        resp = await client.post("/v1/rspamd-settings", data=payload, headers=HEADERS)
        assert resp.status == 503
    assert xstats.stats["response_cache_hits"] == 0
    # The backend answers of a refused request are not cached either.
    assert not xcache._local_users
    assert not xcache._local_aliases


async def test_rspamd_settings_by_default_users_that_differ_in_case_only_are_not_confused(case_cfg, aiohttp_client):
    """Nothing is folded by default, so there is nothing to confuse: both users are exported as they are."""
    cfg = {**case_cfg, "xspct_db_lowercase_keys": False}
    client = await aiohttp_client(create_app(cfg))
    payload = json.dumps({"from": "bob@mailexample.test", "rcpts": ["bobby@mailexample.test"]})
    resp = await client.post("/v1/rspamd-settings", data=payload, headers=HEADERS)
    body = json.loads(await resp.text())
    assert resp.status == 200 and body["settings_error"] == []
    assert set(body["settings_data"]["users"]) == {"Bob@mailexample.test", "bob@mailexample.test"}
    assert body["settings_data"]["aliases"] == {"bobby@mailexample.test": "Bob@mailexample.test"}


def test_rspamd_cache_key_depends_on_the_lowercase_switch():
    from xspct_db.routes import _rspamd_cache_key
    from xspct_db.schemas import RspamdSettingsRequest

    req = RspamdSettingsRequest.model_validate({"from": "bob@mailexample.test", "rcpts": []})
    base = {"xspct_db_response_cache": {}}
    assert _rspamd_cache_key(req, base) != _rspamd_cache_key(req, {**base, "xspct_db_lowercase_keys": True})


@pytest.mark.parametrize("path", ["/v1/query", "/v1/query-json", "/v1/rspamd-settings"])
@pytest.mark.parametrize(
    ("address", "lowercase", "subaddress", "owner"),
    [
        ("Alice@MailExample.test", False, False, None),
        ("Alice@MailExample.test", True, False, "alice"),
        ("Alice+Tag@MailExample.test", True, False, None),
        ("Alice+Tag@MailExample.test", True, True, "alice"),
        ("Alice+Exact@MailExample.test", True, True, "exact"),
        ("Alice+Tag@MailExample.test", False, True, None),
        ("alice+tag@mailexample.test", False, True, "alice"),
    ],
)
async def test_address_modes_on_all_lookup_endpoints(yaml_cfg, aiohttp_client, path, address, lowercase, subaddress, owner):
    cfg: dict[str, Any] = {
        **yaml_cfg,
        "xspct_db_lowercase_keys": lowercase,
        "xspct_db_subaddress_fallback": subaddress,
        "xspct_db_yaml_data": {
            "users": {
                "alice@mailexample.test": {"mail": "alice@mailexample.test", "uid": "alice", "reject_level": "5"},
                "alice+exact@mailexample.test": {"mail": "alice+exact@mailexample.test", "uid": "exact"},
            }
        },
    }
    client = await aiohttp_client(create_app(cfg))
    if path == "/v1/query":
        resp = await client.get(f"{path}/{address}", headers=HEADERS)
    else:
        key = "rcpts" if path.endswith("settings") else "users"
        resp = await client.post(path, json={key: [address]}, headers=HEADERS)
    assert resp.status == 200
    body = await resp.json()
    if path.endswith("settings"):
        data = body["settings_data"]
        entries = list(data.get("users", {}).values())
        assert [entry["uid"] for entry in entries] == ([[owner]] if owner else [])
        if owner == "alice":
            assert body["actions"]["reject"] == 13
        if owner == "alice" and "+" in address:
            assert data["aliases"][address.lower()] == "alice@mailexample.test"
    elif owner:
        assert set(body["users"]) == {address.lower()}
        assert body["users"][address.lower()]["uid"] == [owner]
    else:
        assert not any(body["users"].values())


@pytest.mark.parametrize("path", ["/v1/query", "/v1/query-json", "/v1/rspamd-settings"])
async def test_subaddress_resolution_precedes_warm_domain_wildcard(wildcard_yaml_cfg, aiohttp_client, path):
    cfg: dict[str, Any] = {
        **wildcard_yaml_cfg,
        "xspct_db_subaddress_fallback": True,
        "xspct_db_local_cache": {"enabled": True, "expire": 20, "expire_negative": 20, "max_entries": 100},
    }
    xcache._local_clear()
    client = await aiohttp_client(create_app(cfg))
    warm = await client.post("/v1/query-json", json={"users": ["unknown@mailexample.test"]}, headers=HEADERS)
    assert (await warm.json())["users"]["unknown@mailexample.test"]["uid"] == ["wildcard"]
    address = "alice+tag@mailexample.test"
    if path == "/v1/query":
        response = await client.get(f"{path}/{address}", headers=HEADERS)
    else:
        key = "rcpts" if path.endswith("settings") else "users"
        response = await client.post(path, json={key: [address]}, headers=HEADERS)
    assert response.status == 200
    body = await response.json()
    if path.endswith("settings"):
        assert body["settings_data"]["users"]["alice@mailexample.test"]["uid"] == ["alice"]
    else:
        assert body["users"][address]["uid"] == ["alice"]


@pytest.mark.parametrize(
    ("address", "users", "aliases", "expected"),
    [
        ("Alice+Tag@MailExample.test", {"alice@mailexample.test"}, {"@mailexample.test": "catchall"}, "alice@mailexample.test"),
        (
            "Alice+Tag@MailExample.test",
            {"Alice+Tag@MailExample.test"},
            {"alice@mailexample.test": "catchall"},
            "Alice+Tag@MailExample.test",
        ),
        ("unknown@MailExample.test", set(), {"@mailexample.test": "catchall"}, "catchall"),
    ],
)
def test_rspamd_settings_checks_lua_fallback_order(address, users, aliases, expected):
    from xspct_db.routes import _identities_ambiguous

    exported_users = dict.fromkeys({*users, "catchall", "other"})
    settings = {"users": exported_users, "aliases": aliases}
    assert not _identities_ambiguous(exported_users, settings, {address: expected}, [address], lowercase=False)
    assert _identities_ambiguous(exported_users, settings, {address: "other"}, [address], lowercase=False)


async def test_rspamd_settings_a_single_user_with_an_uppercase_key_is_fine_when_lowercased(case_cfg, aiohttp_client):
    client = await aiohttp_client(create_app(case_cfg))
    resp = await client.post("/v1/rspamd-settings", data=json.dumps({"rcpts": ["bobby@mailexample.test"]}), headers=HEADERS)
    assert resp.status == 200
    data = json.loads(await resp.text())["settings_data"]
    assert list(data["users"]) == ["bob@mailexample.test"]
    assert data["aliases"] == {"bobby@mailexample.test": "bob@mailexample.test"}


def _ambiguous(users: dict[str, list[str]], user_to_pkey: dict[str, str], addresses: list[str]) -> bool:
    """Run the check on exactly what the route builds: found users, their export and the resolution map."""
    from xspct_db.routes import _build_settings_data, _identities_ambiguous

    userdata = {"users": {pkey: {"mail": pkey, "aliases": aliases} for pkey, aliases in users.items()}}
    export = _build_settings_data(userdata, {"xspct_db_lowercase_keys": True}, user_to_pkey)
    return _identities_ambiguous(userdata["users"], export, user_to_pkey, addresses)


def test_identities_that_resolve_to_the_user_the_rules_ran_for_are_not_ambiguous():
    users = {"alice@mailexample.test": ["a@mailexample.test", "A.Smith@mailexample.test"], "robert@mailexample.test": []}
    resolved = {
        "alice@mailexample.test": "alice@mailexample.test",
        "a@mailexample.test": "alice@mailexample.test",
        "A.Smith@mailexample.test": "alice@mailexample.test",
        "Robert@MailExample.test": "robert@mailexample.test",
    }
    assert not _ambiguous(users, resolved, [*resolved, "unknown@mailexample.test"])
    # The same alias in several cases, or twice, for one user.
    assert not _ambiguous(
        {
            "alice@mailexample.test": [
                "Alice@mailexample.test",
                "ALICE@mailexample.test",
                "s@mailexample.test",
                "s@mailexample.test",
            ]
        },
        {"alice@mailexample.test": "alice@mailexample.test"},
        ["alice@mailexample.test"],
    )


@pytest.mark.parametrize("flip", [False, True])
def test_two_users_that_differ_in_case_only_are_ambiguous(flip):
    users = {"Alice@mailexample.test": [], "alice@mailexample.test": []}
    users = dict(reversed(users.items())) if flip else users
    assert _ambiguous(
        users,
        {"Alice@mailexample.test": "Alice@mailexample.test", "alice@mailexample.test": "alice@mailexample.test"},
        ["Alice@mailexample.test", "alice@mailexample.test"],
    )


@pytest.mark.parametrize("flip", [False, True])
def test_an_address_that_is_another_users_key_in_another_case_is_ambiguous(flip):
    users = {"bob@mailexample.test": [], "robert@mailexample.test": ["Bob@mailexample.test"]}
    users = dict(reversed(users.items())) if flip else users
    assert _ambiguous(
        users,
        {"bob@mailexample.test": "bob@mailexample.test", "Bob@mailexample.test": "robert@mailexample.test"},
        ["bob@mailexample.test", "Bob@mailexample.test"],
    )


@pytest.mark.parametrize("flip", [False, True])
def test_a_primary_key_that_is_also_an_alias_of_another_user_is_ambiguous(flip):
    """Three bindings of one identifier: A owns the key, A lists it in another case, B lists it as alias."""
    users = {"shared": ["Shared"], "b@mailexample.test": ["shared"]}
    users = dict(reversed(users.items())) if flip else users
    assert _ambiguous(users, {"shared": "b@mailexample.test"}, ["shared"])
    # An exact overlap needs no case difference.
    assert _ambiguous({"shared": [], "b@mailexample.test": ["shared"]}, {"shared": "b@mailexample.test"}, ["shared"])


def test_an_address_without_a_user_that_matches_a_found_user_in_another_case_is_left_alone():
    """Finding the user in another case is what the lowercase keys are for."""
    assert not _ambiguous(
        {"bob@mailexample.test": []},
        {"bob@mailexample.test": "bob@mailexample.test"},
        ["bob@mailexample.test", "Bob@mailexample.test"],
    )


def test_the_same_person_in_two_spellings_is_not_ambiguous_with_a_case_insensitive_directory():
    """LDAP with primary_key uid: the row is attributed to one spelling, the other one stays unmapped."""
    users = {"alice": ["Alice.Smith@mailexample.test"]}
    assert not _ambiguous(
        users,
        {"alice@mailexample.test": "alice"},
        ["alice@mailexample.test", "Alice@mailexample.test", "ALICE@mailexample.test"],
    )


def test_keys_are_folded_like_the_consumers_lower():
    """Lua's lower() only changes ASCII letters, so a key with other characters must keep them."""
    from xspct_db.routes import _build_settings_data, _fold

    assert _fold("\u00dcnal@MailExample.TEST") == "\u00dcnal@mailexample.test"
    data = _build_settings_data(
        {"users": {"\u00dcnal@MailExample.test": {"mail": "x", "aliases": ["\u00c4rger@MailExample.test"]}}},
        {"xspct_db_lowercase_keys": True},
    )
    assert list(data["users"]) == ["\u00dcnal@mailexample.test"]
    assert data["aliases"] == {"\u00c4rger@mailexample.test": "\u00dcnal@mailexample.test"}


@pytest.mark.parametrize("value", [0, False, [], ["a@mailexample.test"], 5, True, {"a": 1}])
@pytest.mark.parametrize("field", ["from-mime", "user"])
async def test_rspamd_settings_mime_sender_and_user_must_be_strings_or_null(yaml_app_client, field, value):
    resp = await yaml_app_client.post("/v1/rspamd-settings", data=json.dumps({field: value, "rcpts": []}), headers=HEADERS)
    assert resp.status == 400


async def test_rspamd_settings_null_mime_sender_is_as_good_as_absent(yaml_app_client):
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings", data=json.dumps({"from-mime": None, "rcpts": ["alice@mailexample.test"]}), headers=HEADERS
    )
    assert resp.status == 200
    assert "alice@mailexample.test" in json.loads(await resp.text())["settings_data"]["users"]


async def test_rspamd_settings_response_cache_hit(response_cache_app_client):
    """Second identical POST /v1/rspamd-settings is served from the response cache."""
    from xspct_db import stats as xstats

    payload = json.dumps({"from": "alice@mailexample.test", "rcpts": ["bob@mailexample.test"]})
    headers = {"Content-Type": "application/json", "X-Api-Key": "test-key"}

    resp1 = await response_cache_app_client.post("/v1/rspamd-settings", data=payload, headers=headers)
    assert resp1.status == 200

    resp2 = await response_cache_app_client.post("/v1/rspamd-settings", data=payload, headers=headers)
    assert resp2.status == 200
    assert xstats.stats["response_cache_hits"] == 1
    assert json.loads(await resp1.text()) == json.loads(await resp2.text())


# ---------------------------------------------------------------------------
# Queue / timeout behaviour
# ---------------------------------------------------------------------------


async def test_query_returns_504_on_timeout(delay_app_client):
    """GET /v1/query/{user} returns 504 when the backend exceeds the timeout."""
    from xspct_db import stats as xstats

    headers = {"X-Api-Key": "test-key"}
    resp = await delay_app_client.get("/v1/query/user@mailexample.test", headers=headers)
    assert resp.status == 504
    assert xstats.stats["requests_timeout"] == 1


async def test_timeout_promotes_work_and_rejects_only_when_background_is_full(delay_app_client):
    from xspct_db import stats

    headers = {"X-Api-Key": "test-key"}
    path = "/v1/query/user@mailexample.test"
    assert (await delay_app_client.get(path, headers=headers)).status == 504
    assert stats.stats["background_in_flight"] == 1
    assert stats.stats["background_rejected"] == 0
    assert (await delay_app_client.get(path, headers=headers)).status == 504
    assert stats.stats["background_rejected"] == 1

    await asyncio.wait_for(asyncio.gather(*delay_app_client.app["bg_tasks"]), timeout=2)
    assert stats.stats["background_completed"] == 1
    assert stats.stats["background_in_flight"] == 0
    assert not delay_app_client.app["bg_tasks"]
    assert not delay_app_client.app["bg_sem"].locked()


async def test_query_json_returns_504_on_timeout(delay_app_client):
    """POST /v1/query-json returns 504 when the backend exceeds the timeout."""
    from xspct_db import stats as xstats

    payload = json.dumps({"users": ["user@mailexample.test"]})
    headers = {"Content-Type": "application/json", "X-Api-Key": "test-key"}
    resp = await delay_app_client.post("/v1/query-json", data=payload, headers=headers)
    assert resp.status == 504
    assert xstats.stats["requests_timeout"] >= 1


async def test_rspamd_settings_returns_504_on_timeout(delay_app_client):
    """POST /v1/rspamd-settings returns 504 when the backend exceeds the timeout."""
    from xspct_db import stats as xstats

    payload = json.dumps({"from": "user@mailexample.test", "rcpts": ["bob@mailexample.test"]})
    headers = {"Content-Type": "application/json", "X-Api-Key": "test-key"}
    resp = await delay_app_client.post("/v1/rspamd-settings", data=payload, headers=headers)
    assert resp.status == 504
    assert xstats.stats["requests_timeout"] >= 1


async def test_foreground_overload_returns_503(delay_app_client):
    """When all foreground slots are busy, new requests get 503."""
    import asyncio

    from xspct_db import stats as xstats

    headers = {"X-Api-Key": "test-key"}
    # Saturate the 2 fg slots + 1 bg slot, then the 4th should get 503
    tasks = [asyncio.ensure_future(delay_app_client.get("/v1/query/u1@mailexample.test", headers=headers)) for _ in range(4)]
    results = await asyncio.gather(*tasks)
    statuses = sorted(r.status for r in results)
    # At least one 503 expected
    assert 503 in statuses
    assert xstats.stats["foreground_overloaded"] >= 1


async def test_prometheus_includes_queue_metrics(base_cfg, aiohttp_client):
    """GET /metrics includes the five queue-related counter lines."""
    from xspct_db import stats as xstats

    base_cfg["xspct_db_metrics_enabled"] = True
    app = create_app(base_cfg)
    client = await aiohttp_client(app)

    xstats.reset()
    resp = await client.get("/metrics", headers={"X-Api-Key": "metrics-key"})
    body = await resp.text()
    for metric in (
        "xspct_db_foreground_overloaded_total",
        "xspct_db_requests_timeout_total",
        "xspct_db_background_completed_total",
        "xspct_db_background_rejected_total",
        "xspct_db_background_errors_total",
    ):
        assert metric in body, f"{metric} missing from /metrics output"


# ---------------------------------------------------------------------------
# msgpack encoding
# ---------------------------------------------------------------------------

msgpack = pytest.importorskip("msgpack", reason="msgpack not installed")


async def test_query_json_msgpack_content_type(app_client):
    """POST /v1/query-json with msgpack body + Content-Type returns msgpack response."""
    payload = msgpack.packb({"users": ["user@mailexample.test"]}, use_bin_type=True)
    headers = {"Content-Type": "application/msgpack", "X-Api-Key": "test-key"}
    resp = await app_client.post("/v1/query-json", data=payload, headers=headers)
    assert resp.status == 200
    assert "msgpack" in resp.headers.get("Content-Type", "")
    data = msgpack.unpackb(await resp.read(), raw=False)
    assert "users" in data


async def test_query_json_accept_msgpack(app_client):
    """POST /v1/query-json with JSON body + Accept: application/msgpack returns msgpack response."""
    payload = json.dumps({"users": ["user@mailexample.test"]})
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/msgpack",
        "X-Api-Key": "test-key",
    }
    resp = await app_client.post("/v1/query-json", data=payload, headers=headers)
    assert resp.status == 200
    assert "msgpack" in resp.headers.get("Content-Type", "")
    data = msgpack.unpackb(await resp.read(), raw=False)
    assert "users" in data


async def test_rspamd_settings_msgpack(app_client):
    """POST /v1/rspamd-settings with msgpack body returns msgpack response."""
    payload = msgpack.packb({}, use_bin_type=True)
    headers = {"Content-Type": "application/msgpack", "X-Api-Key": "test-key"}
    resp = await app_client.post("/v1/rspamd-settings", data=payload, headers=headers)
    assert resp.status == 200
    assert "msgpack" in resp.headers.get("Content-Type", "")
    data = msgpack.unpackb(await resp.read(), raw=False)
    assert "actions" in data
    assert "flags" in data


async def test_query_get_accept_msgpack(yaml_app_client):
    """GET /v1/query/{user} with Accept: application/msgpack returns msgpack response."""
    headers = {"Accept": "application/msgpack", "X-Api-Key": "test-key"}
    resp = await yaml_app_client.get("/v1/query/alice@mailexample.test", headers=headers)
    assert resp.status == 200
    assert "msgpack" in resp.headers.get("Content-Type", "")
    data = msgpack.unpackb(await resp.read(), raw=False)
    assert "users" in data


async def test_query_json_msgpack_cache_hit(response_cache_app_client):
    """Second identical msgpack POST /v1/query-json is served from the response cache."""
    from xspct_db import stats as xstats

    payload = msgpack.packb({"users": ["alice@mailexample.test"]}, use_bin_type=True)
    headers = {"Content-Type": "application/msgpack", "X-Api-Key": "test-key"}

    resp1 = await response_cache_app_client.post("/v1/query-json", data=payload, headers=headers)
    assert resp1.status == 200

    resp2 = await response_cache_app_client.post("/v1/query-json", data=payload, headers=headers)
    assert resp2.status == 200
    assert xstats.stats["response_cache_hits"] == 1
    assert msgpack.unpackb(await resp1.read(), raw=False) == msgpack.unpackb(await resp2.read(), raw=False)


async def test_query_json_msgpack_and_json_cache_separate(response_cache_app_client):
    """msgpack and JSON responses for the same query use separate cache entries."""
    from xspct_db import stats as xstats

    users_payload = {"users": ["alice@mailexample.test"]}

    # First: JSON request
    resp_json = await response_cache_app_client.post(
        "/v1/query-json",
        data=json.dumps(users_payload),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp_json.status == 200

    # Second: same users but msgpack request — must be a cache miss (separate key)
    resp_mp = await response_cache_app_client.post(
        "/v1/query-json",
        data=msgpack.packb(users_payload, use_bin_type=True),
        headers={"Content-Type": "application/msgpack", "X-Api-Key": "test-key"},
    )
    assert resp_mp.status == 200
    # Only the very first request triggered a miss; the second also misses (different fmt key)
    assert xstats.stats["response_cache_hits"] == 0


# ---------------------------------------------------------------------------
# Rspamd settings rules-engine tests (YAML backend + bob/carol/dave fixtures)
# ---------------------------------------------------------------------------


async def test_rspamd_settings_no_rcpts_empty_actions(yaml_app_client):
    """POST {} → no rcpts → no reject action set, no disabled lists."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "reject" not in data.get("actions", {})
    assert data.get("symbols_disabled", []) == []
    assert data.get("groups_disabled", []) == []


async def test_rspamd_settings_single_rcpt_defaults_enabled(yaml_app_client):
    """carol has no attrs → defaults apply → greylisting NOT disabled."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["carol@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    sd = data.get("symbols_disabled", [])
    assert "GREYLIST_CHECK" not in sd
    assert "GREYLIST_SAVE" not in sd
    assert "GREYLIST" not in sd
    assert "greylist" not in data.get("actions", {})


async def test_rspamd_settings_greylisting_disabled_for_single_rcpt(yaml_app_client):
    """bob has greylisting=FALSE → GREYLIST symbols disabled and actions[greylist]='null'."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["bob@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    sd = data.get("symbols_disabled", [])
    assert "GREYLIST_CHECK" in sd
    assert "GREYLIST_SAVE" in sd
    assert "GREYLIST" in sd
    assert data["actions"].get("greylist") == "null"


async def test_rspamd_settings_greylisting_mixed_rcpts_not_disabled(yaml_app_client):
    """alice (no attr → default True) + bob (FALSE) → aggregation:all fails → NOT disabled."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["alice@mailexample.test", "bob@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    sd = data.get("symbols_disabled", [])
    assert "GREYLIST_CHECK" not in sd
    assert "greylist" not in data.get("actions", {})


async def test_rspamd_settings_greylisting_all_disabled(yaml_app_client):
    """bob + dave both have greylisting=FALSE → aggregation:all passes → disabled."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["bob@mailexample.test", "dave@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    sd = data.get("symbols_disabled", [])
    assert "GREYLIST_CHECK" in sd
    assert data["actions"].get("greylist") == "null"


async def test_rspamd_settings_reject_level_translation(yaml_app_client):
    """bob has reject_level='5' → translated to Rspamd reject 13."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["bob@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["actions"]["reject"] == 13


async def test_rspamd_settings_reject_level_most_restrictive(yaml_app_client):
    """bob (reject_level=5 → 13) + dave (reject_level=6 → 15): min wins → 13."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["bob@mailexample.test", "dave@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["actions"]["reject"] == 13


async def test_rspamd_settings_reject_level_equals_default_omitted(yaml_app_client):
    """dave has reject_level=6 → 15 which equals the default → actions["reject"] omitted."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["dave@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "reject" not in data.get("actions", {})


async def test_rspamd_settings_reject_level_partial_mapping_omitted(yaml_app_client):
    """bob (mapped) + carol (no reject_level) → not all mapped → actions["reject"] omitted."""
    resp = await yaml_app_client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["bob@mailexample.test", "carol@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "reject" not in data.get("actions", {})


async def test_rspamd_settings_rbl_disabled_for_bob(yaml_cfg, aiohttp_client):
    """bob has rbl=FALSE → with an explicit rule, groups_disabled includes 'rbl'."""
    from xspct_db import stats as xstats
    from xspct_db.server import create_app

    custom_cfg = dict(yaml_cfg)
    custom_cfg["xspct_db_rspamd_rules"] = [
        {
            "name": "disable_rbl",
            "condition": {"attribute": "rbl", "operator": "falsy", "default": True},
            "aggregation": "all",
            "apply": {"groups_disabled": ["rbl"]},
        }
    ]
    xstats.reset()
    app = create_app(custom_cfg)
    client = await aiohttp_client(app)

    resp = await client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["bob@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "rbl" in data.get("groups_disabled", [])


async def test_rspamd_settings_custom_rule_via_config(yaml_cfg, aiohttp_client):
    """A custom rule injected via xspct_db_rspamd_rules is evaluated correctly."""
    from xspct_db import stats as xstats
    from xspct_db.server import create_app

    custom_cfg = dict(yaml_cfg)
    custom_cfg["xspct_db_rspamd_rules"] = [
        {
            "name": "test_custom_rule",
            "condition": {"attribute": "banned_bypass", "operator": "truthy", "default": False},
            "aggregation": "all",
            "apply": {"symbols_disabled": ["MY_CUSTOM_SYMBOL"]},
        }
    ]
    xstats.reset()
    app = create_app(custom_cfg)
    client = await aiohttp_client(app)

    # bob has banned_bypass=TRUE → custom rule fires
    resp = await client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["bob@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "MY_CUSTOM_SYMBOL" in data.get("symbols_disabled", [])

    # carol has no banned_bypass attr → default False → rule should NOT fire
    resp2 = await client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["carol@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp2.status == 200
    data2 = json.loads(await resp2.text())
    assert "MY_CUSTOM_SYMBOL" not in data2.get("symbols_disabled", [])


# ---------------------------------------------------------------------------
# Wildcard domain query fallback
# ---------------------------------------------------------------------------


async def test_wildcard_get_unknown_user_returns_domain_data(wildcard_yaml_app_client):
    """Unknown user at mailexample.test maps to @mailexample.test wildcard entry."""
    from xspct_db import stats as xstats

    client = wildcard_yaml_app_client
    resp = await client.get(
        "/v1/query/unknown%40mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "unknown@mailexample.test" in data["users"]
    assert data["users"]["unknown@mailexample.test"]["uid"] == ["wildcard"]
    assert xstats.stats["wildcard_domain_hits"] == 1
    assert xstats.stats["wildcard_domain_misses"] == 0
    assert xstats.stats["requests_known"] == 1


async def test_wildcard_get_known_user_skips_fallback(wildcard_yaml_app_client):
    """Known user (alice) is returned directly; wildcard fallback is not used."""
    from xspct_db import stats as xstats

    client = wildcard_yaml_app_client
    resp = await client.get(
        "/v1/query/alice%40mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "alice@mailexample.test" in data["users"]
    assert data["users"]["alice@mailexample.test"]["uid"] == ["alice"]
    assert xstats.stats["wildcard_domain_hits"] == 0


async def test_wildcard_get_disabled_returns_empty(yaml_app_client):
    """When wildcard_domain_query is not set, unknown user returns empty result."""
    from xspct_db import stats as xstats

    client = yaml_app_client
    resp = await client.get(
        "/v1/query/unknown%40sub.mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["users"] == {}
    assert xstats.stats["wildcard_domain_hits"] == 0
    assert xstats.stats["requests_unknown"] == 1


async def test_wildcard_get_unknown_domain_returns_empty(wildcard_yaml_app_client):
    """Unknown user on a subdomain with no wildcard entry returns empty result."""
    from xspct_db import stats as xstats

    client = wildcard_yaml_app_client
    resp = await client.get(
        "/v1/query/unknown%40sub.otherdomain.de",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["users"] == {}
    assert xstats.stats["wildcard_domain_misses"] == 1
    assert xstats.stats["requests_unknown"] == 1


async def test_wildcard_query_json_unknown_user_gets_domain_data(wildcard_yaml_app_client):
    """Batch query: unknown user at mailexample.test gets @mailexample.test wildcard data."""
    client = wildcard_yaml_app_client
    resp = await client.post(
        "/v1/query-json",
        data=json.dumps({"users": ["unknown@mailexample.test", "alice@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    # unknown user gets domain wildcard data
    assert "unknown@mailexample.test" in data["users"]
    assert data["users"]["unknown@mailexample.test"]["uid"] == ["wildcard"]
    # known user is unaffected
    assert "alice@mailexample.test" in data["users"]
    assert data["users"]["alice@mailexample.test"]["uid"] == ["alice"]


async def test_wildcard_rspamd_settings_rcpt_gets_domain_data(wildcard_yaml_app_client):
    """Rspamd settings: unknown rcpt at mailexample.test gets @mailexample.test wildcard data."""
    client = wildcard_yaml_app_client
    resp = await client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["unknown@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    sd = data.get("settings_data", {})
    # settings_data.users is keyed by primary key, not by query address.
    assert "@mailexample.test" in sd.get("users", {})
    assert sd["users"]["@mailexample.test"]["uid"] == ["wildcard"]
    # The queried address must appear in aliases pointing to the primary key.
    assert sd.get("aliases", {}).get("unknown@mailexample.test") == "@mailexample.test"


# ---------------------------------------------------------------------------
# Wildcard domain query — regexp key pattern
# ---------------------------------------------------------------------------


async def test_wildcard_pattern_get_strips_subdomain(wildcard_pattern_app_client):
    """wildcard_key_pattern strips one subdomain level: user@sub.mailexample.test → @mailexample.test."""
    client = wildcard_pattern_app_client
    resp = await client.get(
        "/v1/query/unknown%40sub.mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    # The wildcard entry for @mailexample.test should be returned re-keyed under the queried address.
    assert "unknown@sub.mailexample.test" in data["users"]
    assert data["users"]["unknown@sub.mailexample.test"]["uid"] == ["wildcard"]


async def test_wildcard_pattern_no_match_returns_empty(wildcard_pattern_app_client):
    """When the substitution pattern does not match the address, no wildcard lookup is done."""
    client = wildcard_pattern_app_client
    # Pattern requires a dot in the domain part so sub.mailexample.test matches,
    # but an address without a subdomain (@mailexample.test, no second dot) means the
    # pattern .*@[^.]+\.(.+) still matches — use an address without any @ at all
    # (invalid address) to force the default code path to return None.
    # In substitution mode re.sub leaves the string unchanged when there is no
    # dot-separated subdomain to strip; for that test we send an address that the
    # pattern *would not* change (no subdomain present).  We verify that the known
    # address alice@mailexample.test is returned directly without falling back to the
    # wildcard entry.
    resp = await client.get(
        "/v1/query/alice%40mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    # alice is a known user; wildcard fallback should NOT overwrite her data.
    assert "alice@mailexample.test" in data["users"]
    assert data["users"]["alice@mailexample.test"]["uid"] == ["alice"]


async def test_wildcard_pattern_query_json(wildcard_pattern_app_client):
    """Batch query with pattern: unknown@sub.mailexample.test gets wildcard data via pattern."""
    client = wildcard_pattern_app_client
    resp = await client.post(
        "/v1/query-json",
        data=json.dumps({"users": ["unknown@sub.mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "unknown@sub.mailexample.test" in data["users"]
    assert data["users"]["unknown@sub.mailexample.test"]["uid"] == ["wildcard"]


async def test_wildcard_get_specific_user_not_shadowed_by_cached_domain_entry(
    wildcard_cached_specific_user_app_client,
):
    """A cached wildcard entry must not mask a direct backend hit for a specific address."""
    client = wildcard_cached_specific_user_app_client
    cfg = client.app["config"]
    await xcache.set_cache(
        "test",
        {"users": {"@mailexample.test": cfg["xspct_db_yaml_data"]["users"]["@mailexample.test"]}},
        {"@mailexample.test": "@mailexample.test"},
        cfg,
    )

    resp = await client.get(
        "/v1/query/alice%40sub.mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["users"]["alice@sub.mailexample.test"]["uid"] == ["alice-sub"]


async def test_wildcard_get_supports_multiple_query_key_strategies(wildcard_multi_query_app_client):
    """Wildcard GET should consider all wildcard-enabled query key derivations, not just the first."""
    client = wildcard_multi_query_app_client
    resp = await client.get(
        "/v1/query/unknown%40mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["users"]["unknown@mailexample.test"]["uid"] == ["wildcard"]


# ---------------------------------------------------------------------------
# Address rewrite rules
# ---------------------------------------------------------------------------


async def test_rewrite_get_response_keyed_under_original(rewrite_yaml_app_client):
    """GET with a rewrite rule: response key is the original (relay) address."""
    client = rewrite_yaml_app_client
    resp = await client.get(
        "/v1/query/alice%40relay.mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    # Response must be keyed under the original address sent by the client.
    assert "alice@relay.mailexample.test" in data["users"]
    # Data must come from the alice record (rewrite mapped to alice@mailexample.test).
    assert data["users"]["alice@relay.mailexample.test"]["uid"] == ["alice"]
    # Canonical form must NOT appear as a separate key.
    assert "alice@mailexample.test" not in data["users"]


async def test_rewrite_get_unmatched_address_unchanged(rewrite_yaml_app_client):
    """GET for an address that does not match any rule is queried as-is."""
    client = rewrite_yaml_app_client
    resp = await client.get(
        "/v1/query/alice%40mailexample.test",
        headers={"X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "alice@mailexample.test" in data["users"]
    assert data["users"]["alice@mailexample.test"]["uid"] == ["alice"]


async def test_rewrite_batch_response_keyed_under_original(rewrite_yaml_app_client):
    """Batch POST with rewrite rule: all response keys are original addresses."""
    client = rewrite_yaml_app_client
    resp = await client.post(
        "/v1/query-json",
        data=json.dumps({"users": ["alice@relay.mailexample.test", "bob@relay.mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    # Both relay addresses must appear as keys.
    assert "alice@relay.mailexample.test" in data["users"]
    assert "bob@relay.mailexample.test" in data["users"]
    # Data comes from the canonical records.
    assert data["users"]["alice@relay.mailexample.test"]["uid"] == ["alice"]
    assert data["users"]["bob@relay.mailexample.test"]["uid"] == ["bob"]
    # Canonical addresses must NOT leak into the response.
    assert "alice@mailexample.test" not in data["users"]
    assert "bob@mailexample.test" not in data["users"]


async def test_rewrite_batch_mixed_rewritten_and_direct(rewrite_yaml_app_client):
    """Batch POST mixing rewritten relay addresses with direct addresses."""
    client = rewrite_yaml_app_client
    resp = await client.post(
        "/v1/query-json",
        data=json.dumps({"users": ["alice@relay.mailexample.test", "carol@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert "alice@relay.mailexample.test" in data["users"]
    assert data["users"]["alice@relay.mailexample.test"]["uid"] == ["alice"]
    assert "carol@mailexample.test" in data["users"]
    assert data["users"]["carol@mailexample.test"]["uid"] == ["carol"]


async def test_rewrite_rspamd_settings_rewritten_rcpt(rewrite_yaml_app_client):
    """Rspamd POST: rewritten rcpt address is resolved and keyed under original."""
    client = rewrite_yaml_app_client
    resp = await client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["alice@relay.mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    sd = data.get("settings_data", {})
    users = sd.get("users", {})
    # settings_data.users is keyed by primary key (mail = alice@mailexample.test).
    assert "alice@mailexample.test" in users
    assert users["alice@mailexample.test"]["uid"] == ["alice"]
    # The relay address is the rewrite original and must appear in aliases.
    assert sd.get("aliases", {}).get("alice@relay.mailexample.test") == "alice@mailexample.test"


async def test_rewrite_batch_wildcard_uses_canonical_address(rewrite_realm_wildcard_yaml_app_client):
    """Batch wildcard fallback is derived from the rewritten canonical address."""
    client = rewrite_realm_wildcard_yaml_app_client
    resp = await client.post(
        "/v1/query-json",
        data=json.dumps({"users": ["unknown@realm"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["users"]["unknown@realm"]["uid"] == ["wildcard"]


async def test_rewrite_rspamd_wildcard_uses_canonical_address(rewrite_realm_wildcard_yaml_app_client):
    """Rspamd wildcard fallback is derived from the rewritten canonical rcpt address."""
    client = rewrite_realm_wildcard_yaml_app_client
    resp = await client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["unknown@realm"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    sd = data.get("settings_data", {})
    users = sd.get("users", {})
    # settings_data.users is keyed by the wildcard entry's primary key.
    assert "@mailexample.test" in users
    assert users["@mailexample.test"]["uid"] == ["wildcard"]
    # The rewrite-original address must resolve to the primary key via aliases.
    assert sd.get("aliases", {}).get("unknown@realm") == "@mailexample.test"


async def test_wildcard_query_json_supports_multiple_query_key_strategies(wildcard_multi_query_app_client):
    """Batch wildcard fallback should consider all wildcard-enabled query key derivations."""
    client = wildcard_multi_query_app_client
    resp = await client.post(
        "/v1/query-json",
        data=json.dumps({"users": ["unknown@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    assert data["users"]["unknown@mailexample.test"]["uid"] == ["wildcard"]


async def test_wildcard_rspamd_supports_multiple_query_key_strategies(wildcard_multi_query_app_client):
    """Rspamd wildcard fallback should consider all wildcard-enabled query key derivations."""
    client = wildcard_multi_query_app_client
    resp = await client.post(
        "/v1/rspamd-settings",
        data=json.dumps({"rcpts": ["unknown@mailexample.test"]}),
        headers={"Content-Type": "application/json", "X-Api-Key": "test-key"},
    )
    assert resp.status == 200
    data = json.loads(await resp.text())
    # settings_data.users is keyed by primary key (@mailexample.test for the wildcard entry).
    assert data["settings_data"]["users"]["@mailexample.test"]["uid"] == ["wildcard"]


# ---------------------------------------------------------------------------
# Batched cache probing
# ---------------------------------------------------------------------------


class _RecordingPipe:
    """Minimal async Redis pipeline that records the commands it batches."""

    def __init__(self, conn: "_RecordingConn") -> None:
        self._conn = conn
        self._keys: list[str] = []

    async def __aenter__(self) -> "_RecordingPipe":
        self._conn.in_use += 1
        self._conn.peak = max(self._conn.peak, self._conn.in_use)
        return self

    async def __aexit__(self, *exc: object) -> bool:
        self._conn.in_use -= 1
        return False

    def get(self, key: str) -> None:
        self._keys.append(key)

    async def execute(self) -> list[str | None]:
        await asyncio.sleep(0)
        self._conn.round_trips += 1
        self._conn.batch_sizes.append(len(self._keys))
        return [self._conn.data.get(k) for k in self._keys]


class _RecordingConn:
    def __init__(self, data: dict[str, str] | None = None) -> None:
        self.data = data or {}
        self.round_trips = 0
        self.batch_sizes: list[int] = []
        self.in_use = 0
        self.peak = 0

    def pipeline(self, transaction: bool = False) -> _RecordingPipe:
        return _RecordingPipe(self)


def _redis_only_cfg(**redis_overrides: Any) -> dict[str, Any]:
    return {
        "xspct_db_redis_cache": {
            "enabled": True,
            "prefix_user": "u_",
            "prefix_alias": "a_",
            "prefix_negative_alias": "n_",
            "expire": 60,
            "expire_negative": 60,
            "max_errors": 2,
            **redis_overrides,
        },
        "xspct_db_local_cache": {"enabled": False},
    }


async def _with_conn(conn: Any, coro_factory):
    """Run *coro_factory* with cache.connection swapped for *conn*."""
    previous, prev_errors = xcache.connection, xcache.error_count
    xcache.set_connection(conn)
    xcache.error_count = 0
    xcache.errors = []
    try:
        return await coro_factory()
    finally:
        xcache.set_connection(previous)
        xcache.error_count = prev_errors
        xcache.errors = []


async def test_batch_lookup_costs_two_round_trips_regardless_of_size():
    """A 200-address batch must not cost a round-trip (or a connection) per address.

    The alias -> object indirection is two *dependent* reads per batch, not per
    key, so the whole batch pipelines into two round-trips on one connection.
    """
    from xspct_db import routes

    conn = _RecordingConn({f"a_user{i}@mailexample.test": f"user{i}@mailexample.test" for i in range(200)})
    conn.data.update({f"u_user{i}@mailexample.test": json.dumps({"mail": f"user{i}@mailexample.test"}) for i in range(200)})
    addresses = [f"user{i}@mailexample.test" for i in range(200)]

    results = await _with_conn(conn, lambda: routes._probe_cached_addresses("<test>", addresses, _redis_only_cfg(), []))

    assert conn.round_trips == 2
    # Round 1 asks for alias+negative per address, round 2 for the 200 objects.
    assert conn.batch_sizes == [400, 200]
    assert conn.peak == 1
    assert [pkey for pkey, _obj in results] == addresses


async def test_batch_lookup_skips_the_second_round_when_nothing_resolves():
    """All-miss batches cost a single round-trip."""
    from xspct_db import routes

    conn = _RecordingConn()
    addresses = [f"user{i}@mailexample.test" for i in range(50)]

    results = await _with_conn(conn, lambda: routes._probe_cached_addresses("<test>", addresses, _redis_only_cfg(), []))

    assert conn.round_trips == 1
    assert all(r == (None, None) for r in results)


async def test_batch_lookup_preserves_input_order():
    """Results line up with the input even when only some addresses resolve."""
    from xspct_db import routes

    addresses = [f"user{i}@mailexample.test" for i in range(10)]
    # Only the odd-numbered addresses are cached.
    conn = _RecordingConn()
    for i in range(1, 10, 2):
        conn.data[f"a_user{i}@mailexample.test"] = f"user{i}@mailexample.test"
        conn.data[f"u_user{i}@mailexample.test"] = json.dumps({"mail": f"user{i}@mailexample.test", "n": i})

    results = await _with_conn(conn, lambda: routes._probe_cached_addresses("<test>", addresses, _redis_only_cfg(), []))

    for i, (pkey, obj) in enumerate(results):
        if i % 2:
            assert pkey == addresses[i]
            assert obj["n"] == [i] or obj["n"] == i
        else:
            assert (pkey, obj) == (None, None)


async def test_batch_lookup_resolves_negative_markers():
    """A negative marker is returned from round one without a second round."""
    from xspct_db import routes

    conn = _RecordingConn({"n_ghost@mailexample.test": "1"})
    results = await _with_conn(conn, lambda: routes._probe_cache_keys("<test>", ["ghost@mailexample.test"], _redis_only_cfg()))

    assert conn.round_trips == 1
    assert results[0][0] is False
    assert results[0][1] == "redis-negative"


async def test_batch_wildcard_probe_deduplicates_domain_keys():
    """100 recipients across 2 domains cost 2 wildcard keys, not 100."""
    from xspct_db import routes

    rules = routes.compile_wildcard_rules({"xspct_db_queries": {"w": {"db_type": "yaml", "wildcard_domain_query": True}}})
    conn = _RecordingConn(
        {
            "a_@a.mailexample.test": "@a.mailexample.test",
            "u_@a.mailexample.test": json.dumps({"mail": "@a.mailexample.test"}),
        }
    )
    addresses = [f"user{i}@{'a' if i % 2 else 'b'}.mailexample.test" for i in range(100)]

    results = await _with_conn(conn, lambda: routes._probe_cached_addresses("<test>", addresses, _redis_only_cfg(), rules))

    # Round 1+2 for the addresses, then round 3(+4) for the two domain keys.
    assert conn.round_trips <= 4
    # The wildcard round asked for exactly the two distinct domain keys.
    assert conn.batch_sizes[-2] == 4  # alias+negative for @a. and @b.
    assert sum(1 for pkey, _ in results if pkey == "@a.mailexample.test") == 50
