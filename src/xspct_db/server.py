# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""aiohttp application factory, startup / shutdown hooks, and run()."""

from __future__ import annotations

import asyncio
import logging
import ssl
import sys
from typing import Any

from aiohttp import web
from aiohttp_pydantic import oas

from xspct_db import __version__, cache, latency
from xspct_db import config as cfg_mod
from xspct_db.metrics import setup_metrics
from xspct_db.metrics.registry import count_redis_error
from xspct_db.routes import compile_wildcard_rules, setup_routes

try:
    import uvloop
except ImportError:
    uvloop = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


async def _on_startup(app: web.Application) -> None:
    cfg: dict[str, Any] = app["config"]

    if cfg["xspct_db_redis_cache"]["enabled"]:
        try:
            import redis.asyncio as redis

            # BlockingConnectionPool (not the plain ConnectionPool): when every
            # connection is busy the plain pool raises MaxConnectionsError
            # immediately, and each such error counts towards the cache circuit
            # breaker — a burst of concurrent lookups could trip it and push
            # traffic past the cache to the backends.  The blocking pool makes
            # callers wait up to pool_timeout for a free connection instead.
            pool_timeout = float(cfg["xspct_db_redis_cache"].get("pool_timeout", 2))
            pool = redis.BlockingConnectionPool(
                host=cfg["xspct_db_redis_cache"]["host"],
                port=cfg["xspct_db_redis_cache"]["port"],
                username=cfg["xspct_db_redis_cache"]["user"],
                password=cfg["xspct_db_redis_cache"]["password"],
                decode_responses=True,
                socket_timeout=cfg["xspct_db_redis_cache"]["query_timeout"],
                socket_connect_timeout=cfg["xspct_db_redis_cache"]["connect_timeout"],
                max_connections=int(cfg["xspct_db_redis_cache"]["max_connections"]),
                timeout=pool_timeout,
            )
            cache.set_connection(redis.Redis(connection_pool=pool))
            logger.info(
                "Redis connection pool created (max_connections=%d pool_timeout=%.1fs)",
                int(cfg["xspct_db_redis_cache"]["max_connections"]),
                pool_timeout,
            )
        except Exception as exc:
            count_redis_error(cfg, "connect")
            logger.error("Error creating Redis connection pool: %s", exc)

    if cfg.get("xspct_db_types_enabled", {}).get("ldap"):
        from xspct_db.backends.ldap_backend import create_pools as create_ldap_pools

        await create_ldap_pools(cfg)

    if cfg.get("xspct_db_types_enabled", {}).get("mysql"):
        from xspct_db.backends.mysql_backend import create_pools as create_mysql_pools

        await create_mysql_pools(cfg)

    from xspct_db import prefilter, rewrite

    app["rewrite_rules"] = rewrite.compile_rules(cfg.get("xspct_db_rewrite_rules"))
    # Wildcard key derivations are static config — compile them once here so
    # the request path never touches re.compile().
    app["wildcard_rules"] = compile_wildcard_rules(cfg)

    await prefilter.start(app, cfg)

    # Foreground / background query semaphores
    app["fg_sem"] = asyncio.Semaphore(int(cfg.get("xspct_db_foreground_slots", 30)))
    app["bg_sem"] = asyncio.Semaphore(int(cfg.get("xspct_db_background_slots", 5)))
    app["bg_tasks"] = set()


async def _on_shutdown(app: web.Application) -> None:
    cfg: dict[str, Any] = app["config"]

    from xspct_db import prefilter

    await prefilter.stop(app)

    # Cancel outstanding background query tasks.
    bg_tasks: set[asyncio.Task] = app.get("bg_tasks", set())
    for task in bg_tasks:
        task.cancel()
    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)

    if cfg.get("xspct_db_types_enabled", {}).get("ldap"):
        from xspct_db.backends.ldap_backend import close_pools as close_ldap_pools

        close_ldap_pools()

    if cfg.get("xspct_db_types_enabled", {}).get("mysql"):
        from xspct_db.backends.mysql_backend import close_pools as close_mysql_pools

        await close_mysql_pools()


def create_app(config: dict[str, Any]) -> web.Application:
    """Build and return the aiohttp :class:`~aiohttp.web.Application`."""
    client_max_size = int(config.get("xspct_db_client_max_size", 1048576))
    app = web.Application(client_max_size=client_max_size)
    app["config"] = config
    latency.configure(config)
    if latency.enabled():
        app.middlewares.append(latency.make_latency_middleware())
    setup_routes(app)
    oas.setup(
        app,
        title_spec="xspct_db",
        version_spec=__version__,
    )
    setup_metrics(app)
    app.on_startup.append(_on_startup)
    app.on_shutdown.append(_on_shutdown)
    return app


