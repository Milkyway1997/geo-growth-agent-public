#!/usr/bin/env bash
# Mac 上一键启动后端。前提：已装 Docker、uv、pnpm；在根目录按 .env.example 配置 .env。用法：deploy/mac-start.sh
# 虚拟环境与浏览器登录目录放在项目目录之外，避免与别的机器/沙箱共用同一份项目目录时互相覆盖、互相锁定。
set -euo pipefail
cd "$(dirname "$0")/.."

# Docker Desktop 在部分 Mac 上不会把 CLI 装进默认 PATH；uv 默认装在 ~/.local/bin。这里自动补一次。
for d in "$HOME/.local/bin" "/Applications/Docker.app/Contents/Resources/bin"; do
  if [ -d "$d" ]; then
    case ":$PATH:" in *":$d:"*) ;; *) PATH="$d:$PATH" ;; esac
  fi
done
export PATH
if ! command -v docker >/dev/null 2>&1; then
  echo "缺少 docker 命令：打开 Docker Desktop → Settings → Advanced 安装 CLI tools，或手动把 /Applications/Docker.app/Contents/Resources/bin 加进 PATH" >&2
  exit 1
fi
if ! command -v uv >/dev/null 2>&1; then
  echo "缺少 uv：curl -LsSf https://astral.sh/uv/install.sh | sh 后重开终端（或把 ~/.local/bin 加进 PATH）" >&2
  exit 1
fi

docker compose -f deploy/compose.dev.yml up -d
cd backend
test -f ../.env || { echo "请先复制 .env.example 到 .env 并配置模型"; exit 1; }
export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-$HOME/.geo-public-venv}"
export GEO_PROFILES_DIR="${GEO_PROFILES_DIR:-$HOME/.geo-public-profiles}"

# 沙箱/IDE 可能把 Playwright 浏览器目录指到临时缓存，这里去掉，使用本机缓存 ~/Library/Caches/ms-playwright
unset PLAYWRIGHT_BROWSERS_PATH
export GEO_HEADLESS="${GEO_HEADLESS:-0}"      # 0=可见窗口，登录/调试时用；日常可设 1
uv sync --locked
uv run playwright install chromium
uv run --env-file ../.env alembic upgrade head
uv run python ../scripts/doctor.py || true
PORT="${GEO_PORT:-8029}"
if lsof -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "✗ 端口 $PORT 已被占用（可能是别的项目）。换一个端口再跑：GEO_PORT=8010 deploy/mac-start.sh"
  echo "  前端同样要指到该端口：cd web && GEO_API_PORT=8010 pnpm dev"
  exit 1
fi
echo "后端端口 ${PORT}；前端启动请用：cd web && GEO_API_PORT=${PORT} pnpm dev"
exec uv run --env-file ../.env uvicorn geo.api.app:app --port "$PORT"
