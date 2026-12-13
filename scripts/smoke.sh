#!/usr/bin/env bash
# Smoke-test a running stack: the reader answers /healthz and the worker's config checks out.
# Run on the host after `docker compose up -d`; exits non-zero on the first failure.
set -euo pipefail
cd "$(dirname "$0")/.."

# The port from the environment, else from the env file (as Compose reads it), else 8080.
env_file="${AINEWS_ENV_FILE:-.env}"
if [ -z "${AINEWS_READER_PORT:-}" ] && [ -f "$env_file" ]; then
  AINEWS_READER_PORT=$(grep -E '^[[:space:]]*AINEWS_READER_PORT=' "$env_file" | tail -n 1 | cut -d= -f2- || true)
  AINEWS_READER_PORT="${AINEWS_READER_PORT%\"}"; AINEWS_READER_PORT="${AINEWS_READER_PORT#\"}"
fi
port="${AINEWS_READER_PORT:-8080}"

# The reader's username and password, when the env file sets both, go through curl's config.
user=""; pass=""
if [ -f "$env_file" ]; then
  user=$(grep -E '^[[:space:]]*AINEWS_READER_USER=' "$env_file" | tail -n 1 | cut -d= -f2- || true)
  pass=$(grep -E '^[[:space:]]*AINEWS_READER_PASSWORD=' "$env_file" | tail -n 1 | cut -d= -f2- || true)
  user="${user%\"}"; user="${user#\"}"; user="${user%\'}"; user="${user#\'}"
  pass="${pass%\"}"; pass="${pass#\"}"; pass="${pass%\'}"; pass="${pass#\'}"
fi
echo "reader: http://127.0.0.1:${port}/healthz"
if [ -n "$user" ] && [ -n "$pass" ]; then
  printf 'header = "Authorization: Basic %s"\n' "$(printf '%s:%s' "$user" "$pass" | base64 -w0)" \
    | curl -fsS -K - "http://127.0.0.1:${port}/healthz"
else
  curl -fsS "http://127.0.0.1:${port}/healthz"
fi
echo

echo "worker: ainews check"
docker compose exec -T worker ainews check

echo "smoke ok"
