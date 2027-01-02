"""
app/monitoring/watchdog.py — host-side liveness watchdog (stdlib only).

The collector runs on the host from cron.  When the app healthcheck has been
non-healthy for three samples in a row it sends one message to the owner via
the Bot API, because a dead app cannot report itself.  Auto-restart is off by
default: a silent restart hides the cause (the task spec forbids automatic
restarts from /status).

This module deliberately imports nothing from the app package beyond stdlib so
the host's system ``python3`` can run it without the container virtualenv.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

FAIL_THRESHOLD = 3
DEFAULT_COOLDOWN = 3600.0
STATE_FILE = ".watchdog.json"
OPS_RETENTION_DAYS = 7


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


def _ops_files(ops_dir: Path) -> List[Path]:
    return sorted(ops_dir.glob("ops-*.jsonl"))


def read_health_flags(
    ops_dir: os.PathLike[str] | str, *, limit: int = 5
) -> List[bool]:
    """Healthy flags from the newest samples, oldest first."""
    base = Path(ops_dir)
    if not base.is_dir():
        return []
    samples: List[Tuple[datetime, bool]] = []
    for path in _ops_files(base):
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
                    ts = _parse_ts(sample.get("ts"))
                    if ts is None:
                        continue
                    container = sample.get("container")
                    healthy = (
                        isinstance(container, dict)
                        and container.get("running") is not False
                        and str(container.get("health_status") or "healthy") == "healthy"
                    )
                    samples.append((ts, healthy))
        except OSError:
            continue
    samples.sort(key=lambda item: item[0])
    return [healthy for _ts, healthy in samples[-max(1, limit):]]


def decide(
    flags: List[bool],
    *,
    state: Dict[str, Any],
    now_ts: float,
    cooldown: float = DEFAULT_COOLDOWN,
    threshold: int = FAIL_THRESHOLD,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Return ("alert" | "recovery" | None, new_state)."""
    new_state = {
        "alerted": bool(state.get("alerted")),
        "last_sent": state.get("last_sent"),
    }
    if not flags:
        return None, new_state

    recent = flags[-max(1, threshold):]
    unhealthy = len(recent) >= threshold and not any(recent)

    if unhealthy:
        last_sent = new_state.get("last_sent")
        elapsed = (now_ts - float(last_sent)) if isinstance(last_sent, (int, float)) else None
        if not new_state["alerted"]:
            new_state["alerted"] = True
            new_state["last_sent"] = now_ts
            return "alert", new_state
        if elapsed is None or elapsed >= cooldown:
            new_state["last_sent"] = now_ts
            return "alert", new_state
        return None, new_state

    if new_state["alerted"] and flags[-1]:
        new_state["alerted"] = False
        return "recovery", new_state

    return None, new_state


def load_state(path: os.PathLike[str] | str) -> Dict[str, Any]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: os.PathLike[str] | str, state: Dict[str, Any]) -> None:
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(state) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except OSError:
        return


def _env_file_value(path: Path, name: str) -> Optional[str]:
    """Read one value from a .env file without logging anything."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == name:
            return value.strip().strip('"').strip("'")
    return None


def _setting(name: str, env_file: Path) -> Optional[str]:
    value = os.getenv(name)
    if value:
        return value.strip()
    return _env_file_value(env_file, name)


def send_message(token: str, chat_id: int, text: str, *, timeout: float = 5.0) -> bool:
    """POST to the Bot API; the token never appears in logs or exceptions."""
    data = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except Exception:  # noqa: BLE001 - a failed alert must not crash cron
        return False


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    project_root = Path(args[0]) if args else Path.cwd()
    ops_dir = Path(os.getenv("OPS_DIR") or project_root / "data" / "ops")
    state_path = ops_dir / STATE_FILE
    env_file = project_root / ".env"

    flags = read_health_flags(ops_dir)
    state = load_state(state_path)
    action, new_state = decide(flags, state=state, now_ts=datetime.now(timezone.utc).timestamp())
    save_state(state_path, new_state)
    if action is None:
        return 0

    token = _setting("BOT_TOKEN", env_file)
    owner = _setting("OWNER_TG_ID", env_file) or _setting("OWNER_TG_IDS", env_file)
    if not token or not owner:
        return 0
    try:
        chat_id = int(owner.split(",")[0].strip())
    except ValueError:
        return 0

    if action == "alert":
        text = (
            "Lammot watchdog: the app healthcheck has failed three samples in a row. "
            "Open /status for details."
        )
    else:
        text = "Lammot watchdog: the app healthcheck is healthy again."
    send_message(token, chat_id, text)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised from cron
    raise SystemExit(main())
