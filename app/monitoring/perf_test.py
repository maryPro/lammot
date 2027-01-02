"""
app/monitoring/perf_test.py — the manual "▶️ Проверить сейчас" run.

What it does, in order:

1. picks one unused track per category from the curated catalog;
2. for each track resolves a fresh stream URL (no cache reads, dedicated
   resolver slot so a tap is never queued behind the test);
3. signs a short-lived ``/audio`` link and asks the ``perf-browser`` sidecar to
   play it in a headless Chromium;
4. records the time from the simulated tap to the browser's ``playing`` event;
5. writes the run and its tracks to SQLite and edits the Telegram message.

Honesty rules from the specification: a failed launch is never 0 ms, a track
served from the resolver cache is not a cold-start success, a missing catalog is
reported instead of being filled with repeats, and only one run may exist at a
time.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence

from app import database, resolver
from app.monitoring import playback as monitoring_playback
from app.monitoring.perf_client import MeasureResult
from app.monitoring.perf_stats import (
    CATEGORIES_NEEDED,
    Comparison,
    RunSummary,
    TrackResult,
    compare,
    summarize,
)

logger = logging.getLogger("lammot.monitoring")

STARTED = "started"
BUSY = "busy"
COOLDOWN = "cooldown"
BOT_CHECK = "bot_check"
NO_CATALOG = "no_catalog"
UNAVAILABLE = "unavailable"

STAGE_START = "start"
STAGE_PROGRESS = "progress"
STAGE_DONE = "done"

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_INCOMPLETE = "incomplete"
STATUS_FAILED = "failed"
STATUS_ABORTED = "aborted"

# Run statuses that end the run with a warning even when tracks succeeded.
_FAILED_REASONS = {
    "bot_check",
    "perf_env_unavailable",
    "run_timeout",
    "internal_error",
    "aborted",
}

# A dead sidecar would fail every remaining track the same way: stop early.
_ABORT_ERRORS = ("bot_check", "perf_env_unavailable")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class ResolveOutcome:
    """Resolved URL plus the resolver's per-track timings."""

    url: str
    timings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Runtime:
    pick_tracks: Optional[Callable[[], Awaitable[List[Dict[str, Any]]]]] = None
    mark_used: Optional[Callable[[Sequence[str], str], Awaitable[None]]] = None
    create_run: Optional[Callable[[str, str], Awaitable[None]]] = None
    add_track: Optional[Callable[[str, Mapping[str, Any]], Awaitable[None]]] = None
    finish_run: Optional[
        Callable[[str, Mapping[str, Any]], Awaitable[None]]
    ] = None
    last_run: Optional[Callable[[], Awaitable[Optional[Dict[str, Any]]]]] = None
    previous_run: Optional[
        Callable[[str], Awaitable[Optional[Dict[str, Any]]]]
    ] = None
    abort_stale: Optional[Callable[[], Awaitable[int]]] = None
    resolve: Optional[Callable[[str, str], Awaitable[Any]]] = None
    measure: Optional[Callable[[str, int], Awaitable[MeasureResult]]] = None
    sign_url: Optional[Callable[[str, str], str]] = None
    has_cached: Callable[[str, str], bool] = resolver.has_cached_stream
    resolver_state: Callable[[], Mapping[str, Any]] = resolver.get_state
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    track_timeout: float = 45.0
    run_timeout: float = 300.0
    cooldown: float = 60.0
    fmt: str = "opus"

    @property
    def ready(self) -> bool:
        required = (
            self.pick_tracks,
            self.mark_used,
            self.create_run,
            self.add_track,
            self.finish_run,
            self.last_run,
            self.previous_run,
            self.resolve,
            self.measure,
            self.sign_url,
        )
        return all(item is not None for item in required)


@dataclass
class PerfView:
    stage: str
    status: str = STATUS_RUNNING
    run_id: str = ""
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    results: List[TrackResult] = field(default_factory=list)
    progress_total: int = 0
    current_category: Optional[str] = None
    estimated_seconds: Optional[int] = None
    remaining_seconds: Optional[int] = None
    summary: RunSummary = field(default_factory=RunSummary)
    comparison: Optional[Comparison] = None
    error: Optional[str] = None

    @property
    def progress_done(self) -> int:
        return len(self.results)

    @property
    def last(self) -> Optional[TrackResult]:
        return self.results[-1] if self.results else None


