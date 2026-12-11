# Mem Lake 应用镜像
# 基于 python:3.11-slim，安装项目依赖并启动 FastMCP HTTP 服务
FROM python:3.11-slim

# 替换为国内 Debian 镜像源（加速 apt 下载）
RUN sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources 2>/dev/null \
    || sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list 2>/dev/null \
    || true

# 安装 libpq5（psycopg3 binary 依赖）
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

# 使用腾讯 PyPI 镜像加速（2026-10-06 实测：腾讯 ~4.4MB/s vs 阿里云 ~93KB/s，
# 本机链路对阿里云出口带宽受限；fastmcp/onnxruntime 等包体积较大）
RUN pip config set global.index-url https://mirrors.cloud.tencent.com/pypi/simple

WORKDIR /app
COPY pyproject.toml /app/
# 依赖层：src 置空只触发第三方依赖安装，pyproject 不变则此层长期命中缓存，
# 代码变更不会导致 fastmcp 等大依赖重新下载（改代码重建从分钟级降到秒级）
RUN mkdir -p /app/src && pip install --no-cache-dir /app
COPY src/ /app/src/
# Alembic 迁移脚本：app 容器启动前执行 alembic upgrade head（FIX-01 迁移机制），
# 全新库自动建表并登记版本，存量库自动增量迁移；配合 lifespan 内的版本校验。
COPY alembic.ini /app/
COPY alembic/ /app/alembic/
# 启动入口：从 POSTGRES_* 组装 URL（密码 percent-encode）后再跑迁移
COPY deploy/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# 代码层：依赖已就位，仅重装项目自身（不含 sentence-transformers 可选依赖，
# app 容器通过 HTTP 调用 embedding 服务）
RUN pip install --no-cache-dir /app

EXPOSE 8000
# 入口先执行 alembic upgrade head（幂等），再启动 FastMCP（python -m mem_lake.main）
CMD ["/app/entrypoint.sh"]
