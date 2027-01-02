"""
app/resolver.py — Sprint 2: Stream URL Resolver
LammotBot Telegram Mini App Music Player

Converts a YouTube video_id into a direct HTTPS audio stream URL hosted on
Google's CDN (*.googlevideo.com).

Important: a googlevideo URL is tied to the IP address that resolved it.
The browser therefore cannot play it directly when the server runs elsewhere
(on the VPS); app/main.py relays the audio through /audio/{video_id}. The server
still never stores audio — it only passes bytes through.

Format priority:
    prefer="opus" (default): itag 251 WebM/Opus ~160 kbps, then itag 140
    prefer="aac":            itag 140 M4A/AAC  ~128 kbps, then itag 251
    Both fall back to itag 18 (muxed 360p MP4/AAC) when the audio-only
    streams are behind a pre-roll gate.
    (Telegram on older iOS cannot play WebM/Opus, so the client asks for aac.)

Caching (app/cache.py):
    "<video_id>"            → URL for prefer="opus"
    "<video_id>:aac"        → URL for prefer="aac"
    "<key>:headers"         → HTTP headers yt-dlp says to send with that URL
    "<key>:unavailable"     → negative marker for a dead/unplayable video

The URL cache TTL is derived from the googlevideo ``expire`` query parameter
instead of a fixed value, so live URLs are kept as long as possible while
expired ones are never handed out.

yt-dlp needs a JavaScript runtime (Deno) and the yt-dlp-ejs package for
YouTube since 2025.11 — install "yt-dlp[default]" and Deno (see README).
Every client set pairs the fast client with ``default``: since the 2026.10
YouTube changes, standalone ``web`` and ``web_embedded`` return only
muxed/SABR formats and yt-dlp fails with "Requested format is not available".
``default`` is the only client that reliably exposes audio-only 251/140 and
the muxed 18.  The n/sig solve is cheap after the first track because the
preprocessed player cache is persisted in YTDLP_CACHE_DIR.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import yt_dlp  # type: ignore

from app.cache import cache_delete, cache_get, cache_set

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# yt-dlp player cache
# ---------------------------------------------------------------------------

def _enable_preprocessed_player_cache() -> None:
    """Cache the expensive EJS analysis of the player JS.

    yt-dlp disables this cache by default because it writes a multi-megabyte
    file per player version.  On the server the same player is reused for many
    videos, and YTDLP_CACHE_DIR points at the persistent volume, so the cache
    turns the second and later extractions into a challenge solve instead of a
    full player analysis.  _cleanup_player_cache() bounds its size.
    """
    try:
        from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP
    except Exception:  # pragma: no cover - guarded against yt-dlp layout changes
        logger.debug("yt-dlp EJS provider is unavailable")
        return
    EJSBaseJCP._ENABLE_PREPROCESSED_PLAYER_CACHE = True
    logger.debug("Enabled the preprocessed player cache for yt-dlp challenges")


_enable_preprocessed_player_cache()


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ResolverError(Exception):
    """Base class for resolver failures that are safe to log/classify."""


class BotCheckError(ResolverError):
    """YouTube asks the server to prove it is not a bot."""


class TransientResolveError(ResolverError):
    """Network, timeout, or another error that may succeed on a retry."""


class UnavailableError(ValueError):
    """The video or its audio formats are not available at all."""


class VideoUnavailableError(UnavailableError):
    """Private, removed, age-restricted, or otherwise unavailable video."""


class FormatUnavailableError(UnavailableError):
    """The video has no playable itag 251/140/18 right now."""


class PrefetchCancelled(ResolverError):
    """A background prefetch was superseded before it could produce a URL.

    Internal control flow only: it must never be negative-cached or trigger an
    owner alert.
    """


# ---------------------------------------------------------------------------
# Format constants
# ---------------------------------------------------------------------------
_PREFERRED_ITAG: int = 251   # WebM/Opus ~160 kbps
_FALLBACK_ITAG: int = 140    # M4A/AAC  ~128 kbps
_STREAM_TTL: float = 7200    # fallback when the URL has no usable expire
_STREAM_TTL_MAX: float = 6 * 3600
_STREAM_TTL_SAFETY: float = 30 * 60
_MIN_CACHE_TTL: float = 60
_NEGATIVE_TTL: float = 3600
_BOT_CHECK_COOLDOWN: float = 60

# YouTube gates a freshly resolved URL until its ``available_at`` timestamp
# (the detected pre-roll ad length): requesting it earlier yields HTTP 403.
# Normally this is a few seconds; anything longer means a premiere or an
# unusually long ad, so fail fast instead of holding a thread pool worker.
# Keeping the cap short also stops a single gated track from adding a long
# pre-roll delay; _select_format tries a shorter-gated itag before we wait.
_MAX_AVAILABILITY_WAIT: float = 2.0

# Maximum time to wait for a discovered pre-roll gate, after yt-dlp has
# already returned a format.  Observed gates are 4-5 s; a 3 s cap turned those
# into 502s when every client response was gated.
_MAX_TAP_GATE_WAIT: float = 5.0

# Hard cap on the tap client race.  The fast set and the fallback sets start
# together; the first usable response wins.  Keep the cap well above the
# measured cold resolve.
_MAX_TAP_EXTRACT_WAIT: float = 12.0

# Resolver client strategy.  Every client set must include ``default``: since
# the 2026.10 YouTube changes, standalone ``web`` and ``web_embedded`` return
# only muxed/SABR formats, so yt-dlp fails with "Requested format is not
# available".  ``web`` still contributes the gate-free muxed itag 18 and stays
# paired with ``default``; ``web_embedded`` adds client diversity in the
# fallback sets but is never used on its own.  yt-dlp downloads the player once
# and solves all n/sig challenges in one Deno process; the preprocessed player
# cache makes that solve cheap after the first track for a player version.
_FAST_CLIENTS: Tuple[str, ...] = ("web", "default")
_DEFAULT_CLIENTS: Tuple[str, ...] = ("web_embedded", "default")
_TAP_FAST_CLIENTS: Tuple[str, ...] = ("web", "default")

# Interactive taps race these client sets as a fallback.  These clients may
# need the n/sig challenge and Deno; the pre-roll gate is assigned per player
# response, so a differently resolved client often returns an ungated format
# while the first one is still gated.  No set may be a standalone ``web`` or
# ``web_embedded``: neither exposes audio-only 251/140 anymore.
_FAST_CLIENT_SETS: Tuple[Tuple[str, ...], ...] = (
    _TAP_FAST_CLIENTS,
    ("default",),
    ("web_embedded", "default"),
)
# Prefetch and taps both race; canary/cookie validation stay serial.
_PARALLEL_RESOLVE = True

# Parallel prefetch mode warms the top search results concurrently.  It needs a
# third prefetch resolve/extract slot and one slot reserved for a user tap.
_PREFETCH_PARALLEL = os.getenv("SEARCH_PREFETCH_PARALLEL", "0") == "1"

# Prefetch tries the fast client first in both modes.  The same three
# default-bearing sets are used; parallel mode only changes how they are
# scheduled.
_PREFETCH_FAST_CLIENT_SETS: Tuple[Tuple[str, ...], ...] = _FAST_CLIENT_SETS
_PREFETCH_SEQUENTIAL_CLIENT_SETS: Tuple[Tuple[str, ...], ...] = _FAST_CLIENT_SETS


def _prefetch_client_sets() -> Tuple[Tuple[str, ...], ...]:
    """Client-set order for prefetch: the fast client always goes first."""
    fast = _tap_fast_clients()
    sets = (
        _PREFETCH_FAST_CLIENT_SETS
        if _PREFETCH_PARALLEL
        else _PREFETCH_SEQUENTIAL_CLIENT_SETS
    )
    if fast == sets[0]:
        return sets
    # YTDLP_PLAYER_CLIENTS overrides the first pass; drop the default fast set.
    return tuple(dict.fromkeys((fast, *sets[1:])))


# The preprocessed player cache is ~4.4 MB per player version and yt-dlp does
# not rotate it.  Keep the newest three and prune older files so the cachedir
# (/data/cache) cannot fill up the VPS disk.
_PLAYER_CACHE_KEEP = 3
_CACHE_CLEANUP_INTERVAL = 6 * 3600
_cache_cleanup_lock = threading.Lock()
_last_cache_cleanup = 0.0


def _cleanup_player_cache(force: bool = False) -> None:
    """Prune stale preprocessed-player files from YTDLP_CACHE_DIR."""
    cache_dir = os.getenv("YTDLP_CACHE_DIR", "").strip()
    if not cache_dir:
        return

    global _last_cache_cleanup
    now = time.time()
    with _cache_cleanup_lock:
        if not force and now - _last_cache_cleanup < _CACHE_CLEANUP_INTERVAL:
            return
        _last_cache_cleanup = now

    solver_dir = os.path.join(cache_dir, "challenge-solver")
    try:
        os.makedirs(solver_dir, exist_ok=True)
        names = os.listdir(solver_dir)
    except OSError:
        return

    players = [
        os.path.join(solver_dir, name)
        for name in names
        if name.startswith("player") and name.endswith(".json")
    ]
    if len(players) <= _PLAYER_CACHE_KEEP:
        return

    try:
        players.sort(key=os.path.getmtime, reverse=True)
    except OSError:
        return

    pruned = 0
    for path in players[_PLAYER_CACHE_KEEP:]:
        try:
            os.remove(path)
            pruned += 1
        except OSError:
            pass
    if pruned:
        logger.info("Resolver: pruned %d stale player cache file(s)", pruned)


# Muxed 360p MP4 with AAC audio (itag 18).  Used as a gate-free fallback when
# the audio-only stream is behind a pre-roll.
_MUXED_ITAG = 18

# One lock per cache key: concurrent /api/stream and /audio requests for the
# same track share a single yt-dlp extraction instead of racing.
_RESOLVE_LOCKS: Dict[str, threading.Lock] = {}
_RESOLVE_LOCKS_GUARD = threading.Lock()

# Limit concurrent yt-dlp extractions.  Resolving is expensive and each extra
# request is another chance for YouTube to answer with a bot check.
def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default))))
    except ValueError:
        return default


# When the preferred Opus stream is gated but AAC is not, prefer the immediate
# AAC stream if it saves at least this many seconds.  AAC is playable
# everywhere, so this trades a little bitrate for instant playback.
_GATE_SWITCH_MIN_SAVING: float = _env_float("YTDLP_GATE_SWITCH_MIN_SAVING", 0.5)

# A usable response that still carries a pre-roll gate above this threshold
# waits briefly for a better (often ungated) client response from the same race.
_RACE_SETTLE_GATE_MS: float = 500.0
_RACE_SETTLE_MS: float = _env_float("YTDLP_RACE_SETTLE_MS", 250.0)


_RESOLVE_CONCURRENCY = _env_int(
    "YTDLP_RESOLVE_CONCURRENCY", 4 if _PREFETCH_PARALLEL else 2
)
_RESOLVE_SEMAPHORE = threading.BoundedSemaphore(_RESOLVE_CONCURRENCY)
# Global cap on yt-dlp extractions, not just race pool workers.  Each
# extraction may start a Deno JSC solver (up to a 384 MB heap with the
# Dockerfile's DENO_V8_FLAGS), so the 2 GB VPS keeps three of them only when
# YTDLP_EXTRACT_CONCURRENCY is lowered: production runs 2, which fits the
# 1400m APP_MEM_LIMIT.  Parallel prefetch mode raises the default to four:
# three prefetch jobs plus one reserved for a tap.  Watch memory and bot
# checks when enabling it.
_EXTRACT_CONCURRENCY = _env_int(
    "YTDLP_EXTRACT_CONCURRENCY", 4 if _PREFETCH_PARALLEL else 3
)
_EXTRACT_SEMAPHORE = threading.BoundedSemaphore(_EXTRACT_CONCURRENCY)
# Background extraction threads are bounded too: an early-race win leaves the
# other clients running for a few seconds, so a fixed pool prevents thread
# accumulation under rapid tapping.
_EXTRACT_POOL = ThreadPoolExecutor(
    max_workers=_EXTRACT_CONCURRENCY,
    thread_name_prefix="resolve",
)
# The canary gets its own single slot: a scheduled health check must never
# occupy one of the user resolve slots (a tap and the radio prefetch already
# use both of them).
_CANARY_SEMAPHORE = threading.BoundedSemaphore(1)
# Normally at most one background prefetch may occupy a resolve slot, so a user
# tap always finds a free slot.  Parallel mode allows one slot per top result
# and keeps one resolve slot free for a tap.
_PREFETCH_GUARD = threading.BoundedSemaphore(3 if _PREFETCH_PARALLEL else 1)
# Prefetch has its own extraction budget on top of the global cap.  In parallel
# mode three warm-ups run at once and one global slot stays free for a tap.
_PREFETCH_EXTRACT_SEMAPHORE = threading.BoundedSemaphore(
    3 if _PREFETCH_PARALLEL else 1
)
_MIN_RESOLVE_INTERVAL = _env_float("YTDLP_MIN_RESOLVE_INTERVAL", 0.0)
_RESOLVE_PACING_LOCK = threading.Lock()
_last_resolve_at = 0.0


def _pace_resolve() -> None:
    """Optional minimum spacing between yt-dlp extractions (0 = disabled)."""
    global _last_resolve_at
    if _MIN_RESOLVE_INTERVAL <= 0:
        return
    with _RESOLVE_PACING_LOCK:
        wait = _MIN_RESOLVE_INTERVAL - (time.monotonic() - _last_resolve_at)
        if wait > 0:
            time.sleep(wait)
        _last_resolve_at = time.monotonic()


FORMATS = ("opus", "aac")
_ITAG_ORDER = {
    "opus": (_PREFERRED_ITAG, _FALLBACK_ITAG),
    "aac": (_FALLBACK_ITAG, _PREFERRED_ITAG),
}

# YouTube video_id: exactly 11 chars of [A-Za-z0-9_-].  Validating this before
# building the URL guarantees yt-dlp only ever receives a YouTube watch URL.
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
# Format ids can carry an audio-track suffix (e.g. multi-track clients return
# 251-0, 251-1).  The leading digits are the itag.
_ITAG_PREFIX_RE = re.compile(r"^(\d+)")

# Only these headers from yt-dlp are forwarded to the CDN by the audio relay
_FORWARDED_HEADERS = ("User-Agent", "Accept", "Accept-Language", "Origin", "Referer")
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}

# yt-dlp error texts.  Keep these narrow: a false bot-check classification
# would stop the whole service, while a missed one only causes an extra retry.
_BOT_CHECK_RE = re.compile(
    r"sign in to confirm you(?:'|’)?re not a bot|"
    r"sign in to confirm you are not a bot|"
    r"confirm you(?:'|’)?re not a bot",
    re.IGNORECASE,
)
_VIDEO_UNAVAILABLE_RE = re.compile(
    r"video unavailable|private video|removed by the uploader|"
    r"this video is unavailable|this video is not available|"
    r"no longer available|age-restricted|confirm your age|"
    r"not made this video available|not available in your country",
    re.IGNORECASE,
)
_FORMAT_UNAVAILABLE_RE = re.compile(
    r"requested format is not available|no video formats found|"
    r"no supported audio format",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Resolver state (in-memory; a single process)
# ---------------------------------------------------------------------------
_STATE_LOCK = threading.RLock()
_STATE: Dict[str, object] = {
    "status": "unknown",          # unknown | ok | bot_check | degraded
    "active_account": "primary",  # primary | reserve
    "last_check": None,
    "last_error_class": None,
    "transition_seq": 0,
    "reason": None,
}

_STATS_LOCK = threading.Lock()
_STATS: Counter = Counter()


def _inc(name: str, amount: int = 1) -> None:
    with _STATS_LOCK:
        _STATS[name] += amount


def stats_snapshot(reset: bool = False) -> Dict[str, int]:
    """Return resolver counters, optionally resetting them for the next hour."""
    with _STATS_LOCK:
        snapshot = dict(_STATS)
        if reset:
            _STATS.clear()
    return snapshot


def get_state() -> Dict[str, object]:
    """A copy of the current resolver state, safe to expose on /health."""
    with _STATE_LOCK:
        return dict(_STATE)


def set_status(status: str, reason: Optional[str] = None) -> None:
    with _STATE_LOCK:
        changed = status != _STATE["status"]
        _STATE["status"] = status
        _STATE["last_check"] = time.time()
        if reason is not None:
            _STATE["reason"] = reason
        if changed:
            _STATE["transition_seq"] = int(_STATE["transition_seq"]) + 1


def set_active_account(account: str) -> None:
    if account not in ("primary", "reserve"):
        raise ValueError(f"unknown cookie account: {account!r}")
    with _STATE_LOCK:
        changed = account != _STATE["active_account"]
        _STATE["active_account"] = account
        if changed:
            _STATE["transition_seq"] = int(_STATE["transition_seq"]) + 1
            _STATE["reason"] = "account_switch"


def reset_state() -> None:
    with _STATE_LOCK:
        _STATE.update({
            "status": "unknown",
            "last_check": None,
            "last_error_class": None,
            "reason": "reset",
        })
        _STATE["transition_seq"] = int(_STATE["transition_seq"]) + 1


def _active_account() -> str:
    with _STATE_LOCK:
        return str(_STATE["active_account"])


def _bot_check_active() -> bool:
    with _STATE_LOCK:
        if _STATE["status"] != "bot_check":
            return False
        last = _STATE.get("last_check")
        return bool(last) and time.time() - float(last) < _BOT_CHECK_COOLDOWN


def _record_success() -> None:
    _inc("resolve_ok")
    set_status("ok", reason="ok")
    with _STATE_LOCK:
        _STATE["last_error_class"] = None


def _record_failure(exc: Exception) -> None:
    if isinstance(exc, BotCheckError):
        _inc("bot_check")
        set_status("bot_check", reason="bot_check")
    elif isinstance(exc, UnavailableError):
        _inc("unavailable")
    elif isinstance(exc, TransientResolveError):
        _inc("transient")
        with _STATE_LOCK:
            # An unavailable video is not a service-wide degradation.
            if _STATE["status"] == "ok":
                set_status("degraded", reason="degraded")
    with _STATE_LOCK:
        _STATE["last_error_class"] = type(exc).__name__


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------

def _configured_clients() -> Tuple[str, ...]:
    """Player clients for the first (cheap) pass, overridable in production.

    ``YTDLP_PLAYER_CLIENTS`` is the operational escape hatch; its recommended
    value is ``web,default``.  A set without ``default`` gets it appended,
    because standalone ``web``/``web_embedded`` no longer expose the
    audio-only formats.
    """
    raw = os.getenv("YTDLP_PLAYER_CLIENTS", "").strip()
    if raw:
        clients = tuple(c.strip() for c in raw.split(",") if c.strip())
        if clients:
            if "default" not in clients:
                clients = (*clients, "default")
            return clients
    return _FAST_CLIENTS


def _tap_fast_clients() -> Tuple[str, ...]:
    """First tap pass; YTDLP_PLAYER_CLIENTS is the operational override."""
    if os.getenv("YTDLP_PLAYER_CLIENTS", "").strip():
        return _configured_clients()
    return _TAP_FAST_CLIENTS


def _tap_client_sets() -> Tuple[Tuple[str, ...], ...]:
    """Race sets for a tap: the fast pass plus the default-bearing fallbacks.

    The fast set is submitted first, but every set starts together.  If the
    fast set receives a gated player response, a fallback set can return an
    ungated duplicate without waiting for the fast set to finish first.  No
    returned set lacks ``default``.
    """
    fast = _tap_fast_clients()
    return tuple(dict.fromkeys((fast, *_FAST_CLIENT_SETS)))


def _fallback_clients() -> Tuple[str, ...]:
    """Clients used only when the first pass yields no immediately usable format."""
    return _DEFAULT_CLIENTS


def _ydl_opts(
    player_clients: Optional[list[str]] = None,
    cookiefile: Optional[str] = None,
) -> dict:
    """yt-dlp options — extract info only, no download, no console noise."""
    clients = (
        list(player_clients)
        if player_clients is not None
        else list(_configured_clients())
    )
    opts: dict = {
        "quiet": True,            # suppress progress output
        "no_warnings": True,      # suppress warning lines
        "skip_download": True,    # never write any file to disk
        # Ask yt-dlp for every format and pick itag 251/140/18 ourselves in
        # _pick_format().  Omitting ``format`` still makes yt-dlp run its
        # default selector, which fails with "Requested format is not
        # available" when the clients return only muxed/SABR formats.
        "format": "all",
        "extractor_args": {
            "youtube": {"player_client": clients},
        },
    }

    raw_skip = os.getenv("YTDLP_PLAYER_SKIP", "").strip()
    if raw_skip:
        skip = [part.strip() for part in raw_skip.split(",") if part.strip()]
        if skip:
            opts["extractor_args"]["youtube"]["player_skip"] = skip

    proxy = os.getenv("YTDLP_PROXY", "").strip()
    if proxy:
        opts["proxy"] = proxy

    # Optional persistent player/n-sig cache on the /data volume.  This is
    # deliberately opt-in: local runs and tests must not write to /data.
    cache_dir = os.getenv("YTDLP_CACHE_DIR", "").strip()
    if cache_dir:
        opts["cachedir"] = cache_dir

    # Optional PO token provider (bgutil HTTP service).  Absent in normal
    # deployments; enabling it also requires installing the bgutil plugin
    # (a dependency change that is intentionally not part of this PR).
    bgutil = os.getenv("BGUTIL_BASE_URL", "").strip()
    if bgutil:
        opts["extractor_args"]["youtubepot-bgutilhttp"] = {
            "base_url": [bgutil],
        }

    # Optional, for hosts where YouTube asks to "confirm you're not a bot".
    # The file holds account cookies: treat it as a secret (see README).
    cookies = cookiefile if cookiefile is not None else os.getenv("YTDLP_COOKIES_FILE")
    if cookies:
        opts["cookiefile"] = cookies
    return opts


class _ReadOnlyCookieYoutubeDL(yt_dlp.YoutubeDL):
    """yt-dlp that never writes to the shared cookies file.

    Parallel extractions used to rewrite the same Netscape file, which could
    truncate it and produce "does not look like a Netscape format cookies
    file".  The Telegram /cookies flow stays the only writer; extraction only
    reads.
    """

    def save_cookies(self, *args, **kwargs) -> None:  # noqa: D401 - no-op
        return None


# Tests replace ``yt_dlp.YoutubeDL`` with a fake; production extraction always
# uses the read-only subclass so concurrent extractions never rewrite cookies.
_REAL_YTDL_CLASS = yt_dlp.YoutubeDL


def _extraction_ydl_class(prefetch: bool) -> type:
    if prefetch or yt_dlp.YoutubeDL is _REAL_YTDL_CLASS:
        return _ReadOnlyCookieYoutubeDL
    return yt_dlp.YoutubeDL


def _cache_key(video_id: str, prefer: str) -> str:
    return video_id if prefer == "opus" else f"{video_id}:{prefer}"


def _negative_key(key: str) -> str:
    return f"{key}:unavailable"


def _gate_key(key: str) -> str:
    return f"{key}:gate"


def gate_remaining(video_id: str, prefer: str = "opus") -> float:
    """Seconds until the cached URL's pre-roll gate expires, 0 when absent."""
    try:
        key = _cache_key(_validate(video_id, prefer), prefer)
    except ValueError:
        return 0.0
    raw = cache_get(_gate_key(key))
    if not raw:
        return 0.0
    try:
        available_at = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, available_at - time.time())


