"""
app/monitoring/status.py — the orchestrator behind /status.

Each check runs behind ``asyncio.wait_for`` and turns any failure into UNKNOWN;
a broken check can never raise into the Telegram handler or return a 500.
Results are cached by key with a TTL that fits the cost of the check (process
5 s, host 30 s, database 60 s (integrity hourly), storage 60 s, updates 300 s).
The canary state
is read live, so the latest transition is never hidden. The cached copy keeps
its original ``measured_at``, so the report never shows old data as fresh.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional

from app import resolver
from app.monitoring import (
    database_stats,
    errors as errors_module,
    health,
    host,
    playback,
    storage,
    updates,
)
from app.monitoring.types import CheckResult, Report, Section, Status, overall_status

TTL_PROCESS = 5.0
TTL_HOST = 30.0
TTL_DATABASE = 60.0
TTL_STORAGE = 60.0
TTL_UPDATES = 300.0
TTL_DB_INTEGRITY = 3600.0
TTL_ERRORS = 30.0
TTL_PLAYBACK = 30.0
# The canary check reads the resolver state and is intentionally not cached:
# its job is to show the latest transition, and the canary itself runs every
# CANARY_INTERVAL_SECONDS.


def _env_int(name: str, default: int, environ: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if environ is None else environ
    try:
        return int(env.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, environ: Optional[Mapping[str, str]] = None) -> float:
    env = os.environ if environ is None else environ
    try:
        return float(env.get(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass
class MonitoringConfig:
    data_dir: str = "/data"
    ops_dir: str = "/data/ops"
    monitor_dir: str = "/data/monitoring"
    db_path: str = database_stats.DEFAULT_DATABASE_PATH
    tz: str = "Europe/Berlin"
    check_timeout: float = 2.0
    disk_warn: float = 80.0
    disk_fail: float = 92.0
    mem_warn: float = 85.0
    canary_interval: int = 900
    db_max_mb: float = 200.0
    canary_fail_streak: int = 3
    alert_cooldown: float = 3600.0
    alert_interval: float = 300.0
    perf_min_interval: float = 3600.0

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "MonitoringConfig":
        env = os.environ if environ is None else environ
        data_dir = (env.get("MONITOR_DATA_DIR") or "/data").strip() or "/data"
        return cls(
            data_dir=data_dir,
            ops_dir=(env.get("MONITOR_OPS_DIR") or f"{data_dir}/ops").strip(),
            monitor_dir=(env.get("MONITOR_DIR") or f"{data_dir}/monitoring").strip(),
            db_path=env.get("DATABASE_PATH") or database_stats.DEFAULT_DATABASE_PATH,
            tz=(env.get("MONITOR_TZ") or "Europe/Berlin").strip(),
            check_timeout=max(0.1, _env_float("MONITOR_CHECK_TIMEOUT", 2.0, env)),
            disk_warn=_env_float("MONITOR_DISK_WARN", 80.0, env),
            disk_fail=_env_float("MONITOR_DISK_FAIL", 92.0, env),
            mem_warn=_env_float("MONITOR_MEM_WARN", 85.0, env),
            canary_interval=max(60, _env_int("CANARY_INTERVAL_SECONDS", 900, env)),
            db_max_mb=max(1.0, _env_float("MONITOR_DB_MAX_MB", 200.0, env)),
            canary_fail_streak=max(1, _env_int("MONITOR_CANARY_FAIL_STREAK", 3, env)),
            alert_cooldown=max(60.0, _env_float("MONITOR_ALERT_COOLDOWN", 3600.0, env)),
            alert_interval=max(60.0, _env_float("MONITOR_ALERT_INTERVAL", 300.0, env)),
            perf_min_interval=max(60.0, _env_float("MONITOR_PERF_MIN_INTERVAL", 3600.0, env)),
        )


class TTLCache:
    def __init__(self) -> None:
        self._values: Dict[str, tuple[float, Any]] = {}

    async def get_or_compute(
        self, key: str, ttl: float, factory: Callable[[], Awaitable[Any]]
    ) -> Any:
        value = self.get(key, ttl)
        if value is not None:
            return value
        value = await factory()
        self.set(key, value)
        return value

    def get(self, key: str, ttl: float) -> Optional[Any]:
        entry = self._values.get(key)
        if entry is not None and time.monotonic() - entry[0] < ttl:
            return entry[1]
        return None

    def set(self, key: str, value: Any) -> None:
        self._values[key] = (time.monotonic(), value)

    def invalidate(self, key: str) -> None:
        self._values.pop(key, None)

    def clear(self) -> None:
        self._values.clear()


_CACHE = TTLCache()
_db_integrity_lock = asyncio.Lock()
_db_integrity_tasks: set[asyncio.Task] = set()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _unknown(key: str, detail: str, *, source: str, now: datetime) -> CheckResult:
    return CheckResult(key, Status.UNKNOWN, None, source=source, measured_at=now, detail=detail)


async def run_check(
    key: str,
    func: Callable[[], Awaitable[CheckResult]],
    *,
    timeout: float,
    source: str,
    now: Optional[datetime] = None,
) -> CheckResult:
    reference = now or _now()
    try:
        result = await asyncio.wait_for(func(), timeout)
    except asyncio.TimeoutError:
        return _unknown(key, "таймаут проверки", source=source, now=reference)
    except Exception as exc:
        return _unknown(
            key, f"ошибка проверки: {type(exc).__name__}", source=source, now=reference
        )
    if not isinstance(result, CheckResult):
        return _unknown(key, "проверка вернула неверный результат", source=source, now=reference)
    return result


async def cached_check(
    store: TTLCache,
    cache_key: str,
    ttl: float,
    key: str,
    func: Callable[[], Awaitable[CheckResult]],
    *,
    timeout: float,
    source: str,
    now: datetime,
) -> CheckResult:
    async def factory() -> CheckResult:
        return await run_check(key, func, timeout=timeout, source=source, now=now)

    return await store.get_or_compute(cache_key, ttl, factory)


async def cached_sync(store: TTLCache, cache_key: str, ttl: float, func: Callable[[], Any]) -> Any:
    """Cache a synchronous bundle (file reads) off the event loop."""

    async def factory() -> Any:
        return await asyncio.to_thread(func)

    return await store.get_or_compute(cache_key, ttl, factory)


def _combine(checks: List[CheckResult]) -> Status:
    return overall_status(check.status for check in checks)


def human_bytes(value: Optional[int]) -> str:
    if value is None:
        return "—"
    amount = float(value)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if amount < 1024 or unit == "ГБ":
            return f"{amount:.0f} {unit}" if unit == "Б" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} ГБ"


# ---------------------------------------------------------------------------
# Individual sections
# ---------------------------------------------------------------------------
async def _bot_checks(
    client: Any,
    bot_token: str,
    config: MonitoringConfig,
    samples: List[Dict[str, Any]],
    now: datetime,
    cache: TTLCache,
) -> tuple[List[CheckResult], CheckResult]:
    if client is None:
        healthz = _unknown("bot.healthz", "нет HTTP-клиента", source="/healthz", now=now)
        identity = _unknown("bot.identity", "нет HTTP-клиента", source="getMe", now=now)
    else:
        async def healthz_probe() -> CheckResult:
            ok, elapsed = await health.probe_healthz(client, timeout=config.check_timeout)
            return CheckResult(
                "bot.healthz",
                Status.PASS if ok else Status.FAIL,
                f"{elapsed:.0f} мс" if ok else None,
                source="/healthz",
                measured_at=now,
                detail="" if ok else "/healthz не ответил ok",
            )

        async def identity_probe() -> CheckResult:
            username = await health.get_me_cached(client, bot_token)
            if not username:
                return _unknown("bot.identity", "getMe не ответил", source="getMe", now=now)
            return CheckResult(
                "bot.identity",
                Status.PASS,
                f"@{username}",
                source="getMe",
                measured_at=now,
            )

        healthz = await cached_check(
            cache,
            "process:healthz",
            TTL_PROCESS,
            "bot.healthz",
            healthz_probe,
            timeout=config.check_timeout,
            source="/healthz",
            now=now,
        )
        identity = await cached_check(
            cache,
            "process:getme:" + hashlib.sha256(bot_token.encode()).hexdigest()[:12],
            TTL_PROCESS,
            "bot.identity",
            identity_probe,
            timeout=config.check_timeout,
            source="getMe",
            now=now,
        )

    latest = host.latest_sample(samples)
    if latest is None:
        container = _unknown(
            "bot.container",
            "нет ops.jsonl — host-коллектор не запущен",
            source="data/ops/ops-*.jsonl",
            now=now,
        )
        restarts_check = _unknown(
            "bot.restarts", "нет ops.jsonl", source="data/ops/ops-*.jsonl", now=now
        )
    else:
        container_data = host.container(latest)
        if not container_data:
            container = _unknown(
                "bot.container",
                "в сэмпле нет данных контейнера app (коллектор не нашёл его?)",
                source="data/ops/ops-*.jsonl",
                now=now,
            )
            restarts_check = _unknown(
                "bot.restarts", "нет данных контейнера", source="ops.jsonl", now=now
            )
            summary_status = _combine([healthz, container])
            summary = CheckResult(
                "bot.summary",
                summary_status,
                "контейнер: нет данных" if healthz.status is not Status.FAIL else "не отвечает",
                source="ops.jsonl + /healthz",
                measured_at=now,
            )
            return [summary, healthz, identity, container, restarts_check], summary
        uptime = host.container_uptime_seconds(latest, now=now)
        restarts = host.restarts_24h(samples)
        cold = host.cold_start_seconds(latest)
        parts = []
        if uptime is not None:
            parts.append(f"uptime {host.human_duration(uptime)}")
        parts.append(f"рестартов 24ч: {restarts if restarts is not None else '—'}")
        if cold is not None:
            parts.append(f"cold start {cold:.0f} c")
        status = Status.PASS if (restarts or 0) == 0 else Status.WARNING
        detail = "оценка по сэмплам 60 с"
        if container_data.get("error"):
            status = Status.WARNING
            detail = f"docker inspect: {container_data.get('error')}"
        container = CheckResult(
            "bot.container",
            status,
            ", ".join(parts),
            source="docker inspect via ops.jsonl",
            measured_at=now,
            detail=detail,
        )
        if restarts is None:
            restarts_check = _unknown(
                "bot.restarts", "мало данных (нужно ≥ 2 сэмпла)", source="ops.jsonl", now=now
            )
        else:
            restarts_check = CheckResult(
                "bot.restarts",
                Status.PASS if restarts == 0 else Status.WARNING,
                str(restarts),
                source="docker inspect via ops.jsonl",
                measured_at=now,
                detail="прирост RestartCount за 24 ч",
            )

    summary_status = _combine([healthz, container])
    summary_value = container.value or healthz.value or Status(summary_status).label
    if healthz.status is Status.FAIL:
        summary_value = "не отвечает"
    summary = CheckResult(
        "bot.summary",
        summary_status,
        summary_value,
        source="ops.jsonl + /healthz",
        measured_at=now,
    )
    return [summary, healthz, identity, container, restarts_check], summary


def _server_checks(
    config: MonitoringConfig,
    samples: List[Dict[str, Any]],
    now: datetime,
) -> tuple[List[CheckResult], CheckResult]:
    latest = host.latest_sample(samples)
    if latest is None:
        missing = _unknown(
            "host.ops",
            "нет ops.jsonl — коллектор deploy/ops-collector.sh не запущен",
            source="data/ops/",
            now=now,
        )
        cpu = _unknown("host.cpu", "нет данных", source="ops.jsonl", now=now)
        memory = _unknown("host.memory", "нет данных", source="ops.jsonl", now=now)
        disk = _unknown("host.disk", "нет данных", source="ops.jsonl", now=now)
        uptime = _unknown("host.uptime", "нет данных", source="ops.jsonl", now=now)
        downtime = _unknown("host.downtime", "нет данных", source="ops.jsonl", now=now)
        summary = CheckResult(
            "server.summary",
            Status.UNKNOWN,
            "нет данных: коллектор не запущен",
            source="ops.jsonl",
            measured_at=now,
        )
        return [summary, missing, cpu, memory, disk, uptime, downtime], summary

    host_data = latest.get("host") if isinstance(latest.get("host"), dict) else {}
    # Data rows carry the sample time, not report time: a dead collector must
    # not make an hours-old CPU value look freshly measured.
    sample_time = latest.get("_ts") or now
    age = host.sample_age_seconds(latest, now=now)
    ops_status = Status.PASS
    ops_detail = f"свежий сэмпл {age:.0f} c назад" if age is not None else ""
    if age is not None and age > host.SAMPLE_INTERVAL_SECONDS * 3:
        ops_status = Status.WARNING
        ops_detail = f"последний сэмпл {host.human_duration(age)} назад — коллектор не работает?"
    ops = CheckResult(
        "host.ops", ops_status, None, source="data/ops/ops-*.jsonl", measured_at=now, detail=ops_detail
    )

    cpu_value = host_data.get("cpu_percent")
    if isinstance(cpu_value, (int, float)):
        cpu_status = Status.PASS if cpu_value < 85 else Status.WARNING
        cpu = CheckResult(
            "host.cpu", cpu_status, f"{cpu_value:.0f}%", source="ops.jsonl", measured_at=sample_time
        )
    else:
        cpu = _unknown("host.cpu", "нет значения CPU", source="ops.jsonl", now=now)

    mem_total = host_data.get("mem_total_bytes")
    mem_available = host_data.get("mem_available_bytes")
    if isinstance(mem_total, int) and isinstance(mem_available, int) and mem_total > 0:
        used = max(0, mem_total - mem_available)
        percent = used / mem_total * 100.0
        mem_status = Status.PASS if percent < config.mem_warn else Status.WARNING
        memory = CheckResult(
            "host.memory",
            mem_status,
            f"{human_bytes(used)}/{human_bytes(mem_total)} ({percent:.0f}%)",
            source="/proc/meminfo via ops.jsonl",
            measured_at=sample_time,
        )
    else:
        memory = _unknown("host.memory", "нет данных о памяти", source="ops.jsonl", now=now)

    disk_total = host_data.get("disk_total_bytes")
    disk_free = host_data.get("disk_free_bytes")
    if isinstance(disk_total, int) and isinstance(disk_free, int) and disk_total > 0:
        percent = (disk_total - disk_free) / disk_total * 100.0
        if percent >= config.disk_fail:
            disk_status = Status.FAIL
        elif percent >= config.disk_warn:
            disk_status = Status.WARNING
        else:
            disk_status = Status.PASS
        disk = CheckResult(
            "host.disk",
            disk_status,
            f"{percent:.0f}% (свободно {human_bytes(disk_free)})",
            source="df via ops.jsonl",
            measured_at=sample_time,
        )
    else:
        disk = _unknown("host.disk", "нет данных о диске", source="ops.jsonl", now=now)

    uptime_seconds = host_data.get("uptime_seconds")
    uptime = (
        CheckResult(
            "host.uptime",
            Status.PASS,
            host.human_duration(float(uptime_seconds)),
            source="/proc/uptime via ops.jsonl",
            measured_at=sample_time,
        )
        if isinstance(uptime_seconds, (int, float))
        else _unknown("host.uptime", "нет данных", source="ops.jsonl", now=now)
    )

    if len(samples) < 2:
        downtime = _unknown(
            "host.downtime", "мало данных (нужно ≥ 2 сэмпла)", source="ops.jsonl", now=now
        )
    else:
        seconds, missing, unhealthy = host.downtime_seconds(samples, now=now)
        first_ts = samples[0].get("_ts")
        history = (now - first_ts).total_seconds() if first_ts is not None else None
        period = (
            f"период {host.human_duration(history)}"
            if history is not None
            else "период неизвестен"
        )
        downtime = CheckResult(
            "host.downtime",
            Status.PASS if seconds == 0 else Status.WARNING,
            host.human_duration(seconds),
            source="ops.jsonl",
            measured_at=now,
            detail=(
                f"{period}; пропущено сэмплов: {missing}, нездоровых: {unhealthy}; "
                "оценка по сэмплам 60 с"
            ),
        )

    summary_status = _combine([cpu, memory, disk])
    summary = CheckResult(
        "server.summary",
        summary_status,
        ", ".join(
            part
            for part in (
                f"CPU {cpu.value}" if cpu.value else None,
                f"RAM {memory.value}" if memory.value else None,
                f"диск {disk.value.split(' ')[0]}" if disk.value else None,
            )
            if part
        )
        or "нет данных",
        source="ops.jsonl",
        measured_at=sample_time,
    )
    return [summary, ops, cpu, memory, disk, uptime, downtime], summary


async def _integrity_bundle(config: MonitoringConfig) -> tuple[bool, Optional[str], Optional[str]]:
    """Run quick_check in a shielded task so a timeout cannot start a second scan."""
    async def work() -> tuple[bool, Optional[str], Optional[str]]:
        async with _db_integrity_lock:
            return await database_stats.quick_check(config.db_path)

    task = asyncio.create_task(work())
    _db_integrity_tasks.add(task)
    task.add_done_callback(_db_integrity_tasks.discard)
    try:
        return await asyncio.wait_for(asyncio.shield(task), config.check_timeout)
    except asyncio.TimeoutError:
        return False, None, "timeout"


async def _cached_integrity(
    store: TTLCache, config: MonitoringConfig
) -> tuple[bool, Optional[str], Optional[str]]:
    key = f"db:integrity:{config.db_path}"
    cached = store.get(key, TTL_DB_INTEGRITY)
    if cached is not None:
        return cached
    result = await _integrity_bundle(config)
    # A timeout keeps the shielded scan running under the lock; caching it
    # would hide that for an hour, so only real results are cached.
    if result[2] != "timeout":
        store.set(key, result)
    return result


async def _database_checks(
    config: MonitoringConfig,
    now: datetime,
    cache: TTLCache,
) -> tuple[List[CheckResult], CheckResult]:
    async def factory() -> database_stats.DatabaseStats:
        return await asyncio.wait_for(
            database_stats.collect(config.db_path, quick=False), config.check_timeout
        )

    try:
        stats = await cache.get_or_compute(f"db:{config.db_path}", TTL_DATABASE, factory)
    except asyncio.TimeoutError:
        unknown = _unknown("db.integrity", "таймаут проверки", source="SQLite", now=now)
        summary = CheckResult(
            "db.summary", Status.UNKNOWN, "нет данных", source="SQLite", measured_at=now
        )
        return [summary, unknown], summary

    if not stats.exists:
        summary = CheckResult(
            "db.summary",
            Status.UNKNOWN,
            "файл базы не найден",
            source="SQLite",
            measured_at=now,
            detail=stats.error or "",
        )
        integrity = _unknown("db.integrity", "файл базы не найден", source="SQLite", now=now)
        return [summary, integrity], summary

    measured_at = stats.measured_at or now
    integ_ok, integ_text, integ_error = await _cached_integrity(cache, config)
    if integ_error == "timeout":
        integrity_status = Status.UNKNOWN
        integrity_value = None
        integrity_detail = "quick_check не завершился за отведённое время"
    elif integ_error:
        integrity_status = Status.FAIL
        integrity_value = integ_error
        integrity_detail = "база повреждена или недоступна"
    else:
        integrity_status = Status.PASS if integ_ok else Status.FAIL
        integrity_value = integ_text or "—"
        integrity_detail = "" if integ_ok else "база повреждена"

    counts = stats.counts
    size = (stats.file_bytes or 0) + (stats.wal_bytes or 0)
    counts_ok = stats.ok
    size_mb = size / (1024 * 1024)
    size_status = Status.PASS if size_mb < config.db_max_mb else Status.WARNING
    summary_status = overall_status(
        [Status.PASS if counts_ok else Status.FAIL, integrity_status, size_status]
    )
    summary = CheckResult(
        "db.summary",
        summary_status,
        f"{human_bytes(size)}, {counts.get('users', 0)} польз., "
        f"{counts.get('playlists', 0)} плейлистов, {counts.get('playlist_tracks', 0)} треков",
        source="SQLite",
        measured_at=measured_at,
    )
    integrity = CheckResult(
        "db.integrity",
        integrity_status,
        integrity_value,
        source="PRAGMA quick_check(1), не чаще раза в час",
        measured_at=measured_at,
        detail=integrity_detail,
    )
    counts_check = CheckResult(
        "db.counts",
        Status.PASS if counts_ok else Status.UNKNOWN,
        ", ".join(f"{key}={value}" for key, value in sorted(counts.items())),
        source="SQLite",
        measured_at=measured_at,
    )
    db_size = CheckResult(
        "db.size",
        size_status,
        human_bytes(size),
        source="SQLite",
        measured_at=measured_at,
        detail=f"порог {config.db_max_mb:.0f} МБ",
    )
    return [summary, integrity, counts_check, db_size], summary


def _storage_checks(
    config: MonitoringConfig,
    now: datetime,
) -> tuple[List[CheckResult], CheckResult]:
    stats = storage.collect(config.data_dir)
    if not stats.exists:
        unknown = _unknown(
            "storage.data", stats.error or "каталог /data не найден", source="/data", now=now
        )
        summary = CheckResult(
            "storage.summary", Status.UNKNOWN, "нет данных", source="/data", measured_at=now
        )
        audio = CheckResult(
            "storage.audio",
            Status.PASS,
            "аудиофайлы не хранятся (relay)",
            source="ARCHITECTURE.md",
            measured_at=now,
        )
        return [summary, unknown, audio], summary

    percent = stats.used_percent
    if percent is None:
        status = Status.UNKNOWN
    elif percent >= config.disk_fail:
        status = Status.FAIL
    elif percent >= config.disk_warn:
        status = Status.WARNING
    else:
        status = Status.PASS
    data_check = CheckResult(
        "storage.data",
        status,
        f"диск {percent:.0f}% (свободно {human_bytes(stats.free_bytes)})" if percent is not None else None,
        source="os.statvfs",
        measured_at=now,
        detail=(
            f"кэш {human_bytes(stats.cache_bytes)}, бэкапы {human_bytes(stats.backups_bytes)}, "
            f"monitoring {human_bytes(stats.monitoring_bytes)}, cookies {human_bytes(stats.cookies_bytes)}"
        ),
    )
    audio = CheckResult(
        "storage.audio",
        Status.PASS,
        "аудиофайлы не хранятся (relay)",
        source="ARCHITECTURE.md",
        measured_at=now,
    )
    return [data_check, audio], data_check


async def _music_checks(
    client: Any,
    config: MonitoringConfig,
    now: datetime,
    cache: TTLCache,
) -> tuple[List[CheckResult], CheckResult]:
    state = resolver.get_state()
    resolver_status = str(state.get("status") or "unknown")
    reason = str(state.get("reason") or "—")
    mapped = {
        "ok": Status.PASS,
        "degraded": Status.WARNING,
        "bot_check": Status.FAIL,
    }.get(resolver_status, Status.UNKNOWN)
    resolver_check = CheckResult(
        "music.resolver",
        mapped,
        f"status={resolver_status}, reason={reason}",
        source="/health",
        measured_at=now,
    )

    age, _status = health.canary_freshness(state)
    if age is None:
        canary = _unknown(
            "music.canary",
            "canary ещё не запускался (нет CANARY_VIDEO_IDS?)",
            source="resolver state",
            now=now,
        )
    else:
        canary_status = mapped if mapped is not Status.PASS else Status.PASS
        if age > config.canary_interval * 2:
            canary_status = Status.WARNING if mapped is Status.PASS else mapped
        canary = CheckResult(
            "music.canary",
            canary_status,
            f"canary {host.human_duration(age)} назад",
            source="resolver state",
            measured_at=now,
            detail=f"reason={reason}",
        )

    version = health.ytdlp_version()
    ytdlp = (
        CheckResult("music.ytdlp", Status.PASS, version, source="installed package", measured_at=now)
        if version
        else _unknown("music.ytdlp", "версия yt-dlp неизвестна", source="installed package", now=now)
    )

    if client is None:
        bgutil = _unknown("music.bgutil", "нет HTTP-клиента", source="bgutil", now=now)
    else:
        async def bgutil_probe() -> CheckResult:
            ok, detail = await health.probe_bgutil(client, timeout=config.check_timeout)
            if ok is None:
                return _unknown("music.bgutil", detail, source="bgutil", now=now)
            return CheckResult(
                "music.bgutil",
                Status.PASS if ok else Status.WARNING,
                "ok" if ok else None,
                source="GET /ping",
                measured_at=now,
                detail=detail,
            )

        bgutil = await cached_check(
            cache,
            "process:bgutil:" + (health.bgutil_base_url() or ""),
            TTL_PROCESS,
            "music.bgutil",
            bgutil_probe,
            timeout=config.check_timeout,
            source="bgutil",
            now=now,
        )

    summary_status = _combine([canary, ytdlp, bgutil])
    summary = CheckResult(
        "music.summary",
        summary_status,
        ", ".join(
            [
                canary.value or "canary: нет данных",
                f"yt-dlp {version}" if version else "yt-dlp: неизвестно",
                f"bgutil {Status(bgutil.status).emoji}",
            ]
        ),
        source="resolver + probes",
        measured_at=now,
    )
    return [summary, resolver_check, canary, ytdlp, bgutil], summary


def invalidate_playback(config: MonitoringConfig) -> None:
    """Drop the cached playback bundle after a manual canary run."""
    _CACHE.invalidate(f"playback:{config.monitor_dir}")


async def collect_errors(
    config: MonitoringConfig,
    now: Optional[datetime] = None,
    cache: Optional[TTLCache] = None,
) -> List[Dict[str, Any]]:
    """Cached, thread-offloaded error history shared by the report and st:err."""
    store = cache or _CACHE
    reference = now or _now()
    key = f"errors:{config.monitor_dir}"

    async def factory() -> List[Dict[str, Any]]:
        return await asyncio.to_thread(
            errors_module.read_entries, config.monitor_dir, hours=24, now=reference
        )

    return await store.get_or_compute(key, TTL_ERRORS, factory)


async def _errors_checks(
    config: MonitoringConfig, now: datetime, cache: TTLCache
) -> tuple[List[CheckResult], CheckResult]:
    readable, reason = errors_module.can_read(config.monitor_dir)
    if not readable:
        check = CheckResult(
            "errors.summary",
            Status.UNKNOWN,
            "нет данных",
            source="data/monitoring/errors.jsonl",
            measured_at=now,
            detail=reason,
        )
        return [check], check
    entries = await collect_errors(config, now, cache)
    summary_data = errors_module.summarize(entries, hours=24)
    error_count = summary_data["errors"]
    warning_count = summary_data["warnings"]
    groups = summary_data["groups"]
    detail = f"групп: {len(groups)}" if groups else (reason or "журнал errors.jsonl пуст")
    check = CheckResult(
        "errors.summary",
        Status.WARNING if error_count else Status.PASS,
        f"{error_count} ERROR · {warning_count} WARNING",
        source="data/monitoring/errors.jsonl",
        measured_at=now,
        detail=detail,
    )
    return [check], check


def _updates_checks(config: MonitoringConfig, now: datetime) -> tuple[List[CheckResult], CheckResult]:
    info = updates.build_info()
    repository = updates.repo()
    if info.sha:
        build = CheckResult(
            "updates.build",
            Status.PASS,
            f"{info.sha}" + (f" · {info.subject}" if info.subject else ""),
            source="Docker build args",
            measured_at=now,
            detail=", ".join(
                part
                for part in (
                    f"коммит от {info.commit_date}" if info.commit_date else None,
                    f"сборка {info.build_time}" if info.build_time else None,
                    f"ветка {info.branch}" if info.branch else None,
                )
                if part
            ),
            link=updates.commit_url(info.sha, repository),
        )
    else:
        build = _unknown(
            "updates.build",
            "build-info не передан в образ",
            source="Docker build args",
            now=now,
        )

    deploy_data = updates.deploy_info(updates.deploy_path(config.data_dir))
    if deploy_data is None:
        deploy = _unknown(
            "updates.deploy",
            "deploy.json не найден — деплой ещё не записывал результат",
            source="data/deploy.json",
            now=now,
        )
    else:
        status_value = str(deploy_data.get("status") or "unknown")
        deploy = CheckResult(
            "updates.deploy",
            Status.PASS if status_value == "ok" else Status.WARNING,
            f"{status_value} · {deploy_data.get('sha') or '—'} · {deploy_data.get('ts') or '—'}",
            source="data/deploy.json",
            measured_at=now,
            link=updates.commit_url(deploy_data.get("sha"), repository),
        )

    summary_status = _combine([build, deploy])
    pieces = []
    pieces.append(info.sha or "commit неизвестен")
    if info.pr:
        pieces.append(f"PR #{info.pr}")
    if deploy_data is not None:
        pieces.append(f"деплой {deploy_data.get('ts') or '—'}")
    summary = CheckResult(
        "updates.summary",
        summary_status,
        ", ".join(pieces),
        source="build args + deploy.json",
        measured_at=now,
        detail="сравнение с origin/main недоступно в Phase 1 (нет GitHub-токена)",
        link=updates.pr_url(info.pr, repository),
    )
    return [summary, build, deploy], summary


async def _playback_checks(
    config: MonitoringConfig,
    now: datetime,
    cache: TTLCache,
) -> tuple[List[CheckResult], CheckResult]:
    records = await cached_sync(
        cache,
        f"playback:{config.monitor_dir}",
        TTL_PLAYBACK,
        lambda: playback.read_events(config.monitor_dir, now=now),
    )
    aggregates = {
        kind: playback.aggregate(records, kind=kind, metric=metric)
        for kind, metric in playback.KINDS.items()
    }

    audio_records = [record for record in records if record.get("kind") == "audio"]
    last = audio_records[-1] if audio_records else None
    if last is None:
        last_check = _unknown(
            "playback.last",
            "нет событий воспроизведения за 7 дней",
            source="data/monitoring/perf.jsonl",
            now=now,
        )
    else:
        last_ts = last.get("_ts")
        age = (now - last_ts).total_seconds() if last_ts is not None else None
        first_chunk = last.get("first_chunk_ms")
        ok = last.get("ok") is True
        value = "последний первый байт"
        if age is not None:
            value += f" {host.human_duration(age)} назад"
        if isinstance(first_chunk, (int, float)) and first_chunk >= 0:
            value += f" ({first_chunk:.0f} мс)"
        last_check = CheckResult(
            "playback.last",
            Status.PASS if ok else Status.WARNING,
            value,
            source="data/monitoring/perf.jsonl",
            measured_at=last_ts or now,
            detail="" if ok else f"последняя попытка: {last.get('error') or 'ошибка'}",
        )

    audio = aggregates["audio"]
    if audio.count == 0:
        audio_check = _unknown(
            "playback.audio",
            "нет измерений первого байта",
            source="data/monitoring/perf.jsonl",
            now=now,
        )
    else:
        pieces = [f"{audio.samples} изм."]
        if audio.avg is not None:
            pieces.append(f"avg {audio.avg:.0f} мс")
        if audio.median is not None:
            pieces.append(f"медиана {audio.median:.0f} мс")
        if audio.p95 is not None:
            pieces.append(f"p95 {audio.p95:.0f} мс")
        else:
            pieces.append("p95: мало данных")
        if audio.fail:
            pieces.append(f"ошибок {audio.fail}")
        audio_check = CheckResult(
            "playback.audio",
            Status.PASS if audio.fail == 0 else Status.WARNING,
            ", ".join(pieces),
            source="data/monitoring/perf.jsonl",
            measured_at=audio.last_ts or now,
            detail="серверная фаза до первого байта, не звук в наушниках",
        )

    stream = aggregates["stream"]
    split = playback.warm_cold(records)
    if stream.count == 0:
        resolve_check = _unknown(
            "playback.resolve",
            "нет измерений резолва",
            source="data/monitoring/perf.jsonl",
            now=now,
        )
    else:
        pieces = []
        for name, label in (("warm", "warm"), ("cold", "cold")):
            bucket = split.get(name) or {}
            if bucket.get("count"):
                pieces.append(f"{label} {bucket['avg']:.0f} мс ({bucket['count']})")
        if not pieces:
            pieces.append(f"{stream.count} изм.")
        resolve_check = CheckResult(
            "playback.resolve",
            Status.PASS if stream.fail == 0 else Status.WARNING,
            ", ".join(pieces),
            source="data/monitoring/perf.jsonl",
            measured_at=stream.last_ts or now,
            detail="warm = ссылка из кэша резолвера, cold = новый резолв через yt-dlp",
        )

    canary = aggregates["canary"]
    streak = playback.canary_fail_streak(records)
    if canary.count == 0:
        canary_check = _unknown(
            "playback.canary",
            "canary ещё не записывал результаты",
            source="data/monitoring/perf.jsonl",
            now=now,
        )
    else:
        if streak >= config.canary_fail_streak:
            canary_status = Status.FAIL
        elif streak:
            canary_status = Status.WARNING
        else:
            canary_status = Status.PASS
        pieces = [f"{canary.count} изм."]
        if canary.avg is not None:
            pieces.append(f"avg {canary.avg:.0f} мс")
        pieces.append(f"подряд ошибок: {streak}")
        canary_check = CheckResult(
            "playback.canary",
            canary_status,
            ", ".join(pieces),
            source="data/monitoring/perf.jsonl",
            measured_at=canary.last_ts or now,
        )

    summary_status = _combine([audio_check, resolve_check, canary_check])
    summary = CheckResult(
        "playback.summary",
        summary_status,
        last_check.value or "нет данных",
        source="data/monitoring/perf.jsonl",
        measured_at=last_check.measured_at,
    )

    timestamps = [record["_ts"] for record in records if record.get("_ts") is not None]
    if timestamps:
        history = (now - min(timestamps)).total_seconds()
        stats_check = CheckResult(
            "playback.stats",
            Status.PASS,
            f"история {host.human_duration(history)}, событий {len(records)}",
            source="data/monitoring/perf.jsonl",
            measured_at=now,
        )
    else:
        stats_check = _unknown(
            "playback.stats",
            "история пуста",
            source="data/monitoring/perf.jsonl",
            now=now,
        )

    return [summary, last_check, audio_check, resolve_check, canary_check, stats_check], summary


async def build_report(
    *,
    client: Any = None,
    bot_token: str = "",
    config: Optional[MonitoringConfig] = None,
    now: Optional[datetime] = None,
    cache: Optional[TTLCache] = None,
) -> Report:
    cfg = config or MonitoringConfig.from_env()
    reference = now or _now()
    store = cache or _CACHE
    samples = await cached_sync(
        store,
        f"host:{cfg.ops_dir}",
        TTL_HOST,
        lambda: host.read_ops_samples(cfg.ops_dir, hours=24, now=reference),
    )

    bot_checks, _bot_summary = await _bot_checks(
        client, bot_token, cfg, samples, reference, store
    )
    server_checks, _server_summary = _server_checks(cfg, samples, reference)
    db_checks, _db_summary = await _database_checks(cfg, reference, store)
    storage_checks, _storage_summary = await cached_sync(
        store,
        f"storage:{cfg.data_dir}",
        TTL_STORAGE,
        lambda: _storage_checks(cfg, reference),
    )
    music_checks, _music_summary = await _music_checks(client, cfg, reference, store)
    error_checks, _error_summary = await _errors_checks(cfg, reference, store)
    update_checks, _update_summary = await cached_sync(
        store,
        "updates",
        TTL_UPDATES,
        lambda: _updates_checks(cfg, reference),
    )
    playback_checks, _playback_summary = await _playback_checks(cfg, reference, store)

    tests = _unknown(
        "tests.last", "не запускались: в отчёте только ручной/CI прогон", source="CI", now=reference
    )

    database_checks = db_checks + storage_checks

    sections = [
        Section("bot", "🤖 Бот", bot_checks),
        Section("server", "🖥 Сервер и ресурсы", server_checks),
        Section("database", "🗄 База и хранилище", database_checks),
        Section("music", "🎵 Музыка", music_checks),
        Section("playback", "🎵 Производительность", playback_checks),
        Section("errors", "📋 Ошибки", error_checks),
        Section("updates", "📦 Обновление", update_checks),
        Section("tests", "🧪 Автотесты", [tests]),
    ]
    return Report(generated_at=reference, sections=sections)
