# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2024 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""Background asyncio task that periodically measures event-loop lag."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from aiohttp import web

from .registry import gauge

_log = logging.getLogger(__name__)

_WARN_THRESHOLD = 0.1  # 100 ms


async def _measure_loop_lag(lag_gauge: Any, interval: float = 1.0) -> None:
    """Measure event-loop lag in a tight loop and update the gauge."""
    while True:
        t0 = time.perf_counter()
        await asyncio.sleep(interval)
        lag = max(0.0, time.perf_counter() - t0 - interval)
        lag_gauge.set(lag)
        if lag > _WARN_THRESHOLD:
            _log.warning("Event loop lag: %.3fs", lag)


async def loop_lag_ctx(app: web.Application, *, registry: Any = None) -> AsyncIterator[None]:
    """``cleanup_ctx`` hook: run the loop-lag task for the lifetime of *app*.

    The task lives in this generator's frame rather than in the app mapping,
    because aiohttp deprecates changing the state of a started application.
    """
    lag_gauge = gauge("xspct_db_event_loop_lag_seconds", "Event loop lag in seconds", registry=registry)
    task = asyncio.create_task(_measure_loop_lag(lag_gauge))
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
