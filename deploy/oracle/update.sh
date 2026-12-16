#!/usr/bin/env bash
# Pull the latest code from GitHub and restart what changed.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE/../.."
git pull --ff-only
cd "$HERE"
docker compose --env-file .env up -d --build
docker image prune -f >/dev/null
docker compose --env-file .env ps
