#!/usr/bin/env bash
# 备份业务库（任务、结果、发布记录、证据引用）。凭据/profile 不在库里，也不在备份里。
# 用法：scripts/backup.sh [输出目录=./backups]
#   本机有 pg_dump：连接串取 GEO_PG_DSN（缺省 postgresql://geo@127.0.0.1:55449/geo_public），pg_dump 路径可用 PG_BIN 指定
#   本机没有 pg_dump：自动在运行中的数据库容器里执行（见 scripts/_pg.sh；GEO_PG_CONTAINER 可显式指定）
set -euo pipefail
. "$(dirname "$0")/_pg.sh"
OUT=${1:-./backups}; mkdir -p "$OUT"
F="$OUT/geo-$(date +%Y%m%d-%H%M%S).dump"
MODE=$(pg_mode pg_dump)
if [ "$MODE" = native ]; then
  ${PG_BIN:-pg_dump} -Fc -d "${GEO_PG_DSN:-postgresql://geo@127.0.0.1:55449/geo_public}" -f "$F"
else
  docker exec "${MODE#docker:}" pg_dump -Fc -U geo -d "${GEO_PG_DB:-geo_public}" > "$F"
fi
[ -s "$F" ] || { echo "✗ 备份文件为空：$F" >&2; exit 1; }
echo "$F"
