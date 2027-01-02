"""
app/monitoring/alerts.py — owner alerts with dedup, cooldown and recovery.

The resolver transition alerts already live in app/main.py
(``_alert_on_transition``); this module covers the rest (disk, database size,
container restarts, failed deploy, canary streak) and can also evaluate the
resolver rules when a caller does not exclude them.

State is a small JSON file under /data/monitoring: one entry per rule with the
last send time, a counter and whether the rule is currently active.  That is
what keeps a repeating problem from becoming a message per minute, and what
lets a recovery be sent exactly once.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional

from app.monitoring.types import Report, Status

ALERTS_FILE = "alerts.json"
DEFAULT_COOLDOWN = 3600.0

RESOLVER_KEYS: FrozenSet[str] = frozenset({"resolver.bot_check", "resolver.degraded"})


@dataclass(frozen=True)
class Rule:
    key: str
    check_key: str
    threshold: Status
    text: str
    recovery_text: str


@dataclass(frozen=True)
class Alert:
    key: str
    kind: str  # alert | reminder | recovery
    text: str


_RULES: List[Rule] = [
    Rule(
        "resolver.bot_check",
        "music.resolver",
        Status.FAIL,
        "YouTube bot-check: cookies are not working. Upload a fresh cookies.txt with /cookies.",
        "Resolver is working again.",
    ),
    Rule(
        "resolver.degraded",
        "music.resolver",
        Status.WARNING,
        "Resolver is degraded: some tracks cannot be resolved right now.",
        "Resolver recovered.",
    ),
    Rule(
        "disk.warn",
        "host.disk",
        Status.WARNING,
        "Disk usage is above the warning threshold.",
        "Disk usage is back to normal.",
    ),
    Rule(
        "disk.fail",
        "host.disk",
        Status.FAIL,
        "Disk is almost full: playback and backups may fail.",
        "Disk usage is back to normal.",
    ),
    Rule(
        "db.size",
        "db.size",
        Status.WARNING,
        "The database is larger than the configured limit.",
        "Database size is back to normal.",
    ),
    Rule(
        "container.restart",
        "bot.restarts",
        Status.WARNING,
        "The app container restarted in the last 24 hours.",
        "No new container restarts.",
    ),
    Rule(
        "deploy.failed",
        "updates.deploy",
        Status.WARNING,
        "The last deploy failed; the previous image may be running.",
        "The deploy is healthy again.",
    ),
    Rule(
        "canary.fail",
        "playback.canary",
        Status.FAIL,
        "The canary failed several times in a row: music may not play.",
        "The canary is passing again.",
    ),
]


def alerts_path(monitor_dir: Optional[os.PathLike[str] | str] = None) -> Path:
    if monitor_dir is None:
        monitor_dir = os.getenv("MONITOR_DIR", "/data/monitoring")
    return Path(monitor_dir) / ALERTS_FILE


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def load_state(path: os.PathLike[str] | str) -> Dict[str, Dict[str, Any]]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    rules = data.get("rules")
    if not isinstance(rules, dict):
        return {}
    return {key: value for key, value in rules.items() if isinstance(value, dict)}


def save_state(path: os.PathLike[str] | str, rules: Dict[str, Dict[str, Any]]) -> None:
    """Atomic write; a monitoring failure never raises into the caller."""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".alerts.", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "rules": rules}, handle, ensure_ascii=False)
                handle.write("\n")
            os.chmod(tmp, 0o644)
            os.replace(tmp, target)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:  # noqa: BLE001 - alerting must not break the caller
        return


def _entry(rules: Dict[str, Dict[str, Any]], key: str) -> Dict[str, Any]:
    entry = rules.get(key)
    if not isinstance(entry, dict):
        entry = {}
    return {
        "active": bool(entry.get("active")),
        "last_sent": entry.get("last_sent"),
        "count": int(entry.get("count") or 0),
    }


def evaluate(
    report: Report,
    *,
    state_path: os.PathLike[str] | str,
    now: datetime,
    cooldown: float = DEFAULT_COOLDOWN,
    exclude: Iterable[str] = frozenset(),
) -> List[Alert]:
    """Compare the report with the saved state and return alerts to send."""
    excluded = set(exclude)
    rules = load_state(state_path)
    emitted: List[Alert] = []

    for rule in _RULES:
        if rule.key in excluded:
            continue
        check = report.find(rule.check_key)
        entry = _entry(rules, rule.key)
        triggered = check is not None and check.status is rule.threshold

        if triggered:
            if not entry["active"]:
                emitted.append(Alert(rule.key, "alert", rule.text))
                entry = {
                    "active": True,
                    "last_sent": now.isoformat(),
                    "count": entry["count"] + 1,
                }
            else:
                last = _parse_ts(entry.get("last_sent"))
                elapsed = (now - last).total_seconds() if last is not None else cooldown
                if elapsed >= cooldown:
                    emitted.append(Alert(rule.key, "reminder", rule.text))
                    entry["last_sent"] = now.isoformat()
                    entry["count"] += 1
        elif check is not None and check.status is Status.PASS:
            if entry["active"]:
                emitted.append(Alert(rule.key, "recovery", rule.recovery_text))
                entry["active"] = False
        # UNKNOWN or a missing check keeps the previous state: no data is not
        # a recovery, and pretending otherwise would hide a real problem.

        rules[rule.key] = entry

    save_state(state_path, rules)
    return emitted
