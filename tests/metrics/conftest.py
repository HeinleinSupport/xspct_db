# SPDX-License-Identifier: EUPL-1.2
# SPDX-FileCopyrightText: 2026 Carsten Rosenberg <c.rosenberg@heinlein-support.de>
"""Skip the metrics test package when the optional ``metrics`` extra is missing.

The test modules import ``prometheus_client`` (and ``redis``) at module level,
so they are excluded from collection instead of failing with an ImportError
in the minimal-install CI job.
"""

from __future__ import annotations

import importlib.util

collect_ignore_glob: list[str] = []

if importlib.util.find_spec("prometheus_client") is None:
    collect_ignore_glob.append("test_*.py")
elif importlib.util.find_spec("redis") is None:
    collect_ignore_glob.append("test_integration.py")
