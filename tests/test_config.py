# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Tests for the metrics authentication settings in xspct_db.config."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from xspct_db import config


def _load(tmp_path: Path, yaml_text: str) -> dict[str, Any]:
    path = tmp_path / "xspct-db.yml"
    path.write_text(yaml_text)
    return config.load(str(path))


def test_metrics_credentials_are_empty_by_default(tmp_path):
    cfg = _load(tmp_path, "xspct_db_metrics_enabled: true\n")
    assert cfg["xspct_db_metrics_api_key"] == []
    assert cfg["xspct_db_metrics_auth"] == {"basic_auth_users": {}}


@pytest.mark.parametrize(
    ("yaml_value", "expected"),
    [
        ("'secret'", ["secret"]),
        ("['old', 'new']", ["old", "new"]),
        ("''", []),
        ("['', 'new']", ["new"]),
        ("~", []),
    ],
)
def test_metrics_api_key_is_normalised_to_a_list_without_blanks(tmp_path, yaml_value, expected):
    cfg = _load(tmp_path, f"xspct_db_metrics_api_key: {yaml_value}\n")
    assert cfg["xspct_db_metrics_api_key"] == expected


@pytest.mark.parametrize(
    ("yaml_value", "expected"),
    [
        ("12345", []),
        ("{abc: x}", []),
        ("[123, 'ok', ~]", ["ok"]),
        ("true", []),
        ('["\\ud800", "ok"]', ["ok"]),
    ],
)
def test_malformed_metrics_api_key_is_ignored_without_crashing(tmp_path, caplog, yaml_value, expected):
    with caplog.at_level(logging.WARNING, logger="xspct_db.config"):
        cfg = _load(tmp_path, f"xspct_db_metrics_api_key: {yaml_value}\n")
    assert cfg["xspct_db_metrics_api_key"] == expected
    assert "xspct_db_metrics_api_key: only non-empty strings are accepted" in caplog.text
    assert "12345" not in caplog.text


@pytest.mark.parametrize("value", ["~", "[]", "text", "42"])
def test_non_mapping_metrics_auth_block_does_not_stop_the_service(tmp_path, caplog, value):
    with caplog.at_level(logging.WARNING, logger="xspct_db.config"):
        cfg = _load(tmp_path, f"xspct_db_metrics_auth: {value}\n")
    assert cfg["xspct_db_metrics_auth"] == {"basic_auth_users": {}}
    assert ("xspct_db_metrics_auth must be a mapping" in caplog.text) == (value != "~")


def test_top_level_omap_still_loads(tmp_path):
    """PyYAML loads a top-level !!omap as a list of pairs, which cfg.update() accepted before."""
    cfg = _load(tmp_path, "!!omap\n- xspct_db_log_level: 10\n- xspct_db_metrics_auth: ~\n")
    assert cfg["xspct_db_log_level"] == 10
    assert cfg["xspct_db_metrics_auth"] == {"basic_auth_users": {}}
    assert cfg["xspct_db_metrics_api_key"] == []


def test_tls_override_still_merges_over_the_defaults(tmp_path):
    cfg = _load(tmp_path, "xspct_db_tls:\n  tls_enabled: true\n  tls_cert: /etc/ssl/cert.pem\n")
    assert cfg["xspct_db_tls"] == {"tls_enabled": True, "tls_cert": "/etc/ssl/cert.pem", "tls_key": ""}


@pytest.mark.parametrize("value", ["text", "42"])
def test_malformed_tls_block_still_stops_startup_instead_of_serving_plaintext(tmp_path, value):
    """Only the metrics auth block is forgiving; a broken TLS block must not fall back to defaults."""
    with pytest.raises(SystemExit) as exc:
        _load(tmp_path, f"xspct_db_tls: {value}\n")
    assert exc.value.code == 1


@pytest.mark.parametrize(
    ("yaml_text", "message"),
    [
        ("- a\n- b\n", "top level"),
        ("just text\n", "top level"),
        ("xspct_db_local_cache: ~\n", "xspct_db_local_cache must be a mapping"),
        ("xspct_db_response_cache: 5\n", "xspct_db_response_cache must be a mapping"),
        ("xspct_db_input_max_lengths: x\n", "xspct_db_input_max_lengths must be a mapping"),
        ("xspct_db_foreground_slots: abc\n", "xspct_db_foreground_slots must be a number"),
        ("xspct_db_query_json_max_users: ~\n", "xspct_db_query_json_max_users must be a number"),
        ("xspct_db_api_key: 5\n", "xspct_db_api_key must be"),
        ("xspct_db_api_key: [a, 1]\n", "xspct_db_api_key must be"),
        ("xspct_db_input_max_length: -1\n", "non-negative"),
        ("xspct_db_input_max_lengths:\n  uid: abc\n", "non-negative"),
    ],
)
def test_invalid_config_exits_with_message(tmp_path, capsys, yaml_text, message):
    with pytest.raises(SystemExit) as exc:
        _load(tmp_path, yaml_text)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert message in err
    assert "Traceback" not in err


def test_input_limit_blocks_are_merged(tmp_path):
    cfg = _load(tmp_path, "xspct_db_input_max_lengths:\n  uid: 64\n")
    assert cfg["xspct_db_input_max_lengths"]["uid"] == 64
    assert "address" not in cfg["xspct_db_input_max_lengths"]


