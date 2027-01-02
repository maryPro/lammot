"""
app/monitoring/perf_stats.py — statistics for the five-track launch test.

Pure functions only: no database, no Telegram, no network.  The orchestrator in
``perf_test`` records what actually happened; this module answers "how fast was
it" and "is this run comparable to the previous one".

Rules that must not drift:

* a failed launch is never counted as 0 ms and never enters the average;
* a track that was served from the resolver cache is not a cold-start success,
  so it does not enter the cold statistics either;
* two runs with different numbers of successful launches are not comparable.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence


@dataclass(frozen=True)
class Category:
    key: str
    emoji: str
    label: str
    language: str
    min_seconds: int
    max_seconds: int

    def accepts(self, duration_seconds: Optional[int]) -> bool:
        if duration_seconds is None:
            return False
        return self.min_seconds <= int(duration_seconds) <= self.max_seconds


# Order matters: it is the order the five tracks are shown and tested in.
CATEGORY_ORDER: tuple[str, ...] = (
    "en_2_3",
    "ru_3_4",
    "zh_4_5",
    "other_5_6",
    "long_7_8",
)

CATEGORIES: Dict[str, Category] = {
    "en_2_3": Category("en_2_3", "🇬🇧", "Английская", "en", 120, 180),
    "ru_3_4": Category("ru_3_4", "🇷🇺", "Русская", "ru", 180, 240),
    "zh_4_5": Category("zh_4_5", "🇨🇳", "Китайская", "zh", 240, 300),
    "other_5_6": Category("other_5_6", "🌍", "Другая", "other", 300, 360),
    "long_7_8": Category("long_7_8", "🎵", "Длинная", "other", 420, 480),
}

CATEGORIES_NEEDED = len(CATEGORY_ORDER)

# A 50 ms difference between medians is noise, not a regression.
SAME_THRESHOLD_MS = 50.0

CACHE_COLD = "cold"
CACHE_WARM = "warm"
CACHE_UNKNOWN = "unknown"


def category_meta(key: str) -> Category:
    return CATEGORIES.get(key) or Category(key, "🎵", "Композиция", "other", 0, 0)


def duration_label(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    total = int(round(float(seconds)))
    return f"{total // 60}:{total % 60:02d}"


def _median(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2.0


@dataclass(frozen=True)
class TrackResult:
    position: int
    video_id: str
    title: str
    language: str
    category: str
    duration_seconds: Optional[int]
    t_resolve_ms: Optional[float] = None
    t_handoff_ms: Optional[float] = None
    t_playing_ms: Optional[float] = None
    total_ms: Optional[float] = None
    ok: bool = False
    cache_status: str = CACHE_COLD
    error: Optional[str] = None
    t_extract_ms: Optional[float] = None
    t_gate_ms: Optional[float] = None
    t_wait_ms: Optional[float] = None
    passes: Optional[int] = None
    itag: Optional[str] = None
    clients: Optional[str] = None

    @property
    def success(self) -> bool:
        """A launch counts only if it played and was not served from the cache."""
        return bool(self.ok) and self.cache_status == CACHE_COLD and self.total_ms is not None

    @property
    def category_meta(self) -> Category:
        return category_meta(self.category)

    def as_row(self) -> Dict[str, Any]:
        return {
            "position": self.position,
            "video_id": self.video_id,
            "title": self.title,
            "language": self.language,
            "category": self.category,
            "duration_seconds": self.duration_seconds,
            "t_resolve_ms": self.t_resolve_ms,
            "t_handoff_ms": self.t_handoff_ms,
            "t_playing_ms": self.t_playing_ms,
            "total_ms": self.total_ms,
            "ok": 1 if self.ok else 0,
            "cache_status": self.cache_status,
            "error": self.error,
        }


@dataclass(frozen=True)
class RunSummary:
    mean_ms: Optional[float] = None
    median_ms: Optional[float] = None
    min_ms: Optional[float] = None
    max_ms: Optional[float] = None
    success_count: int = 0
    fail_count: int = 0
    attempted_count: int = 0
    cold_status: str = CACHE_UNKNOWN

    @property
    def success_rate(self) -> float:
        if self.attempted_count <= 0:
            return 0.0
        return self.success_count / self.attempted_count

    @property
    def complete(self) -> bool:
        return self.success_count >= CATEGORIES_NEEDED

    def as_row(self) -> Dict[str, Any]:
        return {
            "mean_ms": self.mean_ms,
            "median_ms": self.median_ms,
            "min_ms": self.min_ms,
            "max_ms": self.max_ms,
            "success_count": self.success_count,
            "fail_count": self.fail_count,
            "attempted_count": self.attempted_count,
            "cold_status": self.cold_status,
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "RunSummary":
        def number(key: str) -> Optional[float]:
            value = row.get(key)
            if value is None or isinstance(value, bool):
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        return cls(
            mean_ms=number("mean_ms"),
            median_ms=number("median_ms"),
            min_ms=number("min_ms"),
            max_ms=number("max_ms"),
            success_count=int(row.get("success_count") or 0),
            fail_count=int(row.get("fail_count") or 0),
            attempted_count=int(row.get("attempted_count") or 0),
            cold_status=str(row.get("cold_status") or CACHE_UNKNOWN),
        )


@dataclass(frozen=True)
class Comparison:
    comparable: bool
    previous_median_ms: Optional[float] = None
    current_median_ms: Optional[float] = None
    delta_ms: Optional[float] = None
    delta_percent: Optional[float] = None
    direction: str = "unknown"  # faster | slower | same | unknown
    reason: str = ""


def summarize(tracks: Iterable[TrackResult]) -> RunSummary:
    items: List[TrackResult] = list(tracks)
    values = [float(item.total_ms) for item in items if item.success and item.total_ms is not None]

    successes = len(values)
    attempted = len(items)
    fails = attempted - successes

    if not items:
        cold_status = CACHE_UNKNOWN
    else:
        cold = sum(1 for item in items if item.cache_status == CACHE_COLD)
        if cold == attempted:
            cold_status = CACHE_COLD
        elif cold == 0:
            cold_status = CACHE_WARM
        else:
            cold_status = "mixed"

    if not values:
        return RunSummary(
            success_count=0,
            fail_count=fails,
            attempted_count=attempted,
            cold_status=cold_status,
        )

    return RunSummary(
        mean_ms=sum(values) / successes,
        median_ms=_median(values),
        min_ms=min(values),
        max_ms=max(values),
        success_count=successes,
        fail_count=fails,
        attempted_count=attempted,
        cold_status=cold_status,
    )


def compare(current: RunSummary, previous: Optional[RunSummary]) -> Optional[Comparison]:
    """Median-to-median comparison, only when both runs are full 5/5."""
    if previous is None:
        return None

    if not current.complete or not previous.complete:
        return Comparison(
            comparable=False,
            previous_median_ms=previous.median_ms,
            current_median_ms=current.median_ms,
            reason="в одной из проверок меньше 5 успешных запусков",
        )

    if current.median_ms is None or previous.median_ms is None:
        return Comparison(
            comparable=False,
            previous_median_ms=previous.median_ms,
            current_median_ms=current.median_ms,
            reason="медиана не определена",
        )

    delta = float(current.median_ms) - float(previous.median_ms)
    percent = (delta / float(previous.median_ms) * 100.0) if previous.median_ms else None
    if abs(delta) <= SAME_THRESHOLD_MS:
        direction = "same"
    elif delta < 0:
        direction = "faster"
    else:
        direction = "slower"

    return Comparison(
        comparable=True,
        previous_median_ms=float(previous.median_ms),
        current_median_ms=float(current.median_ms),
        delta_ms=delta,
        delta_percent=percent,
        direction=direction,
    )


def percent_label(value: Optional[float]) -> str:
    if value is None or math.isnan(value):
        return "—"
    return f"{abs(value):.0f}%"


def seconds_label(ms: Optional[float]) -> str:
    if ms is None:
        return "—"
    return f"{float(ms) / 1000.0:.1f} сек."