_runtime: Optional[Runtime] = None
_active: Optional[asyncio.Task] = None
_cooldown_until: Optional[float] = None
_last_run_id: Optional[str] = None
_last_results: List[TrackResult] = []


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------
async def _default_resolve(video_id: str, fmt: str) -> ResolveOutcome:
    timings: Dict[str, Any] = {}
    url = await asyncio.to_thread(
        lambda: resolver.get_stream_url(
            video_id, fmt, force=True, dedicated=True, parallel=True, timings=timings
        )
    )
    return ResolveOutcome(url=url, timings=timings)


async def _default_abort_stale() -> int:
    return await database.perf_abort_stale_runs()


def configure(**overrides: Any) -> Runtime:
    """Install the runtime; every dependency can be replaced (tests, main.py)."""
    global _runtime, _active, _cooldown_until, _last_run_id, _last_results
    _cooldown_until = None
    _last_run_id = None
    _last_results = []
    defaults: Dict[str, Any] = {
        "pick_tracks": None,
        "mark_used": None,
        "create_run": None,
        "add_track": None,
        "finish_run": None,
        "last_run": None,
        "previous_run": None,
        "abort_stale": _default_abort_stale,
        "resolve": _default_resolve,
        "measure": None,
        "sign_url": None,
        "has_cached": resolver.has_cached_stream,
        "resolver_state": resolver.get_state,
        "now": lambda: datetime.now(timezone.utc),
        "clock": time.monotonic,
        "wall": time.time,
        "track_timeout": _env_float("PERF_TRACK_TIMEOUT_SECONDS", 45.0),
        "run_timeout": _env_float("PERF_RUN_TIMEOUT_SECONDS", 300.0),
        "cooldown": _env_float("PERF_RUN_COOLDOWN_SECONDS", 60.0),
        "fmt": (os.getenv("PERF_FORMAT", "opus").strip() or "opus"),
    }
    defaults.update(overrides)
    _runtime = Runtime(**defaults)
    return _runtime


def reset() -> None:
    global _runtime, _active, _cooldown_until, _last_run_id, _last_results
    _runtime = None
    _active = None
    _cooldown_until = None
    _last_run_id = None
    _last_results = []


def active() -> bool:
    return _active is not None and not _active.done()


async def join() -> None:
    """Await the running task (tests and shutdown)."""
    task = _active
    if task is None:
        return
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001 - the run already recorded its failure
        pass


async def recover() -> int:
    """Close runs a crash left in 'running'."""
    runtime = _runtime
    if runtime is None or runtime.abort_stale is None:
        return 0
    return await runtime.abort_stale()


async def shutdown() -> None:
    global _active
    task = _active
    if task is None:
        return
    if not task.done():
        task.cancel()
    await join()
    _active = None


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------
def _new_run_id(now: datetime) -> str:
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"


async def _estimate_seconds(runtime: Runtime, total: int) -> int:
    fallback = 60
    if runtime.last_run is None:
        return fallback
    try:
        previous = await runtime.last_run()
    except Exception:  # noqa: BLE001 - an estimate is never worth failing over
        return fallback
    if not previous:
        return fallback
    median = previous.get("median_ms")
    if not isinstance(median, (int, float)) or median <= 0:
        return fallback
    estimate = float(median) * max(1, total) / 1000.0
    return int(min(300, max(20, round(estimate))))


async def start(notify: Callable[[PerfView], Awaitable[None]]) -> str:
    """Begin a run and return immediately; ``notify`` receives every state."""
    global _active, _cooldown_until

    runtime = _runtime
    if runtime is None or not runtime.ready:
        return UNAVAILABLE
    if active():
        return BUSY
    if _cooldown_until is not None and runtime.clock() < _cooldown_until:
        return COOLDOWN

    state = runtime.resolver_state() or {}
    if str(state.get("status") or "") == "bot_check":
        return BOT_CHECK

    try:
        picks = await runtime.pick_tracks()  # type: ignore[misc]
    except Exception:  # noqa: BLE001
        logger.exception("perf test: catalog read failed")
        return UNAVAILABLE
    if not picks:
        return NO_CATALOG

    plan: List[Dict[str, Any]] = []
    for position, entry in enumerate(picks[:CATEGORIES_NEEDED], start=1):
        plan.append({**dict(entry), "position": position})

    started_at = runtime.now()
    run_id = _new_run_id(started_at)
    try:
        await runtime.create_run(run_id, started_at.isoformat())  # type: ignore[misc]
    except Exception:  # noqa: BLE001
        logger.exception("perf test: could not create the run row")
        return UNAVAILABLE

    view = PerfView(
        stage=STAGE_START,
        status=STATUS_RUNNING,
        run_id=run_id,
        started_at=started_at,
        progress_total=len(plan),
        estimated_seconds=await _estimate_seconds(runtime, len(plan)),
    )
    _active = asyncio.create_task(_run(runtime, run_id, plan, notify, view))
    return STARTED


