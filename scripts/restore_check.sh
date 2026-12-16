#!/usr/bin/env bash
# 把备份恢复到一个独立的临时库并读取关键记录，证明备份可用；完成后删除临时库（不碰业务库）。
# 用法：scripts/restore_check.sh <备份文件>
#   本机有 PostgreSQL 客户端：PG_BINDIR 指定工具目录（带末尾 /），GEO_PG_HOSTOPT 指定连接参数（缺省 -h 127.0.0.1 -p 55449 -U geo）
#   本机没有：自动在运行中的数据库容器里执行（见 scripts/_pg.sh）
set -euo pipefail
. "$(dirname "$0")/_pg.sh"
F=$1; DB=geo_public_restore_check_$$
[ -s "$F" ] || { echo "✗ 备份文件不存在或为空：$F" >&2; exit 1; }
MODE=$(pg_mode pg_restore)
if [ "$MODE" = native ]; then
  BIN=${PG_BINDIR:-}; HOSTOPT=${GEO_PG_HOSTOPT:-"-h 127.0.0.1 -p 55449 -U geo"}
  run() { local t=$1; shift; ${BIN}$t $HOSTOPT "$@"; }
  restore() { run pg_restore -d $DB --no-owner "$F"; }
else
  C=${MODE#docker:}
  run() { local t=$1; shift; docker exec -i "$C" $t -U geo "$@"; }
  restore() { docker exec -i "$C" pg_restore -U geo -d $DB --no-owner < "$F"; }
fi
run createdb "$DB"
trap 'run dropdb "$DB"' EXIT
restore
for t in task task_step operation_record subject knowledge_item run planned_sample sample_attempt action content_item publication publish_operation retest model_usage product_job retrieval_check entity_check content_plan; do
  n=$(run psql -d $DB -tAc "select count(*) from $t"); echo "$t=$n"
done
echo "✓ 恢复校验完成（临时库已删除）"
