"""
app/monitoring/host.py — host metrics without a Docker socket.

The container has no access to Docker; a host cron job (deploy/ops-collector.sh)
writes one JSON sample per minute into /data/ops.  This module reads that file
plus /proc and cgroup files.  Everything is read-only and cheap: no sleeps, no
subprocesses.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SAMPLE_INTERVAL_SECONDS = 60
OPS_RETENTION_DAYS = 7


@dataclass(frozen=True)
class ProcSnapshot:
    cpu_total_ticks: int
    cpu_idle_ticks: int
    load1: Optional[float]
    mem_total_bytes: int
    mem_available_bytes: int
    uptime_seconds: float


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def read_proc(proc_root: os.PathLike[str] | str = "/proc") -> ProcSnapshot:
    root = Path(proc_root)
    total = idle = 0
    stat = _read_text(root / "stat") or ""
    for line in stat.splitlines():
        if line.startswith("cpu "):
            fields = line.split()[1:]
            numbers = [int(field) for field in fields if field.lstrip("-").isdigit()]
            if len(numbers) >= 5:
                total = sum(numbers[:8])
                idle = numbers[3] + numbers[4]
            break

    mem_total = mem_available = 0
    meminfo = _read_text(root / "meminfo") or ""
    for line in meminfo.splitlines():
        if line.startswith("MemTotal:"):
            mem_total = int(line.split()[1]) * 1024
        elif line.startswith("MemAvailable:"):
            mem_available = int(line.split()[1]) * 1024

    uptime = 0.0
    raw_uptime = _read_text(root / "uptime")
    if raw_uptime:
        try:
            uptime = float(raw_uptime.split()[0])
        except (IndexError, ValueError):
            uptime = 0.0

    load1: Optional[float] = None
    raw_load = _read_text(root / "loadavg")
    if raw_load:
        try:
            load1 = float(raw_load.split()[0])
        except (IndexError, ValueError):
            load1 = None

    return ProcSnapshot(total, idle, load1, mem_total, mem_available, uptime)


def cpu_percent(previous: ProcSnapshot, current: ProcSnapshot) -> Optional[float]:
    """CPU usage between two /proc/stat samples; None when the delta is zero."""
    total_delta = current.cpu_total_ticks - previous.cpu_total_ticks
    idle_delta = current.cpu_idle_ticks - previous.cpu_idle_ticks
    if total_delta <= 0 or idle_delta < 0:
        return None
    used = total_delta - idle_delta
    return max(0.0, min(100.0, used / total_delta * 100.0))


def read_cgroup(root: os.PathLike[str] | str = "/sys/fs/cgroup") -> Optional[tuple[int, int]]:
    """(memory.current, memory.max) from cgroup v2, or None when unavailable."""
    base = Path(root)
    current = _read_text(base / "memory.current")
    limit = _read_text(base / "memory.max")
    if not current or not limit:
        return None
    try:
        return int(current.strip()), int(limit.strip())
    except ValueError:
        return None


def parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def ops_dir_path(ops_dir: Optional[os.PathLike[str] | str] = None) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    return Path(os.getenv("MONITOR_OPS_DIR", "/data/ops"))


def _file_date(path: Path) -> Optional[datetime]:
    stem = path.stem.removeprefix("ops-")
    try:
        return datetime.strptime(stem, "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def read_ops_samples(
    ops_dir: Optional[os.PathLike[str] | str] = None,
    *,
    hours: Optional[float] = 24,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    base = ops_dir_path(ops_dir)
    if not base.is_dir():
        return []
    cutoff = None
    files = sorted(base.glob("ops-*.jsonl"))
    if hours is not None:
        reference = now or datetime.now(timezone.utc)
        cutoff = reference - timedelta(hours=hours)
        # A 24 h window can only need today's and yesterday's file; reading the
        # whole 7-day retention every 30 s is wasted work.
        first_day = cutoff.date()

        def _recent(path: Path) -> bool:
            file_date = _file_date(path)
            return file_date is None or file_date.date() >= first_day

        files = [path for path in files if _recent(path)]
    samples: List[Dict[str, Any]] = []
    for path in files:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        sample = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(sample, dict):
                        continue
                    ts = parse_ts(sample.get("ts"))
                    if ts is None:
                        continue
                    if cutoff is not None and ts < cutoff:
                        continue
                    sample["_ts"] = ts
                    samples.append(sample)
        except OSError:
            continue
    samples.sort(key=lambda item: item["_ts"])
    return samples


def latest_sample(samples: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return samples[-1] if samples else None


def sample_age_seconds(sample: Dict[str, Any], *, now: Optional[datetime] = None) -> Optional[float]:
    ts = sample.get("_ts") or parse_ts(sample.get("ts"))
    if ts is None:
        return None
    reference = now or datetime.now(timezone.utc)
    return max(0.0, (reference - ts).total_seconds())


def container(sample: Dict[str, Any]) -> Dict[str, Any]:
    value = sample.get("container")
    return value if isinstance(value, dict) else {}


def container_uptime_seconds(
    sample: Dict[str, Any], *, now: Optional[datetime] = None
) -> Optional[float]:
    started = parse_ts(container(sample).get("started_at"))
    if started is None:
        return None
    reference = now or datetime.now(timezone.utc)
    return max(0.0, (reference - started).total_seconds())


def restarts_24h(samples: List[Dict[str, Any]]) -> Optional[int]:
    """Growth of RestartCount inside the window, not the cumulative field."""
    counts = [
        container(sample).get("restart_count")
        for sample in samples
        if isinstance(container(sample).get("restart_count"), int)
    ]
    if len(counts) < 2:
        return None
    first, last = int(counts[0]), int(counts[-1])
    if last >= first:
        return last - first
    # The container was recreated inside the window; the counter restarted.
    return last


def cold_start_seconds(sample: Dict[str, Any]) -> Optional[float]:
    """StartedAt → Start of the first successful healthcheck in Health.Log."""
    graph = container(sample)
    started = parse_ts(graph.get("started_at"))
    if started is None:
        return None
    log = graph.get("health_log")
    if not isinstance(log, list):
        return None
    for item in log:
        if not isinstance(item, dict):
            continue
        if item.get("ExitCode") not in (0, "0"):
            continue
        check_start = parse_ts(item.get("Start"))
        if check_start is None or check_start < started:
            continue
        return max(0.0, (check_start - started).total_seconds())
    return None


def downtime_seconds(
    samples: List[Dict[str, Any]],
    *,
    now: Optional[datetime] = None,
    interval: float = SAMPLE_INTERVAL_SECONDS,
) -> tuple[float, int, int]:
    """
    Estimate downtime from sampler gaps and non-healthy samples.

    Returns (seconds, missing_samples, unhealthy_samples).  Granularity equals
    the sampler interval, so the report must call this an estimate.
    """
    if not samples:
        return 0.0, 0, 0
    seconds = 0.0
    missing = 0
    threshold = interval * 1.5
    previous = samples[0].get("_ts") or parse_ts(samples[0].get("ts"))
    for sample in samples[1:]:
        current = sample.get("_ts") or parse_ts(sample.get("ts"))
        if previous is not None and current is not None:
            gap = (current - previous).total_seconds()
            if gap > threshold:
                missing += int(gap // interval) - 1
                seconds += gap
        previous = current
    unhealthy = 0
    for sample in samples:
        graph = container(sample)
        if not graph or graph.get("running") is False:
            # The collector runs `docker compose ps -q app` (running only), so a
            # stopped app has no container block at all: that is downtime.
            unhealthy += 1
        elif str(graph.get("health_status") or "healthy") != "healthy":
            unhealthy += 1
    seconds += unhealthy * interval
    return seconds, max(0, missing), unhealthy


def human_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    total = int(max(0, seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{minutes} мин"