# ---------------------------------------------------------------------------
# The run itself
# ---------------------------------------------------------------------------
def _failed(
    track: Mapping[str, Any],
    error: str,
    *,
    cache_status: str = "cold",
    t_resolve_ms: Optional[float] = None,
    t_extract_ms: Optional[float] = None,
    t_gate_ms: Optional[float] = None,
    t_wait_ms: Optional[float] = None,
    passes: Optional[int] = None,
    itag: Optional[str] = None,
    clients: Optional[str] = None,
) -> TrackResult:
    return TrackResult(
        position=int(track.get("position") or 0),
        video_id=str(track.get("video_id") or ""),
        title=str(track.get("title") or ""),
        language=str(track.get("language") or ""),
        category=str(track.get("category") or ""),
        duration_seconds=track.get("duration_seconds"),
        t_resolve_ms=t_resolve_ms,
        ok=False,
        cache_status=cache_status,
        error=error,
        t_extract_ms=t_extract_ms,
        t_gate_ms=t_gate_ms,
        t_wait_ms=t_wait_ms,
        passes=passes,
        itag=itag,
        clients=clients,
    )


def _status_for(summary: RunSummary, plan: Sequence[Mapping[str, Any]], error: Optional[str]) -> str:
    if error in _FAILED_REASONS:
        return STATUS_FAILED
    if len(plan) < CATEGORIES_NEEDED:
        return STATUS_INCOMPLETE
    if summary.success_count >= len(plan):
        return STATUS_COMPLETED
    return STATUS_INCOMPLETE if summary.success_count else STATUS_FAILED


def _timing_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _timing_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _timing_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _timing_fields(timings: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "t_extract_ms": _timing_number(timings.get("extract_ms")),
        "t_gate_ms": _timing_number(timings.get("gate_ms")),
        "t_wait_ms": _timing_number(timings.get("wait_ms")),
        "passes": _timing_int(timings.get("passes")),
        "itag": _timing_text(timings.get("itag")),
        "clients": _timing_text(timings.get("clients")),
    }


def _track_event(result: TrackResult) -> Dict[str, Any]:
    return {
        "video_id": result.video_id,
        "position": result.position,
        "title": result.title,
        "language": result.language,
        "category": result.category,
        "ok": result.ok,
        "error": result.error,
        "cache_status": result.cache_status,
        "t_resolve_ms": result.t_resolve_ms,
        "t_extract_ms": result.t_extract_ms,
        "t_gate_ms": result.t_gate_ms,
        "t_wait_ms": result.t_wait_ms,
        "t_handoff_ms": result.t_handoff_ms,
        "t_playing_ms": result.t_playing_ms,
        "total_ms": result.total_ms,
        "passes": result.passes,
        "itag": result.itag,
        "clients": result.clients,
    }


