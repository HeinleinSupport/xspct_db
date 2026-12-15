# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Input validation: invalid input must yield 4xx, never 5xx."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import pytest

from xspct_db.server import create_app

KEY = {"X-Api-Key": "test-key"}
JSON_CT = {"Content-Type": "application/json", **KEY}
QJ = ["/v1/query-json", "/query-json/v1"]
RS = ["/v1/rspamd-settings", "/rspamd-settings/v1"]
ADDR = "user@mailexample.test"


def _long(n: int) -> str:
    return "a" * (n - len("@mailexample.test")) + "@mailexample.test"


@pytest.mark.parametrize("path", QJ + RS)
@pytest.mark.parametrize("body", [b"[]", b'"x"', b"null", b"1", b"{", b"\xff\xfe"])
async def test_non_object_or_broken_body_is_400(app_client, path, body):
    resp = await app_client.post(path, data=body, headers=JSON_CT)
    assert resp.status == 400


@pytest.mark.parametrize("path", QJ + RS)
async def test_auth_checked_before_body(app_client, path):
    resp = await app_client.post(path, data=b"{", headers={"Content-Type": "application/json"})
    assert resp.status == 401


@pytest.mark.parametrize(
    "body",
    [
        {"users": "x"},
        {"users": [1]},
        {"users": None},
        {"users": [None]},
        {"users": {"a": 1}},
    ],
)
@pytest.mark.parametrize("path", QJ)
async def test_query_json_type_errors(app_client, path, body):
    resp = await app_client.post(path, json=body, headers=KEY)
    assert 400 <= resp.status < 500


@pytest.mark.parametrize(
    "body",
    [
        {"uid": 1, "rcpts": [ADDR]},
        {"uid": "x", "rcpts": ADDR},
        {"uid": "x", "rcpts": [1]},
        {"uid": "x", "from": 5},
        {"uid": "x", "ip": []},
        {"uid": "x", "mta-name": {}},
    ],
)
@pytest.mark.parametrize("path", RS)
async def test_rspamd_type_errors(app_client, path, body):
    resp = await app_client.post(path, json=body, headers=KEY)
    assert 400 <= resp.status < 500


async def test_query_path_address_limit(app_client):
    ok = await app_client.get(f"/v1/query/{_long(320)}", headers=KEY)
    assert ok.status == 200
    too_long = await app_client.get(f"/v1/query/{_long(321)}", headers=KEY)
    assert too_long.status == 400


async def test_query_json_address_limit(app_client):
    ok = await app_client.post("/v1/query-json", json={"users": [_long(320)]}, headers=KEY)
    assert ok.status == 200
    bad = await app_client.post("/v1/query-json", json={"users": [_long(321)]}, headers=KEY)
    assert bad.status == 400


@pytest.mark.parametrize(
    ("field", "limit"),
    [("uid", 128), ("ip", 45), ("mta-name", 255), ("mta-host", 255), ("settings-name", 255)],
)
async def test_rspamd_field_limits(app_client, field, limit):
    base: dict[str, Any] = {"uid": "u1", "rcpts": [ADDR]}
    ok = await app_client.post("/v1/rspamd-settings", json={**base, field: "x" * limit}, headers=KEY)
    assert ok.status == 200
    bad = await app_client.post("/v1/rspamd-settings", json={**base, field: "x" * (limit + 1)}, headers=KEY)
    assert bad.status == 400


async def test_rspamd_address_limit(app_client):
    resp = await app_client.post("/v1/rspamd-settings", json={"uid": "u1", "rcpts": [_long(321)]}, headers=KEY)
    assert resp.status == 400


async def test_limit_zero_is_unlimited(base_cfg, aiohttp_client):
    base_cfg["xspct_db_input_max_length"] = 0
    base_cfg["xspct_db_input_max_lengths"] = {"address": 0}
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post("/v1/query-json", json={"users": [_long(1000)]}, headers=KEY)
    assert resp.status == 200


async def test_limit_override_per_field(base_cfg, aiohttp_client):
    base_cfg["xspct_db_input_max_lengths"] = {"uid": 4}
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post("/v1/rspamd-settings", json={"uid": "12345", "rcpts": [ADDR]}, headers=KEY)
    assert resp.status == 400


async def test_max_users_boundary(base_cfg, aiohttp_client):
    base_cfg["xspct_db_query_json_max_users"] = 3
    client = await aiohttp_client(create_app(base_cfg))
    ok = await client.post("/v1/query-json", json={"users": [ADDR] * 3}, headers=KEY)
    assert ok.status == 200
    bad = await client.post("/v1/query-json", json={"users": [ADDR] * 4}, headers=KEY)
    assert bad.status == 400


