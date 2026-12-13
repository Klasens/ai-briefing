#!/usr/bin/env bash
# Copy changedetection.io's generated API key into .env and restart the worker.
# Run once after the first `docker compose up -d`, and again only if the changedetection volume
# is recreated. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] || cp .env.example .env

key=$(docker compose exec -T changedetection python3 -c \
  'import json; print(json.load(open("/datastore/changedetection.json"))["settings"]["application"]["api_access_token"])')

if [ -z "$key" ]; then
  echo "could not read the API key; is the changedetection service up and healthy?" >&2
  exit 1
fi

if grep -q '^CHANGEDETECTION_API_KEY=' .env; then
  sed -i "s|^CHANGEDETECTION_API_KEY=.*|CHANGEDETECTION_API_KEY=${key}|" .env
else
  printf '\nCHANGEDETECTION_API_KEY=%s\n' "$key" >> .env
fi
chmod 600 .env

docker compose up -d worker
echo "CHANGEDETECTION_API_KEY written to .env; worker recreated."
