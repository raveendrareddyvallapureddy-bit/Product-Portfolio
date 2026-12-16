#!/usr/bin/env bash
# Nightly copy of the ReguRadar database, kept for 14 days. Run by cron as root.
set -euo pipefail
DATA_ROOT="${DATA_ROOT:-/srv/products}"
HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$DATA_ROOT/reguradar/backups"
chown 10001:10001 "$DATA_ROOT/reguradar/backups"
stamp="$(date +%F)"
docker compose -f "$HERE/docker-compose.yml" --env-file "$HERE/.env" exec -T reguradar python -c "
import sqlite3
src = sqlite3.connect('/data/reguradar.db')
dst = sqlite3.connect('/data/backups/reguradar-$stamp.db')
src.backup(dst)
dst.close()
"
find "$DATA_ROOT/reguradar/backups" -name 'reguradar-*.db' -mtime +14 -delete
