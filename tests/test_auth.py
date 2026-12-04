# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Tests for xspct_db.auth."""

from __future__ import annotations

import base64
from typing import Any
from unittest.mock import MagicMock

import pytest

from xspct_db.auth import metrics_credentials_configured, verify_api_key, verify_metrics_auth


def _cfg(
    keys: list[str] | None = None,
    verify_fail: bool = True,
    metrics_keys: list[str] | None = None,
    basic_users: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "xspct_db_api_header": "X-Api-Key",
        "xspct_db_api_key": keys or ["correct-key"],
        "xspct_db_api_key_verify_fail": verify_fail,
        "xspct_db_metrics_api_key": metrics_keys if metrics_keys is not None else ["metrics-key"],
        "xspct_db_metrics_auth": {"basic_auth_users": basic_users or {}},
    }


# ---------------------------------------------------------------------------
# verify_api_key
# ---------------------------------------------------------------------------


def test_correct_key_accepted():
    assert verify_api_key("s", "correct-key", _cfg()) is True


def test_wrong_key_rejected():
    assert verify_api_key("s", "wrong-key", _cfg()) is False


def test_missing_key_rejected():
    assert verify_api_key("s", None, _cfg()) is False


def test_multiple_valid_keys_accepted():
    cfg = _cfg(keys=["key-a", "key-b"])
    assert verify_api_key("s", "key-a", cfg) is True
    assert verify_api_key("s", "key-b", cfg) is True


def test_permissive_mode_accepts_wrong_key():
    cfg = _cfg(verify_fail=False)
    assert verify_api_key("s", "anything", cfg) is True


# ---------------------------------------------------------------------------
# verify_metrics_auth
# ---------------------------------------------------------------------------


def _mock_request(api_key: str | None = None, auth_header: str | None = None) -> MagicMock:
    req = MagicMock()
    headers: dict[str, str] = {}
    if api_key is not None:
        headers["X-Api-Key"] = api_key
    if auth_header is not None:
        headers["Authorization"] = auth_header
    req.headers = headers
    return req


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_metrics_dedicated_api_key_accepted():
    req = _mock_request(api_key="metrics-key")
    assert verify_metrics_auth("s", req, _cfg()) is True


def test_metrics_multiple_keys_accepted_for_rotation():
    cfg = _cfg(metrics_keys=["old-key", "new-key"])
    assert verify_metrics_auth("s", _mock_request(api_key="old-key"), cfg) is True
    assert verify_metrics_auth("s", _mock_request(api_key="new-key"), cfg) is True


def test_metrics_wrong_api_key_rejected():
    assert verify_metrics_auth("s", _mock_request(api_key="bad-key"), _cfg()) is False


def test_metrics_query_api_key_is_not_accepted():
    """The key for the query endpoints does not open /metrics."""
    assert verify_metrics_auth("s", _mock_request(api_key="correct-key"), _cfg()) is False


def test_metrics_request_without_credentials_rejected():
    assert verify_metrics_auth("s", _mock_request(), _cfg()) is False


def test_metrics_rejected_when_nothing_is_configured():
    """Authentication is mandatory: without credentials nobody gets in."""
    cfg = _cfg(metrics_keys=[])
    assert verify_metrics_auth("s", _mock_request(), cfg) is False
    assert verify_metrics_auth("s", _mock_request(api_key=""), cfg) is False
    assert verify_metrics_auth("s", _mock_request(api_key="correct-key"), cfg) is False


def test_metrics_permissive_mode_does_not_apply():
    cfg = _cfg(verify_fail=False)
    assert verify_metrics_auth("s", _mock_request(api_key="anything"), cfg) is False
    assert verify_metrics_auth("s", _mock_request(), cfg) is False


def test_metrics_empty_key_never_matches_a_missing_header():
    cfg = _cfg(metrics_keys=[""])
    assert verify_metrics_auth("s", _mock_request(), cfg) is False
    assert verify_metrics_auth("s", _mock_request(api_key=""), cfg) is False


def test_metrics_non_ascii_header_is_rejected_without_error():
    assert verify_metrics_auth("s", _mock_request(api_key="k\u00e4y"), _cfg()) is False
    assert verify_metrics_auth("s", _mock_request(api_key="bad\udcff"), _cfg()) is False