async def test_max_rcpts_boundary(base_cfg, aiohttp_client):
    base_cfg["xspct_db_rspamd_max_rcpts"] = 2
    client = await aiohttp_client(create_app(base_cfg))
    ok = await client.post("/v1/rspamd-settings", json={"uid": "u", "rcpts": [ADDR] * 2}, headers=KEY)
    assert ok.status == 200
    bad = await client.post("/v1/rspamd-settings", json={"uid": "u", "rcpts": [ADDR] * 3}, headers=KEY)
    assert bad.status == 400


async def test_body_over_client_max_size_is_413(base_cfg, aiohttp_client):
    base_cfg["xspct_db_client_max_size"] = 100
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post("/v1/query-json", data=b"x" * 500, headers=JSON_CT)
    assert resp.status == 413


async def test_text_plain_body_is_400(app_client):
    resp = await app_client.post("/v1/rspamd-settings", data=b"uid", headers={"Content-Type": "text/plain", **KEY})
    assert resp.status == 400


@pytest.mark.parametrize("user", ["%00", "%FF", "%20", "a" * 300, "@@", "%2F", "'%20OR%201=1", "%0d%0a", "ü"])
async def test_query_path_special_characters_no_5xx(app_client, user):
    resp = await app_client.get(f"/v1/query/{quote(user, safe='%')}", headers=KEY)
    assert resp.status < 500


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0", "abc", "", "1e999", "999999"])
async def test_timeout_header_no_5xx(base_cfg, aiohttp_client, value):
    base_cfg["xspct_db_request_timeout_header"] = "X-Timeout"
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.get(f"/v1/query/{ADDR}", headers={**KEY, "X-Timeout": value})
    assert resp.status < 500


async def _smoke(client):
    payloads = [b"", b"[]", b"{", b"\x00", json.dumps({"users": [""]}).encode(), b'{"users":[]}']
    for path in QJ + RS:
        for body in payloads:
            resp = await client.post(path, data=body, headers=JSON_CT)
            assert resp.status < 500, (path, body, resp.status)


async def test_smoke_dummy_backend(app_client):
    await _smoke(app_client)


async def test_smoke_yaml_backend(yaml_app_client):
    await _smoke(yaml_app_client)


async def test_smoke_delay_backend(delay_app_client):
    for path in QJ + RS:
        for body in (b"{", b"[]", b'{"users":["' + ADDR.encode() + b'"],"uid":"u","rcpts":[]}'):
            resp = await delay_app_client.post(path, data=body, headers=JSON_CT)
            assert resp.status < 500 or resp.status in (503, 504), (path, body, resp.status)
            assert resp.status not in (500, 502), (path, body)


async def test_client_max_size_boundary(base_cfg, aiohttp_client):
    body = json.dumps({"users": [ADDR]}).encode()
    base_cfg["xspct_db_client_max_size"] = len(body)
    client = await aiohttp_client(create_app(base_cfg))
    ok = await client.post("/v1/query-json", data=body, headers=JSON_CT)
    assert ok.status == 200
    over = await client.post("/v1/query-json", data=body + b" ", headers=JSON_CT)
    assert over.status == 413


@pytest.mark.parametrize("path", QJ + RS)
async def test_msgpack_invalid_bodies(app_client, path):
    pytest.importorskip("msgpack")
    ct = {"Content-Type": "application/msgpack", **KEY}
    for body in (b"\xc1", b"\x91\x01", b"\xc0", b"\x00"):
        resp = await app_client.post(path, data=body, headers=ct)
        assert resp.status == 400, body
    ok = await app_client.post(path, data=b"", headers=ct)
    assert ok.status < 500


@pytest.mark.parametrize("path", QJ + RS)
async def test_wrong_key_with_broken_body_is_401_in_permissive_mode_still_no_5xx(base_cfg, aiohttp_client, path):
    base_cfg["xspct_db_api_key_verify_fail"] = False
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post(
        path,
        data=b"{",
        headers={"Content-Type": "application/json", "X-Api-Key": "wrong"},
    )
    assert resp.status < 500


@pytest.mark.parametrize("path", QJ + RS)
async def test_wrong_key_with_broken_body_is_401(app_client, path):
    resp = await app_client.post(path, data=b"{", headers={"Content-Type": "application/json", "X-Api-Key": "wrong"})
    assert resp.status == 401