def _wait_for_cached_gate(
    key: str,
    *,
    wait: bool = True,
    timings: Optional[dict] = None,
) -> Tuple[float, float]:
    """Wait the remaining pre-roll gate of a cached URL.

    Returns ``(remaining_at_entry, slept)``.  A gate longer than the tap cap
    fails fast with ``TransientResolveError`` and never marks the track dead.
    ``wait=False`` (background prefetch) reports the remaining gate without
    blocking.
    """
    raw = cache_get(_gate_key(key))
    if not raw:
        return 0.0, 0.0
    try:
        available_at = float(raw)
    except (TypeError, ValueError):
        return 0.0, 0.0
    remaining = max(0.0, available_at - time.time())
    if remaining <= 0:
        if timings is not None:
            timings["gate_remaining_ms"] = 0.0
            timings["gate_ms"] = 0.0
        return 0.0, 0.0
    if timings is not None:
        timings["gate_remaining_ms"] = round(remaining * 1000.0, 1)
        timings["gate_ms"] = 0.0
    if not wait:
        return remaining, 0.0
    if remaining > _MAX_TAP_GATE_WAIT:
        raise TransientResolveError(
            f"Format is not available yet (available_at in {int(remaining)}s)"
        )
    logger.info("Resolver: waiting %.1fs for cached gate", remaining)
    time.sleep(remaining)
    if timings is not None:
        timings["gate_ms"] = round(remaining * 1000.0, 1)
    return remaining, remaining


