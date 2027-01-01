#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p data/backups
docker compose exec -T app python -m app.migration \
  --source /data/lammot.db --dest "/data/backups/lammot-$STAMP.db"
# Snapshots hold user data; keep them unreadable for other host users.
docker compose exec -T app chmod 600 "/data/backups/lammot-$STAMP.db"
for f in cookies.txt cookies-reserve.txt; do
  docker compose exec -T app sh -c \
    "test -f /data/$f && install -m 600 /data/$f /data/backups/$f.$STAMP" || true
done
docker compose exec -T app find /data/backups -name 'lammot-*.db' -mtime +14 -delete
docker compose exec -T app find /data/backups -name 'cookies*.txt.*' -mtime +60 -delete
