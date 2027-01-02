#!/usr/bin/env bash
# Host-side sampler for /status. The app container has no Docker socket, so
# this script runs from cron on the host and appends one JSON sample per minute
# to data/ops/ops-YYYYMMDD.jsonl. The app only reads that file.
#
# cron (root):  * * * * * cd /opt/lammot && ./deploy/ops-collector.sh
#
# Every sample carries host CPU/RAM/disk/uptime, the app container State
# (RestartCount, StartedAt, Health.Log) and `docker compose ps`. Health.Log is
# capped at the five entries Docker keeps, which is what cold start needs.
set -uo pipefail

cd "$(dirname "$0")/.."

OPS_DIR="${OPS_DIR:-data/ops}"
CPU_SAMPLE_SECONDS="${CPU_SAMPLE_SECONDS:-0.5}"
mkdir -p "$OPS_DIR" 2>/dev/null || exit 0
# The bind-mounted /data is owned by app uid 10001, so uid 10001 can plant
# symlinks there. This script runs as root: refuse to follow them.
[ -L "$OPS_DIR" ] && exit 0

# Compose names the container lammot-app-1; ask compose instead of guessing.
CID="$(docker compose ps -q app 2>/dev/null | head -n1 || true)"
export CID

OUT="$OPS_DIR/ops-$(date -u +%Y%m%d).jsonl"

# The inline Python also opens $OUT with O_NOFOLLOW and fchmod()s the fd, so a
# symlink planted between the check above and the write still cannot redirect
# a root write.
python3 - "$OUT" "$CPU_SAMPLE_SECONDS" <<'PY' || exit 0
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

out_path = sys.argv[1]
window = float(sys.argv[2])


def read(path, default=""):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return default


def cpu_ticks():
    lines = read("/proc/stat").splitlines()
    if not lines or not lines[0].startswith("cpu "):
        return None
    fields = lines[0].split()[1:9]
    numbers = [int(value) for value in fields if value.lstrip("-").isdigit()]
    total = sum(numbers)
    idle = (numbers[3] if len(numbers) > 3 else 0) + (numbers[4] if len(numbers) > 4 else 0)
    return total, idle


first = cpu_ticks()
time.sleep(window)
second = cpu_ticks()
cpu_percent = None
if first and second and second[0] > first[0]:
    busy = (second[0] - first[0]) - (second[1] - first[1])
    cpu_percent = round(max(0.0, min(100.0, busy / (second[0] - first[0]) * 100.0)), 1)

mem_total = mem_available = 0
for line in read("/proc/meminfo").splitlines():
    if line.startswith("MemTotal:"):
        mem_total = int(line.split()[1]) * 1024
    elif line.startswith("MemAvailable:"):
        mem_available = int(line.split()[1]) * 1024

try:
    uptime_seconds = float(read("/proc/uptime").split()[0])
except (IndexError, ValueError):
    uptime_seconds = None

disk_total = disk_free = None
try:
    info = os.statvfs(os.getcwd())
    disk_total = info.f_frsize * info.f_blocks
    disk_free = info.f_frsize * info.f_bavail
except OSError:
    pass


def docker_json(args):
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=10, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip()[:200] or "docker failed")
    return result.stdout.strip()


container = None
cid = (os.environ.get("CID") or "").strip()
if cid:
    try:
        state = json.loads(docker_json(["inspect", "--format", "{{json .State}}", cid]))
        restarts = int(docker_json(["inspect", "--format", "{{.RestartCount}}", cid]))
        health = state.get("Health") or {}
        log = health.get("Log") or []
        container = {
            "id": cid[:12],
            "status": state.get("Status"),
            "running": bool(state.get("Running")),
            "restart_count": restarts,
            "started_at": state.get("StartedAt"),
            "health_status": health.get("Status"),
            "health_log": [
                {
                    "Start": item.get("Start"),
                    "End": item.get("End"),
                    "ExitCode": item.get("ExitCode"),
                }
                for item in log[-5:]
            ],
        }
    except Exception as exc:
        container = {"id": cid[:12], "error": type(exc).__name__}

containers = []
try:
    raw = docker_json(["compose", "ps", "--format", "json"])
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        containers.append(
            {
                "name": item.get("Name"),
                "service": item.get("Service"),
                "state": item.get("State"),
                "health": item.get("Health"),
            }
        )
except Exception:
    pass

sample = {
    "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "host": {
        "cpu_percent": cpu_percent,
        "mem_total_bytes": mem_total,
        "mem_available_bytes": mem_available,
        "disk_total_bytes": disk_total,
        "disk_free_bytes": disk_free,
        "uptime_seconds": uptime_seconds,
    },
    "container": container,
    "containers": containers,
}

flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
# Open the directory with O_NOFOLLOW too: a symlinked data/ops must not
# redirect a root write, and dir_fd keeps the check atomic with the open.
dir_path = os.path.dirname(out_path) or "."
dir_flags = os.O_RDONLY
if hasattr(os, "O_DIRECTORY"):
    dir_flags |= os.O_DIRECTORY
if hasattr(os, "O_NOFOLLOW"):
    dir_flags |= os.O_NOFOLLOW
try:
    dir_fd = os.open(dir_path, dir_flags)
except OSError:
    sys.exit(0)
try:
    fd = os.open(os.path.basename(out_path), flags, 0o644, dir_fd=dir_fd)
except OSError:
    os.close(dir_fd)
    sys.exit(0)
os.close(dir_fd)
try:
    os.fchmod(fd, 0o644)
    os.write(fd, (json.dumps(sample, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
finally:
    os.close(fd)
PY

# Keep a week of samples; the app only reads the last 24 hours.
find "$OPS_DIR" -name 'ops-*.jsonl' -mtime +7 -delete 2>/dev/null || true

# Watchdog: when the healthcheck has been non-healthy for three samples in a
# row, send one owner message through the Bot API. Auto-restart is off by
# default: a silent restart hides the cause. The module is stdlib-only and
# reads BOT_TOKEN from .env without logging it.
if [ "${WATCHDOG_ENABLED:-1}" = "1" ]; then
  python3 -m app.monitoring.watchdog "$PWD" >/dev/null 2>&1 || true
fi
exit 0
