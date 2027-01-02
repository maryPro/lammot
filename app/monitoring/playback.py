"""
app/monitoring/playback.py — server-side timing history from perf.jsonl.

Phase 2 does not add new probes: the existing timing logs in app/main.py call
``record_event`` next to the ``logger.info`` line, and this module turns those
lines into aggregates.  Everything here is server-side (resolve, CDN, first
byte); it never claims what the user heard in their headphones.

The file is append-only JSONL with size rotation, so a crash cannot corrupt
earlier samples and the history survives restarts.  A broken line is skipped,
never fatal.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from app.monitoring import events, host

PERF_FILE = "perf.jsonl"
MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 3
WINDOW_DAYS = 7
MIN_SAMPLES_FOR_P95 = 20

KINDS: Dict[str, str] = {
    "stream": "resolve_ms",
    "audio": "first_chunk_ms",
    "cdn_warm": "ttfb_ms",
    "canary": "duration_ms",
}

_TIMEOUT_ERRORS = {"timeout", "timeouterror", "asyncio.timeouterror"}


@dataclass(frozen=True)
class Aggregate:
    kind: str
    metric: str
    count: int = 0
    ok: int = 0
    fail: int = 0
    timeout: int = 0
    samples: int = 0
    avg: Optional[float] = None
    median: Optional[float] = None
    p95: Optional[float] = None
    max: Optional[float] = None
    first_ts: Optional[datetime] = None
    last_ts: Optional[datetime] = None

    @property
    def enough_for_p95(self) -> bool:
        return self.samples >= MIN_SAMPLES_FOR_P95


def perf_path(monitor_dir: Optional[os.PathLike[str] | str] = None) -> Path:
    if monitor_dir is None:
        monitor_dir = os.getenv("MONITOR_DIR", "/data/monitoring")
    return Path(monitor_dir) / PERF_FILE


def record_event(
    kind: str,
    *,
    monitor_dir: Optional[os.PathLike[str] | str] = None,
    **fields: Any,
) -> None:
    """Append one timing sample; a monitoring failure never breaks a request."""
    try:
        payload: Dict[str, Any] = {"ts": events.iso_now(), "kind": kind}
        payload.update(events.redact(fields))
        events.append_jsonl(
            perf_path(monitor_dir), payload, max_bytes=MAX_BYTES, backups=BACKUPS
        )
    except Exception:  # noqa: BLE001 - monitoring must never raise into a request
        return


def _paths(monitor_dir: Optional[os.PathLike[str] | str]) -> List[Path]:
    base = perf_path(monitor_dir)
    return [base] + [
        base.with_name(f"{base.name}.{index}") for index in range(1, BACKUPS + 1)
    ]


def read_events(
    monitor_dir: Optional[os.PathLike[str] | str] = None,
    *,
    days: float = WINDOW_DAYS,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    reference = now or datetime.now(timezone.utc)
    cutoff = reference - timedelta(days=days) if days is not None else None
    records: List[Dict[str, Any]] = []
    for path in _paths(monitor_dir):
        for record in events.read_jsonl_tail(path, max_bytes=MAX_BYTES):
            ts = host.parse_ts(record.get("ts"))
            if ts is None:
                continue
            if cutoff is not None and ts < cutoff:
                continue
            record["_ts"] = ts
            records.append(record)
    records.sort(key=lambda item: item["_ts"])
    return records


def percentile(values: Iterable[float], p: float) -> Optional[float]:
    """Nearest-rank percentile; None for an empty set."""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    if p <= 0:
        return ordered[0]
    if p >= 100:
        return ordered[-1]
    rank = max(1, math.ceil(p / 100.0 * len(ordered)))
    return ordered[rank - 1]


def _median(values: List[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _numeric(record: Dict[str, Any], metric: str) -> Optional[float]:
    value = record.get(metric)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if number >= 0 else None
    return None


def aggregate(
    records: Iterable[Dict[str, Any]], *, kind: str, metric: str
) -> Aggregate:
    items = [record for record in records if record.get("kind") == kind]
    values: List[float] = []
    ok = fail = timeout = 0
    for record in items:
        if record.get("ok") is True:
            ok += 1
        elif record.get("ok") is False:
            fail += 1
        error = str(record.get("error") or "").strip().lower()
        if error in _TIMEOUT_ERRORS:
            timeout += 1
        number = _numeric(record, metric)
        if number is not None:
            values.append(number)

    timestamps = [record["_ts"] for record in items if record.get("_ts") is not None]
    samples = len(values)
    return Aggregate(
        kind=kind,
        metric=metric,
        count=len(items),
        ok=ok,
        fail=fail,
        timeout=timeout,
        samples=samples,
        avg=(sum(values) / samples) if samples else None,
        median=_median(values),
        p95=percentile(values, 95) if samples >= MIN_SAMPLES_FOR_P95 else None,
        max=max(values) if values else None,
        first_ts=min(timestamps) if timestamps else None,
        last_ts=max(timestamps) if timestamps else None,
    )


def warm_cold(records: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Split resolve_ms by the resolver cache label recorded next to it."""
    mapping = {"hit": "warm", "miss": "cold"}
    buckets: Dict[str, List[float]] = {"warm": [], "cold": []}
    for record in records:
        if record.get("kind") not in ("stream", "audio"):
            continue
        bucket = mapping.get(record.get("cache"))
        if bucket is None:
            continue
        number = _numeric(record, "resolve_ms")
        if number is not None:
            buckets[bucket].append(number)
    return {
        name: {
            "count": len(values),
            "avg": (sum(values) / len(values)) if values else None,
        }
        for name, values in buckets.items()
    }


def canary_fail_streak(records: Iterable[Dict[str, Any]]) -> int:
    """Trailing consecutive canary failures, newest last."""
    canaries = sorted(
        (record for record in records if record.get("kind") == "canary"),
        key=lambda item: item.get("_ts") or datetime.min.replace(tzinfo=timezone.utc),
    )
    streak = 0
    for record in reversed(canaries):
        if record.get("ok") is False:
            streak += 1
        else:
            break
    return streak


def summarize(
    monitor_dir: Optional[os.PathLike[str] | str] = None,
    *,
    now: Optional[datetime] = None,
    days: float = WINDOW_DAYS,
) -> Dict[str, Aggregate]:
    records = read_events(monitor_dir, days=days, now=now)
    return {
        kind: aggregate(records, kind=kind, metric=metric)
        for kind, metric in KINDS.items()
    }