async def _measure_track(runtime: Runtime, track: Mapping[str, Any]) -> TrackResult:
    video_id = str(track.get("video_id") or "")
    fmt = runtime.fmt
    cache_status = "cold" if not runtime.has_cached(video_id, fmt) else "warm"

    t0 = runtime.clock()
    wall0 = runtime.wall()
    try:
        resolved = await runtime.resolve(video_id, fmt)  # type: ignore[misc]
    except resolver.BotCheckError:
        return _failed(track, "bot_check", cache_status=cache_status)
    except resolver.UnavailableError:
        return _failed(track, "source_unavailable", cache_status=cache_status)
    except resolver.TransientResolveError:
        return _failed(track, "transient", cache_status=cache_status)
    except asyncio.TimeoutError:
        return _failed(track, "resolve_timeout", cache_status=cache_status)
    except Exception:  # noqa: BLE001 - one broken track must not end the run
        logger.exception("perf test: resolve failed for %s", video_id)
        return _failed(track, "resolve_error", cache_status=cache_status)

    if isinstance(resolved, ResolveOutcome):
        timings: Mapping[str, Any] = resolved.timings or {}
    else:
        timings = {}
    tech = _timing_fields(timings)

    t_resolve_ms = (runtime.clock() - t0) * 1000.0
    try:
        audio_url = runtime.sign_url(video_id, fmt)  # type: ignore[misc]
    except Exception:  # noqa: BLE001
        return _failed(
            track,
            "sign_error",
            cache_status=cache_status,
            t_resolve_ms=t_resolve_ms,
            **tech,
        )

    try:
        result = await runtime.measure(  # type: ignore[misc]
            audio_url, int(runtime.track_timeout * 1000)
        )
    except Exception:  # noqa: BLE001
        logger.exception("perf test: sidecar failed for %s", video_id)
        return _failed(
            track,
            "perf_env_unavailable",
            cache_status=cache_status,
            t_resolve_ms=t_resolve_ms,
            **tech,
        )

    if not result.ok or result.playing_ms is None:
        if result.media_error_code:
            logger.warning(
                "perf test: browser media error %s for %s",
                result.media_error_code,
                video_id,
            )
        return _failed(
            track,
            result.error or "media_error",
            cache_status=cache_status,
            t_resolve_ms=t_resolve_ms,
            **tech,
        )

    handoff_ms: Optional[float] = None
    if result.received_at is not None:
        handoff_ms = (result.received_at - wall0) * 1000.0

    total_ms: Optional[float] = None
    if result.playing_at is not None and result.playing_at >= wall0:
        total_ms = (result.playing_at - wall0) * 1000.0
    else:
        # Clocks between containers disagree; fall back to the phases we know.
        total_ms = t_resolve_ms + (handoff_ms or 0.0) + float(result.playing_ms)

    if total_ms is None or total_ms <= 0:
        return _failed(
            track,
            "no_playing_time",
            cache_status=cache_status,
            t_resolve_ms=t_resolve_ms,
            **tech,
        )

    return TrackResult(
        position=int(track.get("position") or 0),
        video_id=video_id,
        title=str(track.get("title") or ""),
        language=str(track.get("language") or ""),
        category=str(track.get("category") or ""),
        duration_seconds=track.get("duration_seconds"),
        t_resolve_ms=t_resolve_ms,
        t_handoff_ms=handoff_ms,
        t_playing_ms=float(result.playing_ms),
        total_ms=total_ms,
        ok=True,
        cache_status=cache_status,
        error=None,
        **tech,
    )


async def _measure_one(runtime: Runtime, track: Mapping[str, Any]) -> TrackResult:
    result = await _measure_track(runtime, track)
    try:
        monitoring_playback.record_event("perf_track", **_track_event(result))
    except Exception:  # noqa: BLE001 - monitoring must never break a run
        logger.debug("perf test: could not record the perf_track event", exc_info=True)
    return result


def _previous_summary(run: Optional[Mapping[str, Any]]) -> Optional[RunSummary]:
    if not run:
        return None
    return RunSummary.from_row(run)