def run(config_path: str) -> None:
    """Load config, configure logging, then start the aiohttp server."""
    config = cfg_mod.load(config_path)

    logging.basicConfig(
        stream=sys.stdout,
        level=int(config["xspct_db_log_level"]),
        format=config["xspct_db_log_prefix"] + " %(levelname)s %(funcName)s %(message)s",
        force=True,
    )

    # Log runtime configuration for diagnostics
    logger.info(
        "listen address: %s (type: %s)",
        config["xspct_db_listen_address"],
        type(config["xspct_db_listen_address"]),
    )
    logger.info(
        "listen port: %s (type: %s)",
        config["xspct_db_listen_port"],
        type(config["xspct_db_listen_port"]),
    )
    logger.info(
        "log level: %s (type: %s)",
        config["xspct_db_log_level"],
        type(config["xspct_db_log_level"]),
    )
    logger.info(
        "TLS enabled: %s (type: %s)",
        config["xspct_db_tls"]["tls_enabled"],
        type(config["xspct_db_tls"]["tls_enabled"]),
    )
    if config["xspct_db_tls"]["tls_enabled"]:
        logger.info("TLS cert: %s", config["xspct_db_tls"]["tls_cert"])
        logger.info("TLS key: %s", config["xspct_db_tls"]["tls_key"])
    logger.info(
        "api header: %s (type: %s)",
        config["xspct_db_api_header"],
        type(config["xspct_db_api_header"]),
    )
    logger.info("api key: [REDACTED] (count: %s)", len(config["xspct_db_api_key"]))
    logger.info(
        "api key verify fail: %s (type: %s)",
        config["xspct_db_api_key_verify_fail"],
        type(config["xspct_db_api_key_verify_fail"]),
    )
    if not config["xspct_db_api_key_verify_fail"]:
        logger.warning("API key verification is DISABLED (permissive mode) – all requests are accepted without authentication")
    logger.info(
        "rspamd header: %s (type: %s)",
        config["xspct_db_rspamd_header"],
        type(config["xspct_db_rspamd_header"]),
    )
    logger.info(
        "request timeout: %s (type: %s)",
        config["xspct_db_request_timeout"],
        type(config["xspct_db_request_timeout"]),
    )
    logger.info(
        "request timeout header: %s (type: %s)",
        config["xspct_db_request_timeout_header"],
        type(config["xspct_db_request_timeout_header"]),
    )
    logger.info(
        "request timeout header max: %s (type: %s)",
        config["xspct_db_request_timeout_header_max"],
        type(config["xspct_db_request_timeout_header_max"]),
    )
    for qk, qv in config.get("xspct_db_queries", {}).items():
        if "db_type" in qv:
            logger.info("db query - name: %s (type: %s)", qk, qv["db_type"])
        else:
            logger.info("db query - NO db_type found: %s", qk)
    yaml_data = config.get("xspct_db_yaml_data", {})
    if yaml_data:
        logger.info("default yaml entries found: %s (type: %s)", len(yaml_data), type(yaml_data))

    # uvloop.run() creates the uvloop loop itself; asyncio.set_event_loop_policy() is
    # deprecated since Python 3.14 and removed in 3.16.
    run_loop = uvloop.run if uvloop is not None else asyncio.run
    if uvloop is not None:
        logger.info("uvloop event loop active")

    try:
        import msgpack as _msgpack  # noqa: F401
    except ImportError:
        logger.warning(
            "msgpack library not installed – clients requesting application/msgpack "
            "will receive JSON instead. Install with: pip install 'xspct-db[msgpack]'"
        )

    async def _run() -> None:
        app = create_app(config)
        runner = web.AppRunner(app)
        await runner.setup()

        ssl_ctx: ssl.SSLContext | None = None
        if config["xspct_db_tls"]["tls_enabled"]:
            ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ssl_ctx.load_cert_chain(
                config["xspct_db_tls"]["tls_cert"],
                config["xspct_db_tls"]["tls_key"],
            )
            logger.info("TLS enabled")

        addrs = config["xspct_db_listen_address"]
        if isinstance(addrs, str):
            addrs = [addrs]
        port = int(config["xspct_db_listen_port"])
        for addr in addrs:
            site = web.TCPSite(runner, addr, port, ssl_context=ssl_ctx, backlog=int(config["xspct_db_listen_backlog"]))
            await site.start()
            logger.info("Listening on %s:%d  TLS: %s", addr, port, ssl_ctx is not None)

        try:
            while True:
                await asyncio.sleep(3600)
        except (asyncio.CancelledError, KeyboardInterrupt):
            pass
        finally:
            await runner.cleanup()

    try:
        run_loop(_run())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.exception("Fatal error: %s", exc)
        sys.exit(1)
