# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Tests for the event loop selection in xspct_db.server.run()."""

from __future__ import annotations

import asyncio
import importlib.util
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from xspct_db import server


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "xspct-db.yml"
    path.write_text("xspct_db_api_key: test-key\n")
    return path


def _record_run(calls: list[str], name: str):
    def _run(coro: Any) -> None:
        calls.append(name)
        coro.close()

    return _run


def test_run_uses_uvloop_run_without_touching_the_event_loop_policy(monkeypatch, config_file):
    calls: list[str] = []
    monkeypatch.setattr(server, "uvloop", SimpleNamespace(run=_record_run(calls, "uvloop")))
    monkeypatch.setattr(asyncio, "run", _record_run(calls, "asyncio"))
    monkeypatch.setattr(
        asyncio, "set_event_loop_policy", lambda policy: pytest.fail("the event loop policy is deprecated since 3.14")
    )

    server.run(str(config_file))

    assert calls == ["uvloop"]


def test_run_falls_back_to_asyncio_run_without_uvloop(monkeypatch, config_file):
    calls: list[str] = []
    monkeypatch.setattr(server, "uvloop", None)
    monkeypatch.setattr(asyncio, "run", _record_run(calls, "asyncio"))

    server.run(str(config_file))

    assert calls == ["asyncio"]


@pytest.mark.skipif(importlib.util.find_spec("uvloop") is None, reason="uvloop is not installed")
def test_installed_service_serves_requests_without_deprecation_warnings(tmp_path, config_file):
    """Start the real entry point with uvloop and DeprecationWarning as error, then query /ping."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config_file.write_text(
        "xspct_db_api_key: test-key\n"
        "xspct_db_log_level: 20\n"
        'xspct_db_listen_address: ["127.0.0.1"]\n'
        f'xspct_db_listen_port: "{port}"\n'
    )
    process = subprocess.Popen(
        [sys.executable, "-W", "error::DeprecationWarning", "-m", "xspct_db", str(config_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        body = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=1) as response:
                    body = response.read().decode()
                break
            except OSError:
                time.sleep(0.1)
        assert body == "Pong", "service did not answer"
    finally:
        process.terminate()
        try:
            output, _ = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate()
    assert "uvloop event loop active" in output
    assert "DeprecationWarning" not in output
    assert "WARNING" not in output, output