def _resolve_lock(key: str) -> threading.Lock:
    """One lock per cache key so concurrent callers share a resolution."""
    with _RESOLVE_LOCKS_GUARD:
        lock = _RESOLVE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _RESOLVE_LOCKS[key] = lock
        return lock


def _ttl_for_url(url: str) -> float:
    """
    Cache TTL derived from the googlevideo ``expire`` query parameter.

    Returns 0 when the URL is too close to expiry to be worth caching.
    """
    try:
        params = parse_qs(urlparse(url).query)
        expire = int(params.get("expire", [""])[0])
    except (TypeError, ValueError):
        return _STREAM_TTL
    if not expire:
        return _STREAM_TTL
    ttl = expire - time.time() - _STREAM_TTL_SAFETY
    if ttl < _MIN_CACHE_TTL:
        return 0.0
    return min(ttl, _STREAM_TTL_MAX)


def _raise_negative(kind: str, video_id: str) -> None:
    if kind == "video":
        raise VideoUnavailableError(f"Video unavailable: video_id={video_id!r}")
    raise FormatUnavailableError(
        f"No supported audio format (itag 251, 140 or 18) found "
        f"for video_id={video_id!r}"
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _pick_format(formats: list[dict], order: Tuple[int, ...] = _ITAG_ORDER["opus"]) -> Optional[dict]:
    """
    Choose the audio format dict to use from a list of yt-dlp format dicts.

    yt-dlp merges formats from several player clients, so the same itag may
    appear more than once with different ``available_at`` gates.  The CDN
    rejects a fresh URL with HTTP 403 until that moment, so the last duplicate
    is not always usable first.  Prefer the earliest-available duplicate within
    the requested itag order.

    Format ids with an audio-track suffix (``251-0``) are matched by their
    leading itag so multi-track videos keep the same priority.

    Returns the first format from *order* (itags) that has a ``url``, or
    None if none of them is present.
    """
    by_itag: dict[int, list[dict]] = {}
    for fmt in formats:
        format_id = str(fmt.get("format_id") or "")
        match = _ITAG_PREFIX_RE.match(format_id)
        if match and fmt.get("url"):
            by_itag.setdefault(int(match.group(1)), []).append(fmt)

    for itag in order:
        candidates = by_itag.get(itag)
        if not candidates:
            continue

        fmt = min(candidates, key=lambda f: float(f.get("available_at") or 0))
        logger.debug(
            "Resolver: selected itag %d (available_at=%s)",
            itag,
            fmt.get("available_at"),
        )
        return fmt

    return None


def _gate_wait(fmt: Optional[dict]) -> float:
    """Seconds until *fmt* becomes available (0 when it is ready now)."""
    if not fmt:
        return float("inf")
    return max(0.0, float(fmt.get("available_at") or 0) - time.time())


def _select_format(formats: list[dict], prefer: str) -> Optional[dict]:
    """
    Pick a format, preferring audio-only and falling back to gate-free muxed.

    The audio-only streams (251/140) are the best choice when they are
    playable.  When they are behind a pre-roll gate, itag 18 (muxed 360p MP4)
    is often served immediately; a small bandwidth trade buys an instant
    start.  Opus is traded for AAC only when that avoids a real wait.
    """
    fmt = _pick_format(formats, _ITAG_ORDER[prefer])

    if fmt is not None and prefer == "opus":
        preferred_wait = _gate_wait(fmt)
        if preferred_wait >= _GATE_SWITCH_MIN_SAVING:
            alt = _pick_format(formats, (_FALLBACK_ITAG,))
            if alt is not None and preferred_wait - _gate_wait(alt) >= _GATE_SWITCH_MIN_SAVING:
                logger.info(
                    "Resolver: using itag %s instead of Opus to avoid a %.1fs gate",
                    alt.get("format_id"),
                    preferred_wait,
                )
                fmt = alt

    muxed = _pick_format(formats, (_MUXED_ITAG,))
    if muxed is not None:
        if fmt is None:
            logger.info(
                "Resolver: no preferred audio-only format; using muxed itag %s",
                muxed.get("format_id"),
            )
            return muxed
        fmt_wait = _gate_wait(fmt)
        muxed_wait = _gate_wait(muxed)
        if fmt_wait - muxed_wait >= _GATE_SWITCH_MIN_SAVING:
            logger.info(
                "Resolver: using muxed itag %s to avoid a %.1fs gate",
                muxed.get("format_id"),
                fmt_wait,
            )
            return muxed

    return fmt


def _classify_ytdlp_error(exc: Exception, video_id: str) -> ResolverError:
    """Map a yt-dlp error to a stable resolver exception without its URL."""
    text = str(exc)
    if _BOT_CHECK_RE.search(text):
        return BotCheckError(f"YouTube bot check for video_id={video_id!r}")
    if _VIDEO_UNAVAILABLE_RE.search(text):
        return VideoUnavailableError(f"Video unavailable: video_id={video_id!r}")
    if _FORMAT_UNAVAILABLE_RE.search(text):
        return FormatUnavailableError(
            f"No supported audio format for video_id={video_id!r}"
        )
    return TransientResolveError(
        f"yt-dlp failed for video_id={video_id!r} ({type(exc).__name__})"
    )


def _raise_if_stopped(should_stop: Optional[Callable[[], bool]]) -> None:
    if should_stop is not None and should_stop():
        raise PrefetchCancelled("background prefetch was superseded")


def _extract_formats(
    video_id: str,
    player_clients: Tuple[str, ...],
    cookiefile: Optional[str] = None,
    *,
    prefetch: bool = False,
    should_stop: Optional[Callable[[], bool]] = None,
) -> list[dict]:
    """Run yt-dlp for one client set and return its format list."""
    _cleanup_player_cache()
    url = f"https://www.youtube.com/watch?v={video_id}"
    ydl_class = _extraction_ydl_class(prefetch)
    _raise_if_stopped(should_stop)
    with ExitStack() as stack:
        if prefetch:
            # Acquire the prefetch slot before a global slot: otherwise several
            # waiting prefetches could each pin a global extraction slot.
            stack.enter_context(_PREFETCH_EXTRACT_SEMAPHORE)
        stack.enter_context(_EXTRACT_SEMAPHORE)
        _raise_if_stopped(should_stop)
        try:
            with ydl_class(_ydl_opts(list(player_clients), cookiefile)) as ydl:
                info: dict = ydl.extract_info(url, download=False)
        except yt_dlp.utils.YoutubeDLError as exc:
            error = _classify_ytdlp_error(exc, video_id)
            logger.warning(
                "Resolver: %s extraction failed clients=%s error=%s",
                video_id,
                ",".join(player_clients),
                type(error).__name__,
            )
            raise error from exc
        except Exception as exc:  # network/socket errors and plugin failures
            logger.warning(
                "Resolver: %s extraction failed clients=%s error=%s",
                video_id,
                ",".join(player_clients),
                type(exc).__name__,
            )
            raise TransientResolveError(
                f"yt-dlp failed for video_id={video_id!r} ({type(exc).__name__})"
            ) from exc
    _raise_if_stopped(should_stop)
    return (info or {}).get("formats") or []


def _usable_now(fmt: Optional[dict]) -> bool:
    """True when *fmt* needs no significant gate wait."""
    return fmt is not None and _gate_wait(fmt) <= _MAX_AVAILABILITY_WAIT


def _stream_url_and_headers(fmt: dict) -> Tuple[str, Dict[str, str]]:
    """Return the playable CDN URL and only the headers the relay forwards."""
    raw_headers = fmt.get("http_headers") or {}
    headers = {k: str(v) for k, v in raw_headers.items() if k in _FORWARDED_HEADERS}
    return fmt["url"], headers or dict(_DEFAULT_HEADERS)


def _resolve_serial(
    video_id: str,
    prefer: str = "opus",
    cookiefile: Optional[str] = None,
    timings: Optional[dict] = None,
) -> Tuple[str, Dict[str, str]]:
    """
    Call yt-dlp to extract audio format information for *video_id*.

    The fast client set (``web,default``) is tried first: ``web`` exposes the
    muxed 360p MP4 (itag 18) that is usually free of pre-roll gates, while
    ``default`` supplies audio-only 251/140.  Only when that pass has no format
    usable within _MAX_AVAILABILITY_WAIT do we run one fallback pass with
    _DEFAULT_CLIENTS (``web_embedded,default``).  Neither pass may omit
    ``default``: standalone web/web_embedded responses no longer expose the
    audio-only formats.

    Returns (CDN URL, HTTP headers to send with it).

    Raises
    ------
    BotCheckError, VideoUnavailableError, FormatUnavailableError,
    TransientResolveError
    """
    record = timings if timings is not None else {}
    started = time.perf_counter()
    clients = _configured_clients()
    first_error: Optional[ResolverError] = None
    formats: list[dict] = []
    extract_calls = 0
    format_count = 0

    try:
        formats = _extract_formats(video_id, clients, cookiefile)
        extract_calls += 1
        format_count += len(formats)
    except (BotCheckError, VideoUnavailableError):
        # Both are IP/account or video-wide: another extraction cannot fix
        # them and only adds load on YouTube.
        raise
    except (FormatUnavailableError, TransientResolveError) as exc:
        first_error = exc

    fmt = _select_format(formats, prefer)

    if not _usable_now(fmt):
        fallback = _fallback_clients()
        logger.info(
            "Resolver: %s: clients=%s unusable (gate=%.1fs), trying fallback",
            video_id,
            ",".join(clients),
            _gate_wait(fmt) if fmt else -1.0,
        )
        clients = fallback
        second_error: Optional[ResolverError] = None
        try:
            extra = _extract_formats(video_id, fallback, cookiefile)
            extract_calls += 1
            format_count += len(extra)
        except (BotCheckError, VideoUnavailableError):
            raise
        except (FormatUnavailableError, TransientResolveError) as exc:
            second_error = exc
        else:
            # Merging keeps the earliest-gated duplicate of the same itag,
            # so an ungated duplicate from the fallback wins.
            fmt = _select_format(formats + extra, prefer)
        if fmt is None and second_error is not None:
            raise second_error

    if fmt is None:
        record.update({
            "extract_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "passes": extract_calls,
            "outcome": "error",
        })
        if first_error is not None:
            raise first_error
        raise FormatUnavailableError(
            f"No supported audio format (itag 251, 140 or 18) found "
            f"for video_id={video_id!r}"
        )

    extract_ms = (time.perf_counter() - started) * 1000.0
    gate_remaining = _gate_wait(fmt)
    outcome = "ready" if _usable_now(fmt) else "gated"
    record.update({
        "extract_ms": round(extract_ms, 1),
        "gate_ms": 0.0,
        "gate_remaining_ms": round(gate_remaining * 1000.0, 1),
        "passes": extract_calls,
        "itag": str(fmt.get("format_id") or ""),
        "clients": ",".join(clients),
        "outcome": outcome,
        "available_at": float(fmt.get("available_at") or 0),
    })
    logger.info(
        "Resolver: %s outcome=%s clients=%s passes=%d formats=%d extract_ms=%.0f "
        "gate_ms=%.0f itag=%s",
        video_id,
        outcome,
        ",".join(clients),
        extract_calls,
        format_count,
        extract_ms,
        gate_remaining * 1000,
        fmt.get("format_id"),
    )

    slept = _wait_until_available(fmt)
    record["gate_ms"] = round(slept * 1000.0, 1)

    return _stream_url_and_headers(fmt)


def _pick_resolver_error(errors: list[ResolverError]) -> ResolverError:
    """Return the most actionable error from a parallel race."""
    for cls in (
        BotCheckError,
        VideoUnavailableError,
        TransientResolveError,
        FormatUnavailableError,
    ):
        for exc in errors:
            if isinstance(exc, cls):
                return exc
    return errors[0]


def _resolve_parallel(
    video_id: str,
    prefer: str = "opus",
    cookiefile: Optional[str] = None,
    max_gate_wait: float = _MAX_TAP_GATE_WAIT,
    *,
    client_sets: Optional[Tuple[Tuple[str, ...], ...]] = None,
    timings: Optional[dict] = None,
) -> Tuple[str, Dict[str, str]]:
    """
    Race client sets and return the first good format.

    YouTube assigns the pre-roll gate per player response, so a different
    client often produces an ungated duplicate while the first one is still
    gated.  At most two client sets are extracted at once so the race fits the
    VPS extraction budget; further sets are only started when the active pair
    yields no usable format.  A usable format with a short remaining gate waits
    up to ``_RACE_SETTLE_MS`` for a better response before settling.  If every
    set is gated, the earliest gate is merged and waited for, bounded by
    *max_gate_wait*.

    *client_sets* defaults to the fallback race; taps pass the combined fast
    set plus fallbacks so a gated fast response does not delay the retry.
    """
    record = timings if timings is not None else {}
    started = time.perf_counter()
    extract_deadline = started + _MAX_TAP_EXTRACT_WAIT
    settle_seconds = max(0.0, _RACE_SETTLE_MS / 1000.0)
    settle_gate_limit = _RACE_SETTLE_GATE_MS / 1000.0
    formats: list[dict] = []
    errors: list[ResolverError] = []
    best: Optional[tuple[dict, str]] = None
    candidate: Optional[tuple[dict, str, float]] = None
    settle_deadline: Optional[float] = None
    extract_calls = 0
    sets = list(client_sets or _FAST_CLIENT_SETS)
    queue = list(sets)
    futures: dict = {}
    pending: set = set()

    pool = _EXTRACT_POOL

    def submit_next() -> None:
        while queue and len(pending) < 2:
            clients = queue.pop(0)
            future = pool.submit(_extract_formats, video_id, clients, cookiefile)
            futures[future] = clients
            pending.add(future)

    submit_next()
    try:
        while pending or (queue and candidate is None):
            if not pending:
                submit_next()
            now = time.perf_counter()
            limit = extract_deadline
            if settle_deadline is not None:
                limit = min(limit, settle_deadline)
            remaining = limit - now
            if remaining <= 0:
                if settle_deadline is not None and now >= settle_deadline:
                    if candidate is not None:
                        best = (candidate[0], candidate[1])
                    else:
                        errors.append(
                            TransientResolveError(
                                f"parallel extraction for {video_id!r} timed out"
                            )
                        )
                elif candidate is not None:
                    best = (candidate[0], candidate[1])
                else:
                    errors.append(
                        TransientResolveError(
                            f"parallel extraction for {video_id!r} timed out"
                        )
                    )
                break
            done, pending = wait(
                pending, return_when=FIRST_COMPLETED, timeout=remaining
            )
            if not done:
                now = time.perf_counter()
                if settle_deadline is not None and now >= settle_deadline:
                    if candidate is not None:
                        best = (candidate[0], candidate[1])
                    else:
                        errors.append(
                            TransientResolveError(
                                f"parallel extraction for {video_id!r} timed out"
                            )
                        )
                elif candidate is not None:
                    best = (candidate[0], candidate[1])
                else:
                    errors.append(
                        TransientResolveError(
                            f"parallel extraction for {video_id!r} timed out"
                        )
                    )
                break
            for future in done:
                extract_calls += 1
                clients = futures[future]
                try:
                    extra = future.result()
                except ResolverError as exc:
                    errors.append(exc)
                    continue
                except Exception as exc:  # unexpected plugin/network failure
                    errors.append(
                        TransientResolveError(
                            f"parallel extraction for {video_id!r} failed "
                            f"({type(exc).__name__})"
                        )
                    )
                    continue
                formats.extend(extra)
                fmt = _select_format(extra, prefer)
                if fmt is None:
                    continue
                gate = _gate_wait(fmt)
                if gate <= settle_gate_limit:
                    best = (fmt, ",".join(clients))
                    break
                if _usable_now(fmt):
                    if candidate is None or gate < candidate[2]:
                        candidate = (fmt, ",".join(clients), gate)
                    if settle_deadline is None:
                        settle_deadline = time.perf_counter() + settle_seconds
            if best is not None:
                break
            if candidate is not None and not pending:
                best = (candidate[0], candidate[1])
                break
            if candidate is None and queue and len(pending) < 2:
                submit_next()
        if best is None and candidate is not None:
            best = (candidate[0], candidate[1])
    finally:
        for future in futures:
            future.cancel()

    if best is None:
        fmt = _select_format(formats, prefer)
        if fmt is None:
            record.update({
                "extract_ms": round((time.perf_counter() - started) * 1000.0, 1),
                "passes": extract_calls,
                "outcome": "error",
            })
            if errors:
                raise _pick_resolver_error(errors)
            raise FormatUnavailableError(
                f"No supported audio format (itag 251, 140 or 18) found "
                f"for video_id={video_id!r}"
            )
        best = (fmt, "merged")

    fmt, winner = best
    extract_ms = (time.perf_counter() - started) * 1000.0
    gate_remaining = _gate_wait(fmt)
    outcome = "ready" if _usable_now(fmt) else "gated"
    record.update({
        "extract_ms": round(extract_ms, 1),
        "gate_ms": 0.0,
        "gate_remaining_ms": round(gate_remaining * 1000.0, 1),
        "passes": extract_calls,
        "itag": str(fmt.get("format_id") or ""),
        "clients": winner,
        "outcome": outcome,
        "available_at": float(fmt.get("available_at") or 0),
    })
    logger.info(
        "Resolver: %s outcome=%s clients=parallel(%s) passes=%d formats=%d "
        "extract_ms=%.0f gate_ms=%.0f itag=%s",
        video_id,
        outcome,
        winner,
        extract_calls,
        len(formats),
        extract_ms,
        gate_remaining * 1000,
        fmt.get("format_id"),
    )

    slept = _wait_until_available(fmt, max_gate_wait)
    record["gate_ms"] = round(slept * 1000.0, 1)

    return _stream_url_and_headers(fmt)


def _resolve_tap(
    video_id: str,
    prefer: str = "opus",
    cookiefile: Optional[str] = None,
    max_gate_wait: float = _MAX_TAP_GATE_WAIT,
    timings: Optional[dict] = None,
) -> Tuple[str, Dict[str, str]]:
    """
    Race the fast pass with the default-bearing fallbacks for an interactive tap.

    ``web`` contributes the muxed itag 18 that is usually gate-free, while
    ``default`` provides audio-only 251/140; ``web_embedded`` adds client
    diversity in a fallback.  yt-dlp downloads the player once and solves all
    n/sig challenges in one Deno process, and the preprocessed player cache
    makes that solve cheap after the first track for a player version.  The
    fallback sets start together with the fast set, so a gated fast response
    does not add its full extraction time before the retry.
    """
    return _resolve_parallel(
        video_id,
        prefer,
        cookiefile,
        max_gate_wait,
        client_sets=_tap_client_sets(),
        timings=timings,
    )


def _resolve_prefetch(
    video_id: str,
    prefer: str = "opus",
    cookiefile: Optional[str] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    max_gate_wait: float = _MAX_TAP_GATE_WAIT,
    timings: Optional[dict] = None,
) -> Tuple[str, Dict[str, str]]:
    """
    Resolve a background prefetch one client set at a time.

    Prefetch must never compete with a tap for extraction capacity, so it does
    not start the parallel race.  It walks the same client sets sequentially,
    stops at the first format usable now, and only merges when every set was
    gated.  The URL is cached even when a pre-roll gate is still in the future:
    a tap later waits only the remaining gate.  ``should_stop`` is checked
    between attempts and before returning, so a superseded job stops starting
    new work.
    """
    record = timings if timings is not None else {}
    started = time.perf_counter()
    formats: list[dict] = []
    errors: list[ResolverError] = []
    winner = ""
    extract_calls = 0
    fmt: Optional[dict] = None

    for clients in _prefetch_client_sets():
        _raise_if_stopped(should_stop)
        try:
            extra = _extract_formats(
                video_id,
                clients,
                cookiefile,
                prefetch=True,
                should_stop=should_stop,
            )
        except PrefetchCancelled:
            raise
        except (BotCheckError, VideoUnavailableError):
            raise
        except (FormatUnavailableError, TransientResolveError) as exc:
            errors.append(exc)
            continue
        extract_calls += 1
        formats.extend(extra)
        fmt = _select_format(formats, prefer)
        if _usable_now(fmt):
            winner = ",".join(clients)
            break

    if fmt is None:
        record.update({
            "extract_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "passes": extract_calls,
            "outcome": "error",
        })
        if errors:
            raise _pick_resolver_error(errors)
        raise FormatUnavailableError(
            f"No supported audio format (itag 251, 140 or 18) found "
            f"for video_id={video_id!r}"
        )

    _raise_if_stopped(should_stop)
    if not winner:
        winner = "merged"

    extract_ms = (time.perf_counter() - started) * 1000.0
    gate_remaining = _gate_wait(fmt)
    outcome = "ready" if _usable_now(fmt) else "gated"
    record.update({
        "extract_ms": round(extract_ms, 1),
        "gate_ms": 0.0,
        "gate_remaining_ms": round(gate_remaining * 1000.0, 1),
        "passes": extract_calls,
        "itag": str(fmt.get("format_id") or ""),
        "clients": winner,
        "outcome": outcome,
        "available_at": float(fmt.get("available_at") or 0),
    })
    logger.info(
        "Resolver: %s outcome=%s clients=prefetch(%s) passes=%d formats=%d "
        "extract_ms=%.0f gate_ms=%.0f itag=%s",
        video_id,
        outcome,
        winner,
        extract_calls,
        len(formats),
        extract_ms,
        gate_remaining * 1000,
        fmt.get("format_id"),
    )

    _raise_if_stopped(should_stop)

    return _stream_url_and_headers(fmt)


def _resolve_via_ytdlp(
    video_id: str,
    prefer: str = "opus",
    cookiefile: Optional[str] = None,
    parallel: bool = True,
    max_gate_wait: float = _MAX_TAP_GATE_WAIT,
    prefetch: bool = False,
    should_stop: Optional[Callable[[], bool]] = None,
    timings: Optional[dict] = None,
) -> Tuple[str, Dict[str, str]]:
    """Dispatch to the prefetch path, the parallel race, or serial canary."""
    if prefetch:
        return _resolve_prefetch(
            video_id, prefer, cookiefile, should_stop, max_gate_wait, timings
        )
    if parallel and _PARALLEL_RESOLVE:
        return _resolve_tap(video_id, prefer, cookiefile, max_gate_wait, timings)
    return _resolve_serial(video_id, prefer, cookiefile, timings)


def _wait_until_available(fmt: dict, max_wait: float = _MAX_AVAILABILITY_WAIT) -> float:
    """
    Wait until YouTube reports the format as available.

    yt-dlp exposes ``available_at`` (the pre-roll ad length): the CDN answers
    403 for the URL before that moment. Raising a new resolution does not help,
    because every fresh URL carries a new gate.  Returns the seconds slept.
    """
    available_at = fmt.get("available_at")
    if not available_at:
        return 0.0

    wait = _gate_wait(fmt)
    if wait <= 0:
        return 0.0
    if wait > max_wait:
        # A gate is a transient condition, not a dead video.  Raising an
        # UnavailableError here would negative-cache the track and poison the
        # later tap; the caller should be able to retry or wait on the tap path.
        raise TransientResolveError(
            f"Format is not available yet (available_at in {int(wait)}s)"
        )

    logger.info("Resolver: waiting %.1fs until the stream becomes available", wait)
    time.sleep(wait)
    return wait


def _validate(video_id: str, prefer: str) -> str:
    if not video_id or not video_id.strip():
        raise ValueError("video_id must be a non-empty string")
    video_id = video_id.strip()
    if not _VIDEO_ID_RE.match(video_id):
        raise ValueError(f"Invalid YouTube video_id: {video_id!r}")
    if prefer not in FORMATS:
        raise ValueError(f"prefer must be one of {FORMATS}")
    return video_id


def _resolve_with_accounts(
    video_id: str,
    prefer: str,
    cookiefile: Optional[str] = None,
    parallel: bool = True,
    max_gate_wait: float = _MAX_TAP_GATE_WAIT,
    prefetch: bool = False,
    should_stop: Optional[Callable[[], bool]] = None,
    timings: Optional[dict] = None,
) -> Tuple[str, Dict[str, str], str]:
    """
    Try the active cookie file, then the reserve one on a bot check.

    Only bot checks trigger a switch: a transient network error is not a
    reason to burn requests on the second account.
    """
    if cookiefile is not None:
        url, headers = _resolve_via_ytdlp(
            video_id,
            prefer,
            cookiefile,
            parallel=parallel,
            max_gate_wait=max_gate_wait,
            prefetch=prefetch,
            should_stop=should_stop,
            timings=timings,
        )
        return url, headers, _active_account()

    primary = os.getenv("YTDLP_COOKIES_FILE", "").strip()
    reserve = os.getenv("YTDLP_RESERVE_COOKIES_FILE", "").strip()
    active = _active_account()

    if active == "reserve":
        candidates = [("reserve", reserve), ("primary", primary)]
    else:
        candidates = [("primary", primary), ("reserve", reserve)]

    seen: set[str] = set()
    last_bot_check: Optional[BotCheckError] = None
    had_cookie_file = False

    for account, path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        had_cookie_file = True
        if not os.path.exists(path):
            logger.warning("Resolver: cookies file for %s is missing", account)
            continue
        try:
            url, headers = _resolve_via_ytdlp(
                video_id,
                prefer,
                path,
                parallel=parallel,
                max_gate_wait=max_gate_wait,
                prefetch=prefetch,
                should_stop=should_stop,
                timings=timings,
            )
        except BotCheckError as exc:
            last_bot_check = exc
            continue
        if account != active:
            set_active_account(account)
            _inc("account_switches")
            logger.warning("Resolver: switched to %s cookies", account)
        return url, headers, account

    if last_bot_check is not None:
        raise last_bot_check
    if had_cookie_file:
        # Every configured file was missing/unreadable; surface the real
        # yt-dlp result without cookies rather than inventing an error.
        logger.warning("Resolver: no usable cookies file, resolving anonymously")

    url, headers = _resolve_via_ytdlp(
        video_id,
        prefer,
        None,
        parallel=parallel,
        max_gate_wait=max_gate_wait,
        prefetch=prefetch,
        should_stop=should_stop,
        timings=timings,
    )
    return url, headers, active


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_stream_url(
    video_id: str,
    prefer: str = "opus",
    force: bool = False,
    cookiefile: Optional[str] = None,
    dedicated: bool = False,
    prefetch: bool = False,
    should_stop: Optional[Callable[[], bool]] = None,
    parallel: Optional[bool] = None,
    timings: Optional[dict] = None,
) -> str:
    """
    Return a direct HTTPS audio CDN URL for a YouTube video.

    The URL is served by Google's CDN (``*.googlevideo.com``) and only works
    from the IP address of the machine that resolved it.

    Results are cached until shortly before the URL's ``expire`` timestamp.

    Parameters
    ----------
    force:
        Bypass the cache, negative cache and the global bot-check gate.
        Used by the canary and cookie validation.
    cookiefile:
        Use this explicit cookies file instead of the configured accounts.
        Used by /cookies validation.
    dedicated:
        Use the canary's own semaphore instead of the shared user slots.
        Used by the canary so it never delays a tap.
    prefetch:
        Background warm-up.  It walks the client sets sequentially and holds at
        most one extraction slot, so a tap keeps the rest of the extraction
        capacity.  At most one prefetch may occupy a resolve slot; other
        prefetches wait without taking a slot, so a tap is never queued behind
        background work.
    should_stop:
        Optional cooperative cancellation for a background prefetch.  Checked
        between client attempts and before any availability wait; a cancelled
        prefetch raises ``PrefetchCancelled`` without touching the caches.

    Raises
    ------
    ValueError
        If *video_id* is empty / not a valid YouTube id or *prefer* is unknown.
    VideoUnavailableError, FormatUnavailableError
        If the video or its audio is not playable.
    BotCheckError
        If YouTube demands a bot check (or it was recently detected).
    TransientResolveError
        If yt-dlp encounters a network or other temporary error.
    """
    video_id = _validate(video_id, prefer)
    key = _cache_key(video_id, prefer)
    record = timings if timings is not None else {}
    record.update({
        "extract_ms": 0.0,
        "gate_ms": 0.0,
        "gate_remaining_ms": 0.0,
        "wait_ms": 0.0,
        "passes": 0,
        "outcome": "unknown",
    })

    def _serve_cache(cached_url: str, *, wait_ms: float = 0.0) -> str:
        try:
            _wait_for_cached_gate(key, wait=not prefetch, timings=record)
        except TransientResolveError:
            record["outcome"] = "error"
            raise
        record.update({
            "extract_ms": 0.0,
            "wait_ms": round(wait_ms, 1),
            "passes": 0,
            "itag": None,
            "clients": "cache",
            "outcome": "cache_hit",
        })
        return cached_url

    if not force:
        negative = cache_get(_negative_key(key))
        if negative is not None:
            _inc("cache_hits")
            _raise_negative(negative, video_id)

        cached = cache_get(key)
        if cached is not None:
            _inc("cache_hits")
            logger.debug("Resolver: cache hit for %s", key)
            return _serve_cache(cached)

        # A cached URL is still playable after the cookies died, so only
        # block calls that would need a fresh yt-dlp extraction.
        if _bot_check_active():
            raise BotCheckError("YouTube bot check is active; resolver paused")

    # --- Cache miss: resolve once per key, even under concurrent requests ---
    wait_started = time.perf_counter()
    with ExitStack() as stack:
        # A prefetch waits for the guard before it takes a resolve slot, so it
        # can never occupy the slot a tap would use.
        if prefetch and not dedicated:
            _raise_if_stopped(should_stop)
            stack.enter_context(_PREFETCH_GUARD)

        lock = _resolve_lock(key)
        if prefetch and should_stop is not None:
            # Background prefetch: never pin the single worker behind a tap or
            # a browser ?prefetch=1 request that already resolves this key.
            _raise_if_stopped(should_stop)
            if not lock.acquire(blocking=False):
                raise PrefetchCancelled(
                    "another request is already resolving this key"
                )
            stack.callback(lock.release)
        else:
            stack.enter_context(lock)

        if not force:
            negative = cache_get(_negative_key(key))
            if negative is not None:
                _inc("cache_hits")
                _raise_negative(negative, video_id)
            cached = cache_get(key)
            if cached is not None:
                _inc("cache_hits")
                logger.debug("Resolver: cache filled while waiting for %s", key)
                return _serve_cache(
                    cached, wait_ms=(time.perf_counter() - wait_started) * 1000.0
                )
            if _bot_check_active():
                raise BotCheckError("YouTube bot check is active; resolver paused")

        logger.info("Resolver: cache miss — resolving via yt-dlp for %s", key)
        _raise_if_stopped(should_stop)
        semaphore = _CANARY_SEMAPHORE if dedicated else _RESOLVE_SEMAPHORE
        stack.enter_context(semaphore)
        record["wait_ms"] = round(
            (time.perf_counter() - wait_started) * 1000.0, 1
        )
        _pace_resolve()
        _raise_if_stopped(should_stop)
        use_parallel = (not dedicated) if parallel is None else parallel
        try:
            stream_url, headers, _account = _resolve_with_accounts(
                video_id,
                prefer,
                cookiefile,
                parallel=use_parallel,
                max_gate_wait=_MAX_TAP_GATE_WAIT,
                prefetch=prefetch,
                should_stop=should_stop,
                timings=record,
            )
        except UnavailableError as exc:
            record["outcome"] = "error"
            if not force:
                kind = "video" if isinstance(exc, VideoUnavailableError) else "format"
                cache_set(_negative_key(key), kind, ttl=_NEGATIVE_TTL)
            _record_failure(exc)
            raise
        except (BotCheckError, TransientResolveError) as exc:
            record["outcome"] = "error"
            _record_failure(exc)
            raise

        if prefetch:
            # A superseded job must not populate the cache after cancellation.
            _raise_if_stopped(should_stop)

        try:
            available_at = float(record.get("available_at") or 0.0)
        except (TypeError, ValueError):
            available_at = 0.0
        ttl = _ttl_for_url(stream_url)
        if ttl > 0:
            cache_set(key, stream_url, ttl=ttl)
            cache_set(f"{key}:headers", json.dumps(headers), ttl=ttl)
            cache_set(_gate_key(key), str(available_at), ttl=ttl)
            logger.info(
                "Resolver: cached stream URL for %s (TTL=%ds)", key, int(ttl)
            )
        else:
            cache_delete(_gate_key(key))
            logger.info("Resolver: not caching %s (URL expires too soon)", key)
        _record_success()

    return stream_url


def get_stream_headers(video_id: str, prefer: str = "opus") -> Dict[str, str]:
    """Headers to send to the CDN with the URL from get_stream_url()."""
    raw = cache_get(f"{_cache_key(video_id, prefer)}:headers")
    if raw:
        try:
            return dict(json.loads(raw))
        except (ValueError, TypeError):
            pass
    return dict(_DEFAULT_HEADERS)


def has_cached_stream(video_id: str, prefer: str = "opus") -> bool:
    """
    Whether get_stream_url() would answer from the in-memory cache.

    Monitoring uses this to label a resolve as warm or cold.  It is a cheap
    read; a concurrent request may still fill the cache between this check and
    the resolve, so the label is an observation, not a guarantee.
    """
    try:
        key = _cache_key(_validate(video_id, prefer), prefer)
    except ValueError:
        return False
    return cache_get(key) is not None


def invalidate(video_id: str, prefer: str = "opus") -> None:
    """Forget the cached URL (e.g. the CDN answered 403), so the next call re-resolves."""
    key = _cache_key(video_id, prefer)
    cache_delete(key)
    cache_delete(f"{key}:headers")
    cache_delete(_gate_key(key))
    cache_delete(_negative_key(key))


def verify_cookiefile(
    path: str,
    video_id: str,
    prefer: str = "opus",
) -> bool:
    """
    Prove that *path* is a working cookies file without touching global state.

    Only extraction and format selection are performed: waiting for a pre-roll
    gate is pointless here and would make /cookies slow.
    """
    video_id = _validate(video_id, prefer)
    formats = _extract_formats(video_id, _configured_clients(), cookiefile=path)
    if _select_format(formats, prefer) is None:
        raise FormatUnavailableError(
            f"No supported audio format for video_id={video_id!r}"
        )
    return True