async def test_too_long_input_is_rejected_before_cache_and_backend(app_client, monkeypatch):
    from xspct_db import backends, cache

    calls: list[str] = []

    async def _boom(*args, **kwargs):
        calls.append("reached")
        raise AssertionError("cache or backend reached")

    monkeypatch.setattr(backends, "run_queries", _boom)
    monkeypatch.setattr(cache, "get_objects_with_source", _boom)
    monkeypatch.setattr(cache, "get_object_with_source", _boom)
    for resp in (
        await app_client.get(f"/v1/query/{_long(321)}", headers=KEY),
        await app_client.post("/v1/query-json", json={"users": [_long(321)]}, headers=KEY),
        await app_client.post("/v1/rspamd-settings", json={"uid": "u", "rcpts": [_long(321)]}, headers=KEY),
    ):
        assert resp.status == 400
    assert calls == []


async def test_client_max_size_msgpack_is_413(base_cfg, aiohttp_client):
    base_cfg["xspct_db_client_max_size"] = 50
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post(
        "/v1/query-json",
        data=b"\x90" + b"x" * 200,
        headers={"Content-Type": "application/msgpack", **KEY},
    )
    assert resp.status == 413


async def test_path_special_characters_delay_backend(delay_app_client):
    for user in ("%00", "%FF", "a" * 300, "@@"):
        resp = await delay_app_client.get(f"/v1/query/{user}", headers=KEY)
        assert resp.status not in (500, 502)


async def test_global_limit_caps_field_defaults(base_cfg, aiohttp_client):
    base_cfg["xspct_db_input_max_length"] = 10
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post("/v1/query-json", json={"users": [_long(30)]}, headers=KEY)
    assert resp.status == 400


async def test_global_limit_zero_disables_all_limits(base_cfg, aiohttp_client):
    base_cfg["xspct_db_input_max_length"] = 0
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post("/v1/rspamd-settings", json={"uid": "x" * 1000, "rcpts": [ADDR]}, headers=KEY)
    assert resp.status == 200


async def test_timeout_header_is_capped_by_maximum(delay_cfg, aiohttp_client):
    import time

    delay_cfg["xspct_db_request_timeout_header"] = "X-Timeout"
    delay_cfg["xspct_db_request_timeout_header_max"] = 0.3
    client = await aiohttp_client(create_app(delay_cfg))
    for value in ("0.3", "0.31", "999", "inf"):
        start = time.monotonic()
        resp = await client.get(f"/v1/query/{ADDR}", headers={**KEY, "X-Timeout": value})
        assert resp.status == 504, value
        assert time.monotonic() - start < 0.9, value


@pytest.mark.parametrize("users", [[], [""], ["a\x00b@mailexample.test"]])
async def test_query_json_edge_users(app_client, users):
    resp = await app_client.post("/v1/query-json", json={"users": users}, headers=KEY)
    assert resp.status < 500


async def test_query_json_users_number_is_400(app_client):
    resp = await app_client.post("/v1/query-json", json={"users": 5}, headers=KEY)
    assert resp.status == 400


async def test_query_json_max_users_zero(base_cfg, aiohttp_client):
    base_cfg["xspct_db_query_json_max_users"] = 0
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post("/v1/query-json", json={"users": [ADDR]}, headers=KEY)
    assert resp.status < 500


@pytest.mark.parametrize("field", ["from-mime", "user", "mta-host", "settings-name", "settings-id"])
async def test_rspamd_more_type_errors(app_client, field):
    resp = await app_client.post("/v1/rspamd-settings", json={"uid": "u", "rcpts": [ADDR], field: 5}, headers=KEY)
    assert resp.status == 400


async def test_rspamd_rcpts_limit_zero_is_unlimited(base_cfg, aiohttp_client):
    base_cfg["xspct_db_rspamd_max_rcpts"] = 0
    client = await aiohttp_client(create_app(base_cfg))
    resp = await client.post("/v1/rspamd-settings", json={"uid": "u", "rcpts": [ADDR] * 600}, headers=KEY)
    assert resp.status == 200


@pytest.mark.parametrize("addr", ["", "a\x00b@mailexample.test", "x" * 100000])
async def test_rspamd_odd_addresses_no_5xx(app_client, addr):
    resp = await app_client.post("/v1/rspamd-settings", json={"uid": "u", "rcpts": [addr], "from": addr}, headers=KEY)
    assert resp.status < 500


@pytest.mark.parametrize("path", QJ + RS)
async def test_content_type_mismatch_and_charset(app_client, path):
    body = json.dumps({"users": [ADDR], "uid": "u", "rcpts": [ADDR]}).encode()
    for ct in ("application/json; charset=utf-8", "application/json; charset=latin-1"):
        resp = await app_client.post(path, data=body, headers={"Content-Type": ct, **KEY})
        assert resp.status == 200, ct
    resp = await app_client.post(path, data=body, headers={"Content-Type": "application/msgpack", **KEY})
    assert resp.status == 400
    resp = await app_client.post(path, data=b"\x81\xa1a\x01", headers=JSON_CT)
    assert resp.status == 400