def test_metrics_basic_auth_accepted():
    cfg = _cfg(metrics_keys=[], basic_users={"prom": "secret"})
    req = _mock_request(auth_header=_basic("prom", "secret"))
    assert verify_metrics_auth("s", req, cfg) is True


def test_metrics_basic_auth_scheme_is_case_insensitive():
    cfg = _cfg(metrics_keys=[], basic_users={"prom": "secret"})
    token = _basic("prom", "secret").replace("Basic", "basic")
    assert verify_metrics_auth("s", _mock_request(auth_header=token), cfg) is True


def test_metrics_basic_auth_password_may_contain_colon():
    cfg = _cfg(metrics_keys=[], basic_users={"prom": "se:cret"})
    assert verify_metrics_auth("s", _mock_request(auth_header=_basic("prom", "se:cret")), cfg) is True


@pytest.mark.parametrize(
    "header",
    [
        _basic("prom", "wrong"),
        _basic("other", "secret"),
        _basic("", ""),
        "Basic !!!not-base64!!!",
        "Basic",
        "Bearer secret",
    ],
)
def test_metrics_basic_auth_rejected(header):
    cfg = _cfg(metrics_keys=[], basic_users={"prom": "secret"})
    assert verify_metrics_auth("s", _mock_request(auth_header=header), cfg) is False


def test_metrics_basic_user_with_empty_password_never_matches():
    cfg = _cfg(metrics_keys=[], basic_users={"prom": ""})
    assert verify_metrics_auth("s", _mock_request(auth_header=_basic("prom", "")), cfg) is False


def test_metrics_key_and_basic_auth_are_alternatives():
    cfg = _cfg(basic_users={"prom": "secret"})
    assert verify_metrics_auth("s", _mock_request(api_key="metrics-key"), cfg) is True
    assert verify_metrics_auth("s", _mock_request(auth_header=_basic("prom", "secret")), cfg) is True


@pytest.mark.parametrize(
    "users",
    [
        {"prom": None},
        {123: "secret"},
        {"prom": 12345},
        {"prom": "\ud800"},
        {"\ud800": "secret"},
        ["prom", "secret"],
        "prom:secret",
        None,
    ],
)
def test_metrics_malformed_basic_users_never_authenticate(users):
    """Invalid YAML values are ignored, not coerced into credentials, and never raise."""
    cfg = _cfg(metrics_keys=[], basic_users=None)
    cfg["xspct_db_metrics_auth"]["basic_auth_users"] = users
    for header in (_basic("prom", "None"), _basic("prom", "secret"), _basic("123", "secret"), _basic("prom", "12345")):
        assert verify_metrics_auth("s", _mock_request(auth_header=header), cfg) is False
    assert metrics_credentials_configured(cfg) is False


@pytest.mark.parametrize("keys", [12345, {"abc": "x"}, ["", None, 123], "", None, 0, True, "\ud800", ["\ud800"]])
def test_metrics_malformed_keys_never_authenticate(keys):
    cfg = _cfg(metrics_keys=[])
    cfg["xspct_db_metrics_api_key"] = keys
    for provided in ("12345", "abc", "123", "None", "True", "1", ""):
        assert verify_metrics_auth("s", _mock_request(api_key=provided), cfg) is False
    assert metrics_credentials_configured(cfg) is False


def test_metrics_valid_entries_survive_next_to_malformed_ones():
    cfg = _cfg(metrics_keys=[])
    cfg["xspct_db_metrics_api_key"] = [123, "good-key", None]
    cfg["xspct_db_metrics_auth"]["basic_auth_users"] = {"prom": "secret", 7: "x", "bad": None}
    assert verify_metrics_auth("s", _mock_request(api_key="good-key"), cfg) is True
    assert verify_metrics_auth("s", _mock_request(auth_header=_basic("prom", "secret")), cfg) is True
    assert metrics_credentials_configured(cfg) is True


def test_metrics_unencodable_key_does_not_break_a_valid_alternative():
    """A lone surrogate (YAML "\\ud800") must be dropped, not raise on every request."""
    cfg = _cfg(metrics_keys=["\ud800", "good-key"])
    assert verify_metrics_auth("s", _mock_request(api_key="good-key"), cfg) is True
    assert verify_metrics_auth("s", _mock_request(api_key="bad"), cfg) is False
