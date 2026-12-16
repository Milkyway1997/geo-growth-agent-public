#!/usr/bin/env bash
# 备份/恢复脚本共用：本机有 PostgreSQL 客户端就用本机的；没有就在运行中的数据库容器里执行（Mac 常见情况）。
# 容器：GEO_PG_CONTAINER 显式指定；否则自动找 dev（compose 项目 geo-growth-public / 服务 postgres）或 prod（项目 geo-growth-public-prod / 服务 db）。
# 不读取、不打印任何密码：容器内以 geo 用户本地连接。
pg_container() {
  if [ -n "${GEO_PG_CONTAINER:-}" ]; then echo "$GEO_PG_CONTAINER"; return; fi
  command -v docker >/dev/null 2>&1 || return 0
  local c
  for pair in "geo-growth-public postgres" "geo-growth-public-prod db"; do
    set -- $pair
    c=$(docker ps --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2" \
      --format '{{.Names}}' 2>/dev/null | head -1)
    if [ -n "$c" ]; then echo "$c"; return; fi
  done
}

# 用法：pg_mode <本机工具名>  → 输出 native 或 docker:<容器名>，都没有时报错退出
pg_mode() {
  local tool=$1
  if [ -n "${PG_BIN:-}${PG_BINDIR:-}" ] || command -v "$tool" >/dev/null 2>&1; then echo native; return; fi
  local c; c=$(pg_container)
  if [ -n "$c" ]; then echo "docker:$c"; return; fi
  echo "✗ 本机没有 $tool，也没找到运行中的数据库容器。安装 PostgreSQL 客户端（brew install libpq），或先启动数据库容器，或设置 GEO_PG_CONTAINER。" >&2
  exit 2
}
