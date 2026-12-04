# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>

"""API-key verification for the query endpoints and key/Basic auth for /metrics."""

from __future__ import annotations

import base64
import hmac
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aiohttp.web import Request

logger = logging.getLogger(__name__)


def verify_api_key(s: str, key: str | None, cfg: dict[str, Any]) -> bool:
    """Return ``True`` when *key* matches any configured API key.

    All configured keys are always checked with ``hmac.compare_digest`` to
    prevent timing-based side-channel leakage.  The key value is never logged.

    If ``xspct_db_api_key_verify_fail`` is ``False`` the function returns
    ``True`` unconditionally (permissive / dev mode).
    """
    provided = str(key or "")
    valid = False
    for k in cfg["xspct_db_api_key"]:
        valid |= hmac.compare_digest(provided, str(k))

    if valid:
        logger.debug("%s - api key verification success", s)
        return True
    if not cfg["xspct_db_api_key_verify_fail"]:
        logger.debug("%s - api key verification failed – not fatal (permissive mode)", s)
        return True
    logger.error("%s - api key verification failed", s)
    return False


def _is_secret(value: Any) -> bool:
    """Return ``True`` for a non-empty string that can be compared as UTF-8.

    A lone surrogate (possible via a YAML ``"\\ud800"`` escape) cannot be encoded
    and would otherwise make every comparison raise.
    """
    if not isinstance(value, str) or not value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def metrics_api_keys(cfg: dict[str, Any]) -> list[str]:
    """Return the usable metrics keys from ``xspct_db_metrics_api_key``.

    Only usable strings (see :func:`_is_secret`) count, from either a single string or a list.
    Anything else (numbers, mappings, ``null``) is ignored rather than coerced,
    so a malformed setting can never turn into a credential.
    """
    raw = cfg.get("xspct_db_metrics_api_key")
    items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return [k for k in items if _is_secret(k)]


def metrics_basic_users(cfg: dict[str, Any]) -> dict[str, str]:
    """Return the usable HTTP Basic users of ``xspct_db_metrics_auth``.

    User names and passwords must be usable strings (see :func:`_is_secret`); other entries are ignored.
    """
    auth_cfg = cfg.get("xspct_db_metrics_auth")
    raw = auth_cfg.get("basic_auth_users") if isinstance(auth_cfg, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {u: p for u, p in raw.items() if _is_secret(u) and _is_secret(p)}


def metrics_credentials_configured(cfg: dict[str, Any]) -> bool:
    """Return ``True`` when at least one usable metrics credential exists."""
    return bool(metrics_api_keys(cfg) or metrics_basic_users(cfg))


def _matches(provided: str, secrets: Iterable[str]) -> bool:
    """Return ``True`` when *provided* equals any of the *secrets*.

    Every secret is compared with :func:`hmac.compare_digest` on bytes, so the
    check neither leaks which entry matched nor fails on non-ASCII input.
    *secrets* must already be non-empty strings (see :func:`metrics_api_keys`).
    """
    candidate = provided.encode("utf-8", "surrogateescape")
    valid = False
    for secret in secrets:
        valid |= hmac.compare_digest(candidate, secret.encode("utf-8"))
    return valid


def verify_metrics_auth(s: str, request: "Request", cfg: dict[str, Any]) -> bool:
    """Return ``True`` only for valid credentials dedicated to /metrics.

    Authentication is mandatory.  A request passes with a key from
    ``xspct_db_metrics_api_key`` in the API key header, or with HTTP Basic
    credentials listed in ``xspct_db_metrics_auth.basic_auth_users``.  The
    keys of the query endpoints and permissive mode
    (``xspct_db_api_key_verify_fail: false``) do not apply here.  When no usable
    credential is configured every request is rejected.
    """
    provided = str(request.headers.get(cfg["xspct_db_api_header"]) or "")
    if _matches(provided, metrics_api_keys(cfg)):
        logger.debug("%s - metrics api key verification success", s)
        return True

    basic_users = metrics_basic_users(cfg)
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if basic_users and scheme.lower() == "basic":
        try:
            username, _, password = base64.b64decode(token.strip(), validate=True).decode("utf-8").partition(":")
        except ValueError:  # malformed base64 or non-UTF-8 credentials
            pass
        else:
            matched = False
            for user, expected in basic_users.items():
                matched |= _matches(username, [user]) & _matches(password, [expected])
            if matched:
                logger.debug("%s - metrics basic auth success", s)
                return True

    logger.warning("%s - metrics auth failed", s)
    return False
