"""
app/monitoring/permissions.py — who may run /status and press its buttons.

OWNER_TG_IDS is a comma-separated list; OWNER_TG_ID is kept as a fallback so
existing deployments keep working.  An empty or invalid value allows nobody
and logs a warning without ever printing the offending value.
"""

from __future__ import annotations

import logging
import os
from typing import FrozenSet, Mapping, Optional

logger = logging.getLogger("lammot.monitoring")

OWNER_IDS_ENV = "OWNER_TG_IDS"
OWNER_ID_ENV = "OWNER_TG_ID"


def allowed_ids(environ: Optional[Mapping[str, str]] = None) -> FrozenSet[int]:
    env = os.environ if environ is None else environ
    result = set()
    for name in (OWNER_IDS_ENV, OWNER_ID_ENV):
        raw = (env.get(name) or "").strip()
        if not raw:
            continue
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                result.add(int(part))
            except ValueError:
                logger.warning("%s contains a non-integer value; it is ignored", name)
    return frozenset(result)


def is_allowed(user_id: Optional[int], environ: Optional[Mapping[str, str]] = None) -> bool:
    if user_id is None:
        return False
    try:
        candidate = int(user_id)
    except (TypeError, ValueError):
        return False
    return candidate in allowed_ids(environ)
