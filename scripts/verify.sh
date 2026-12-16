#!/usr/bin/env bash
# Local and CI entry point. No external model or publishing account is required.
# Requires Docker, uv, Node.js and pnpm. Install system browser dependencies on Linux.
set -euo pipefail
cd "$(dirname "$0")/.."
export GEO_SKIP_DOTENV=1
export UV_PYTHON="${UV_PYTHON:-3.12}"
unset UV_PROJECT_ENVIRONMENT
(
  cd backend
  uv sync --locked
  if [[ "${GEO_BROWSER_CHANNEL:-}" != chrome ]]; then
    uv run --locked playwright install chromium
  fi
)
if [[ -e .git ]]; then
  git diff --check
  git diff --cached --check
  python3 scripts/check_share.py
fi
(
  cd web
  pnpm install --frozen-lockfile
  pnpm run lint
  pnpm exec tsc -b --force
)
./scripts/test.sh
(
  cd backend
  uv pip check
  for suite in visibility panels power strategy; do
    .venv/bin/python -IB "benchmarks/$suite.py"
  done
)
# --browser builds the production bundle and boots an isolated API/database.
./scripts/test.sh --browser
