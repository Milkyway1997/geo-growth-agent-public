#!/usr/bin/env bash
# Disposable loopback-only database. Does not read app credentials.
set -euo pipefail
cd "$(dirname "$0")/../backend"
case "${1:-}" in
  "") ;;
  --browser)
    (cd ../web && pnpm run build)
    ;;
  *) echo "Usage: scripts/test.sh [--browser]" >&2; exit 2 ;;
esac
uv sync --locked
pw=$(openssl rand -hex 24)
container=$(docker run --rm -d -e POSTGRES_USER=geo -e POSTGRES_DB=collab_test \
  -e POSTGRES_PASSWORD="$pw" --tmpfs /var/lib/postgresql/data \
  -p 127.0.0.1::5432 pgvector/pgvector:pg17)
trap 'docker stop "$container" >/dev/null' EXIT
for i in {1..60}; do
  if docker exec "$container" pg_isready -q -h 127.0.0.1 -U geo -d collab_test; then break; fi
  sleep 1
done
docker exec "$container" pg_isready -q -h 127.0.0.1 -U geo -d collab_test
port=$(docker port "$container" 5432/tcp | cut -d: -f2)
export GEO_DATABASE_URL="postgresql+psycopg://geo:$pw@127.0.0.1:$port/collab_test"
export GEO_TEST_DATABASE_URL=$GEO_DATABASE_URL
export GEO_SKIP_DOTENV=1
uv run --locked alembic upgrade head
if [[ ${1:-} == --browser ]]; then
  PYTHONPATH=. .venv/bin/python benchmarks/workbench.py
  exit
fi
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python -m pytest -m 'not live' -q --tb=short
