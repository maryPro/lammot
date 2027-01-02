"""
app/monitoring/health.py — small probes shared by /readyz and /status.

Every network call takes a client and a timeout from the caller; nothing here
opens sockets on import.  getMe is cached because /status may be refreshed
often and Bot API is not free.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import os
import time
from typing import Optional

import httpx

from app import bot, resolver

GETME_TTL_SECONDS = 300

_getme_cache: Optional[tuple[float, Optional[str]]] = None


def reset_cache() -> None:
    global _getme_cache
    _getme_cache = None


async def probe_healthz(
    client: httpx.AsyncClient, url: str = "http://127.0.0.1:8000/healthz", timeout: float = 2.0
) -> tuple[bool, float]:
    started = time.perf_counter()
    try:
        response = await client.get(url, timeout=timeout)
        ok = response.status_code == 200
        try:
            ok = ok and bool(response.json().get("ok"))
        except ValueError:
            ok = False
    except (httpx.HTTPError, ValueError):
        return False, (time.perf_counter() - started) * 1000
    return ok, (time.perf_counter() - started) * 1000


async def get_me_cached(client: httpx.AsyncClient, bot_token: str) -> Optional[str]:
    global _getme_cache
    now = time.monotonic()
    if _getme_cache is not None and now - _getme_cache[0] < GETME_TTL_SECONDS:
        return _getme_cache[1]
    try:
        me = await bot.call(client, bot_token, "getMe", {})
    except bot.TelegramError:
        _getme_cache = (now, None)
        return None
    username = (me or {}).get("username")
    _getme_cache = (now, username)
    return username


def bgutil_base_url() -> Optional[str]:
    value = os.getenv("BGUTIL_BASE_URL", "").strip().rstrip("/")
    return value or None


async def probe_bgutil(
    client: httpx.AsyncClient, base_url: Optional[str] = None, timeout: float = 2.0
) -> tuple[Optional[bool], str]:
    """Ping the PO-token provider; (None, reason) when it is not configured."""
    url = (base_url or bgutil_base_url() or "").rstrip("/")
    if not url:
        return None, "BGUTIL_BASE_URL не задан"
    try:
        response = await client.get(f"{url}/ping", timeout=timeout)
    except (httpx.HTTPError, ValueError) as exc:
        return False, type(exc).__name__
    return response.status_code < 500, f"HTTP {response.status_code}"


def ytdlp_version() -> Optional[str]:
    try:
        return importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        return None


def canary_freshness(state: Optional[dict] = None) -> tuple[Optional[float], str]:
    """Seconds since the resolver status was last set, and that status."""
    data = state if state is not None else resolver.get_state()
    status = str(data.get("status") or "unknown")
    last = data.get("last_check")
    if not isinstance(last, (int, float)):
        return None, status
    return max(0.0, time.time() - float(last)), status


async def db_ping_for_readiness(timeout: float = 2.0) -> bool:
    from app.monitoring import database_stats

    try:
        return await asyncio.wait_for(database_stats.ping(), timeout)
    except Exception:
        return False


async def readiness(timeout: float = 2.0) -> dict:
    """Shape of GET /readyz: database reachable + resolver age, never raises."""
    db_ok = await db_ping_for_readiness(timeout)
    age, _status = canary_freshness()
    return {
        "ok": bool(db_ok),
        "db": "ok" if db_ok else "error",
        "resolver_age_s": None if age is None else int(age),
    }
