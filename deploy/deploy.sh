#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
git fetch --prune origin
if [ -n "${DEPLOY_SHA:-}" ]; then
  git reset --hard "$DEPLOY_SHA"
else
  git reset --hard origin/main
fi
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