def test_blank_metrics_api_key_does_not_warn(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="xspct_db.config"):
        _load(tmp_path, "xspct_db_metrics_api_key: ''\n")
    assert "xspct_db_metrics_api_key" not in caplog.text


@pytest.mark.parametrize(
    ("yaml_users", "expected"),
    [
        ("{mon: ~}", {}),
        ("{123: pw}", {}),
        ("{mon: 12345}", {}),
        ("[a, b]", {}),
        ("{mon: pw, 7: x, bad: ~}", {"mon": "pw"}),
    ],
)
def test_malformed_basic_users_are_dropped_with_a_warning(tmp_path, caplog, yaml_users, expected):
    with caplog.at_level(logging.WARNING, logger="xspct_db.config"):
        cfg = _load(tmp_path, f"xspct_db_metrics_auth:\n  basic_auth_users: {yaml_users}\n")
    assert cfg["xspct_db_metrics_auth"]["basic_auth_users"] == expected
    assert "basic_auth_users: expected a mapping" in caplog.text
    assert "12345" not in caplog.text


def test_metrics_basic_users_are_kept(tmp_path):
    cfg = _load(tmp_path, "xspct_db_metrics_auth:\n  basic_auth_users:\n    monitor: s3cret\n")
    assert cfg["xspct_db_metrics_auth"]["basic_auth_users"] == {"monitor": "s3cret"}


@pytest.mark.parametrize("legacy", ["enabled: false", "api_key: true"])
def test_removed_metrics_auth_switches_are_ignored_with_a_warning(tmp_path, caplog, legacy):
    with caplog.at_level(logging.WARNING, logger="xspct_db.config"):
        cfg = _load(tmp_path, f"xspct_db_metrics_auth:\n  {legacy}\n")
    key = legacy.split(":")[0]
    assert key not in cfg["xspct_db_metrics_auth"]
    assert f"xspct_db_metrics_auth.{key} is no longer supported" in caplog.text


def test_setup_metrics_reports_missing_usable_credentials(caplog):
    pytest.importorskip("prometheus_client", reason="prometheus_client not installed")
    from xspct_db.server import create_app

    cfg = {
        "xspct_db_metrics_enabled": True,
        "xspct_db_metrics_api_key": [123],
        "xspct_db_metrics_auth": {"basic_auth_users": {"mon": None}},
        "xspct_db_api_header": "X-Api-Key",
        "xspct_db_api_key": ["test-key"],
        "xspct_db_queries": {},
    }
    with caplog.at_level(logging.ERROR, logger="xspct_db.metrics"):
        create_app(cfg)
    assert "will reject every request" in caplog.text


def test_setup_metrics_without_prometheus_client_disables_endpoint(caplog, monkeypatch):
    """Without the ``metrics`` extra the app still starts and /metrics stays unregistered."""
    import sys

    from xspct_db.server import create_app

    # A ``None`` entry in sys.modules makes ``import prometheus_client`` raise ImportError.
    monkeypatch.setitem(sys.modules, "prometheus_client", None)
    cfg = {
        "xspct_db_metrics_enabled": True,
        "xspct_db_metrics_api_key": ["metrics-key"],
        "xspct_db_api_header": "X-Api-Key",
        "xspct_db_api_key": ["test-key"],
        "xspct_db_queries": {},
    }
    with caplog.at_level(logging.ERROR, logger="xspct_db.metrics"):
        app = create_app(cfg)
    assert "prometheus-client is not installed" in caplog.text
    assert all(r.resource is None or r.resource.canonical != "/metrics" for r in app.router.routes())


def test_types_enabled_is_derived_from_the_query_db_types(tmp_path):
    cfg = _load(
        tmp_path,
        "xspct_db_queries:\n  a: {db_type: ldap}\n  b: {db_type: mysql}\n  c: {db_type: yaml}\n",
    )
    assert cfg["xspct_db_types_enabled"] == {"ldap": True, "mysql": True, "yaml": True}


def test_explicit_types_enabled_entries_win_over_the_derived_ones(tmp_path):
    cfg = _load(
        tmp_path,
        "xspct_db_types_enabled: {ldap: false}\nxspct_db_queries:\n  a: {db_type: ldap}\n  b: {db_type: mysql}\n",
    )
    assert cfg["xspct_db_types_enabled"] == {"ldap": False, "mysql": True}


def test_malformed_types_enabled_is_ignored_with_a_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        cfg = _load(tmp_path, "xspct_db_types_enabled: ldap\nxspct_db_queries:\n  a: {db_type: ldap}\n")
    assert cfg["xspct_db_types_enabled"] == {"ldap": True}
    assert "xspct_db_types_enabled must be a mapping" in caplog.text


def test_no_queries_means_no_enabled_types(tmp_path):
    assert _load(tmp_path, "")["xspct_db_types_enabled"] == {}


def test_example_config_loads_and_enables_its_backend():
    cfg = config.load(str(Path(__file__).resolve().parents[1] / "example-config.yml"))
    assert cfg["xspct_db_types_enabled"].get("yaml") is True


def test_numeric_strings_are_still_accepted(tmp_path):
    cfg = _load(tmp_path, 'xspct_db_log_level: "30"\nxspct_db_request_timeout: "5"\n')
    assert cfg["xspct_db_log_level"] == "30"
