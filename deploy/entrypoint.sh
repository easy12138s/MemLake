#!/bin/sh
# 应用容器入口：从 POSTGRES_* 重新组装 DATABASE_URL（密码 URL 编码），再执行迁移与启动。
#
# 为什么不在 compose 里直接拼 URL：Compose 的字符串插值不会做 percent-encoding，
# 强随机密码含 @ : / ? # 时会把 URL 解析坏。这里统一在启动期编码，兼顾
# “POSTGRES_* 为单一凭据来源”和 URL 合法性。
set -eu

if [ -n "${POSTGRES_PASSWORD:-}" ]; then
  DATABASE_URL="$(
    python - <<'PY'
import os
from urllib.parse import quote

user = quote(os.environ.get("POSTGRES_USER", "memlake"), safe="")
password = quote(os.environ["POSTGRES_PASSWORD"], safe="")
database = quote(os.environ.get("POSTGRES_DB", "memlake"), safe="")
host = os.environ.get("POSTGRES_HOST", "postgres")
port = os.environ.get("POSTGRES_PORT", "5432")
print(
    f"postgresql+psycopg_async://{user}:{password}@{host}:{port}/{database}"
)
PY
  )"
  export DATABASE_URL
fi

alembic upgrade head
exec python -m mem_lake.main
