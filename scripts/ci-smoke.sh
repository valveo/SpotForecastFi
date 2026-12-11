#!/usr/bin/env bash
# Smoke tests for a locally built image tagged spotforecastfi:ci and
# ghcr.io/valveo/spotforecastfi:ci. Used by CI on amd64 and arm64.
set -euo pipefail
cd "$(dirname "$0")/.."
export SPOTFORECAST_VERSION=ci

echo "== image =="
docker run --rm spotforecastfi:ci --version
# LightGBM must load (needs libgomp in the image).
docker run --rm --entrypoint python spotforecastfi:ci -c "import lightgbm; print(lightgbm.__version__)"
test "$(docker run --rm --entrypoint id spotforecastfi:ci -u)" != "0"
# No API key: the archiver must refuse to start with a clear error.
if docker run --rm spotforecastfi:ci archive --once; then exit 1; fi
# No completed cycle yet: healthcheck must report unhealthy.
if docker run --rm spotforecastfi:ci healthcheck; then exit 1; fi

echo "== compose (database + migrations on a clean host) =="
printf 'POSTGRES_PASSWORD=%s\nAPI_DB_PASSWORD=%s\nFINGRID_API_KEY=dummy\n' \
  "$(openssl rand -hex 16)" "$(openssl rand -hex 16)" > .env
docker compose up --no-build --exit-code-from migrate db migrate
# Running again must be a no-op.
docker compose up --no-build --exit-code-from migrate db migrate
# One forecast run without a model (baseline fallback), then the API answers.
# (--exit-code-from stopped the database above, so start it again.)
docker compose up -d --wait --no-build db
docker compose run --rm --no-deps forecaster forecast --once
docker compose up -d --no-build --no-deps api
for i in $(seq 30); do curl -fsS http://127.0.0.1:8000/health && echo && break; sleep 2; done
curl -fsS "http://127.0.0.1:8000/api/v1/timeline?hours=24" > /dev/null
curl -fsS http://127.0.0.1:8000/ | grep -q SpotForecastFi
# The built web UI is in the image: its script asset must be served.
asset=$(curl -fsS http://127.0.0.1:8000/ | grep -o 'assets/index-[^"]*\.js' | head -1)
test -n "$asset" && curl -fsS "http://127.0.0.1:8000/$asset" > /dev/null
for p in metrics status outages "production/forecast"; do curl -fsS "http://127.0.0.1:8000/api/v1/$p" > /dev/null; done
echo "== memory use ($(uname -m)) =="
docker stats --no-stream --format "{{.Name}}: {{.MemUsage}}"
docker image inspect spotforecastfi:ci --format "image size: {{.Size}} bytes"
docker compose down -v