async def _run(
    runtime: Runtime,
    run_id: str,
    plan: List[Dict[str, Any]],
    notify: Callable[[PerfView], Awaitable[None]],
    view: PerfView,
) -> None:
    global _active, _cooldown_until, _last_run_id, _last_results

    results: List[TrackResult] = []
    error: Optional[str] = None
    deadline = runtime.clock() + runtime.run_timeout
    view.results = results

    try:
        await notify(replace(view, results=list(results)))
        for track in plan:
            view.current_category = str(track.get("category") or "")
            remaining = deadline - runtime.clock()
            if remaining <= 0:
                error = "run_timeout"
                break
            try:
                result = await asyncio.wait_for(
                    _measure_one(runtime, track),
                    timeout=min(runtime.track_timeout, remaining),
                )
            except asyncio.TimeoutError:
                result = _failed(track, "track_timeout")
            results.append(result)

            try:
                await runtime.mark_used([result.video_id], runtime.now().isoformat())  # type: ignore[misc]
            except Exception:  # noqa: BLE001
                logger.exception("perf test: could not mark %s used", result.video_id)
            try:
                await runtime.add_track(run_id, result.as_row())  # type: ignore[misc]
            except Exception:  # noqa: BLE001
                logger.exception("perf test: could not store the result of %s", result.video_id)

            if result.error in _ABORT_ERRORS:
                error = result.error
                break

            view.summary = summarize(results)
            if view.estimated_seconds and view.started_at is not None:
                elapsed = max(
                    0.0, (runtime.now() - view.started_at).total_seconds()
                )
                view.remaining_seconds = max(
                    0, int(round(view.estimated_seconds - elapsed))
                )
            else:
                view.remaining_seconds = max(0, int(deadline - runtime.clock()))
            view.stage = STAGE_PROGRESS
            await notify(replace(view, results=list(results)))
    except asyncio.CancelledError:
        error = "aborted"
        raise
    except Exception:  # noqa: BLE001
        logger.exception("perf test: run %s failed", run_id)
        error = "internal_error"
    finally:
        summary = summarize(results)
        status = _status_for(summary, plan, error)
        finished_at = runtime.now()
        try:
            previous = await runtime.previous_run(run_id)  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            previous = None
        comparison = compare(summary, _previous_summary(previous))

        try:
            await runtime.finish_run(  # type: ignore[misc]
                run_id,
                summary.as_row(),
                status=status,
                notes=error or "",
                finished_at=finished_at.isoformat(),
            )
        except Exception:  # noqa: BLE001
            logger.exception("perf test: could not finish run %s", run_id)

        view.stage = STAGE_DONE
        view.status = status
        view.finished_at = finished_at
        view.summary = summary
        view.comparison = comparison
        view.error = error
        view.current_category = None
        view.remaining_seconds = 0

        _active = None
        _cooldown_until = runtime.clock() + runtime.cooldown
        _last_run_id = run_id
        _last_results = list(results)

        try:
            await notify(view)
        except Exception:  # noqa: BLE001 - Telegram must not break the run record
            logger.warning("perf test: final message failed")


# ---------------------------------------------------------------------------
# Reading the history
# ---------------------------------------------------------------------------
def _parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def track_from_row(row: Mapping[str, Any]) -> TrackResult:
    def number(key: str) -> Optional[float]:
        value = row.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    duration = row.get("duration_seconds")
    return TrackResult(
        position=int(row.get("position") or 0),
        video_id=str(row.get("video_id") or ""),
        title=str(row.get("title") or ""),
        language=str(row.get("language") or ""),
        category=str(row.get("category") or ""),
        duration_seconds=int(duration) if isinstance(duration, (int, float)) else None,
        t_resolve_ms=number("t_resolve_ms"),
        t_handoff_ms=number("t_handoff_ms"),
        t_playing_ms=number("t_playing_ms"),
        total_ms=number("total_ms"),
        ok=bool(row.get("ok")),
        cache_status=str(row.get("cache_status") or "unknown"),
        error=row.get("error"),
    )


async def last_report() -> Optional[PerfView]:
    """The newest finished run, rendered the same way as a live one."""
    runtime = _runtime
    if runtime is None or runtime.last_run is None:
        return None
    try:
        run = await runtime.last_run()
    except Exception:  # noqa: BLE001
        logger.exception("perf test: could not read the last run")
        return None
    if not run:
        return None

    results = [track_from_row(row) for row in run.get("tracks") or []]
    if _last_run_id == str(run.get("id") or ""):
        recent = {result.position: result for result in _last_results}
        results = [
            replace(
                result,
                t_extract_ms=recent[result.position].t_extract_ms,
                t_gate_ms=recent[result.position].t_gate_ms,
                t_wait_ms=recent[result.position].t_wait_ms,
                passes=recent[result.position].passes,
                itag=recent[result.position].itag,
                clients=recent[result.position].clients,
            )
            if result.position in recent
            else result
            for result in results
        ]
    summary = RunSummary.from_row(run)
    try:
        previous = await runtime.previous_run(run["id"]) if runtime.previous_run else None
    except Exception:  # noqa: BLE001
        previous = None

    return PerfView(
        stage=STAGE_DONE,
        status=str(run.get("status") or STATUS_FAILED),
        run_id=str(run.get("id") or ""),
        started_at=_parse_ts(run.get("started_at")),
        finished_at=_parse_ts(run.get("finished_at")),
        results=results,
        progress_total=len(results),
        summary=summary,
        comparison=compare(summary, _previous_summary(previous)),
        error=(run.get("notes") or None),
    )


async def catalog_summary() -> Optional[Dict[str, Any]]:
    """How many unused tracks are left; None when the table cannot be read."""
    try:
        return await database.perf_catalog_counts()
    except Exception as exc:  # noqa: BLE001 - the screen must still render
        logger.warning("perf test: catalog counters unavailable (%s)", type(exc).__name__)
        return None
