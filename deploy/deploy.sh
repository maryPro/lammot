#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
git fetch --prune origin
if [ -n "${DEPLOY_SHA:-}" ]; then
  git reset --hard "$DEPLOY_SHA"
else
  git reset --hard origin/main
fi

# Build facts for /status: the image has no .git, so these are passed as
# build args. Never secrets — just the commit and its subject.
export GIT_SHA="$(git rev-parse --short HEAD)"
export GIT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
export GIT_COMMIT_DATE="$(git show -s --format=%cs HEAD)"
export GIT_SUBJECT="$(git show -s --format=%s HEAD)"
export BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# One file the app reads read-only: which commit was deployed and whether it
# came up healthy. A failed deploy is recorded too, so /status never pretends
# the previous success was the latest attempt. data/ is owned by app uid 10001,
# so a temp file created there could be swapped for a symlink between write and
# chmod; create it with mkstemp, chmod the fd, then rename over deploy.json.
write_deploy() {
  mkdir -p data
  python3 - "$1" "$GIT_SHA" "$GIT_BRANCH" "$GIT_SUBJECT" data/deploy.json <<'PY'
import json
import os
import sys
import tempfile
import time

status, sha, branch, subject, dest = sys.argv[1:6]
payload = {
    "status": status,
    "sha": sha,
    "branch": branch,
    "subject": subject,
    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
fd, tmp = tempfile.mkstemp(prefix=".deploy.", dir=os.path.dirname(dest) or ".")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
        handle.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PY
}

# A failure after `up -d --wait` (caddy recreate, healthz exec) would otherwise
# leave the previous deploy.json "ok" next to the newly running image.
DEPLOY_RECORDED=0
record_failed_deploy() {
  status=$?
  if [ "${DEPLOY_RECORDED}" != "1" ]; then
    write_deploy "failed" || true
    DEPLOY_RECORDED=1
  fi
  return "$status"
}
trap record_failed_deploy ERR

if docker image inspect lammot-app >/dev/null 2>&1; then
  docker tag lammot-app lammot-app:prev
fi
# Snapshot the database before the new code touches it: the image rollback
# below restores code, not data.
if [ -n "$(docker compose ps --status running --quiet app 2>/dev/null || true)" ]; then
  ./deploy/backup.sh
fi
if [ "${REBUILD:-0}" = "1" ]; then
  docker compose build --no-cache --pull
else
  docker compose build --pull
fi
if ! docker compose up -d --wait --wait-timeout 180 --remove-orphans; then
  echo "deploy failed: rolling back to lammot-app:prev" >&2
  write_deploy "failed"
  DEPLOY_RECORDED=1
  if docker image inspect lammot-app:prev >/dev/null 2>&1; then
    docker tag lammot-app:prev lammot-app
    docker compose up -d --no-deps --wait --wait-timeout 180 app
  fi
  exit 1
fi
# A single-file bind mount keeps the old inode, so recreate caddy to apply a
# changed Caddyfile. Certificates stay in the caddy_data volume.
docker compose up -d --force-recreate caddy
docker image prune -f
docker compose ps
docker compose exec -T app python -c \
  "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5)"
# Recorded only after the container answered /healthz from inside.
write_deploy "ok"
DEPLOY_RECORDED=1
