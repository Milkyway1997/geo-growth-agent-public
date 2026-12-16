FROM node:24-slim AS web
WORKDIR /w
RUN npm i -g pnpm@12.28.0
COPY web/package.json web/pnpm-lock.yaml ./
RUN pnpm i --frozen-lockfile
COPY web/ ./
RUN pnpm build

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 GEO_WEB_DIST=/app/web GEO_PROFILES_DIR=/data/profiles GEO_HEADLESS=1 UV_LINK_MODE=copy
RUN pip install --no-cache-dir uv==0.12.16 && apt-get update && apt-get install -y --no-install-recommends chromium fonts-noto-cjk curl && rm -rf /var/lib/apt/lists/*
ENV GEO_CHROMIUM_PATH=/usr/bin/chromium
WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock ./backend/
RUN cd backend && uv sync --frozen --no-dev
COPY backend/ ./backend/
COPY config/ ./config/
COPY --from=web /w/dist /app/web
WORKDIR /app/backend
EXPOSE 8000
HEALTHCHECK CMD curl -fs http://127.0.0.1:8000/healthz >/dev/null || exit 1
CMD ["sh", "-c", "uv run --no-dev alembic upgrade head && uv run --no-dev uvicorn geo.api.app:app --host 0.0.0.0 --port 8000"]
