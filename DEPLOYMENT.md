# 部署与运维

## 环境要求

- Linux（Ubuntu 22.04+ / CentOS 8+），Docker 24+ 及 Compose v2+
- 4GB+ 内存（推荐 8GB+，Embedding 模型 CPU 推理约占 2-3GB）
- 20GB+ 磁盘（推荐 50GB+；含约 5GB 模型文件、Docker 镜像与 pg_data 卷）

## 部署

### 1. 配置

```bash
cp .env.example .env
```

生产环境需关注的配置项：

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `DATABASE_POOL_SIZE` | `10` | 连接池大小，按并发量调整 |
| `MCP_RATE_LIMIT_QPS` | `100` | 每 Access Key 限流 |
| `EMBEDDING_DEVICE` | `cpu` | 有 GPU 改 `cuda` |
| `CONFLICT_SIMILARITY_THRESHOLD` | `0.85` | 冲突检测相似度阈值（换 embedding 模型后用 `scripts/calibrate_conflict_threshold.py` 重标定） |

`DATABASE_URL` 在 Compose 环境下由 `docker-compose.yml` 按 `POSTGRES_USER/PASSWORD/DB` 变量拼装，无需手动改。

生产环境必须在 `.env` 中显式设置强随机 `POSTGRES_PASSWORD`（留空时 compose 拒绝启动）与 Access Key，不存在默认口令。应用容器入口会用 `POSTGRES_*` 重新组装 `DATABASE_URL` 并对密码做 percent-encode，含 `@ : / ? #` 也可安全使用；非 Compose 直连时需自行 percent-encode `DATABASE_URL` 中的口令。注意：`POSTGRES_PASSWORD` 仅在 `pg_data` 卷**首次初始化**时生效；已有部署改密码需同步执行 `ALTER USER memlake WITH PASSWORD '<新密码>'`（或重建数据卷——会丢数据，先备份）。

### 2. 构建启动

```bash
cd deploy
docker compose --env-file ../.env up -d --build
```

首次构建需编译 AGE/pgvector/zhparser 扩展 + 下载 Embedding 模型，约 15-20 分钟。

### 2.1 需求文档挂载导入（可选叠加层）

`docker-compose.local.yml` 把宿主机需求文档目录挂载进 mem-lake 容器（`/data/reqs`，容器重建不丢），供 `memlake-import-requirements` CLI 导入 Axure/HTML/notes 文档，免去手工 `docker cp`。

```bash
# deploy/.env（不入库）设置宿主机目录
REQS_HOST_DIR=/path/to/reqs

cd deploy
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d mem-lake

# 容器内正式导入（axure/notes 适配器，分批断点续跑）
docker exec deploy-mem-lake-1 memlake-import-requirements /data/reqs --system-code <code> --adapter axure
```

> 注意：该文件不会被 `docker compose up` 自动加载，必须显式 `-f` 指定。

### 2.2 第三方 Embedding API 模式（remote，可选）

硬件不足（内存 <8GB）或希望省去模型下载与本地推理时，可改用第三方 OpenAI 兼容 embedding API，embedding 容器不再下载/加载本地模型，`/embed` 转发到第三方。

```bash
# .env
EMBEDDING_PROVIDER=remote
EMBEDDING_API_BASE=https://api.openai.com/v1   # 或 https://dashscope.aliyuncs.com/compatible-mode/v1 等
EMBEDDING_API_KEY=sk-xxx
EMBEDDING_API_MODEL=text-embedding-3-small
```

```bash
cd deploy
docker compose --env-file ../.env up -d --build   # remote 模式下不下载模型，构建更快、镜像更小
```

`remote` 模式下 embedding 容器只装轻量转发依赖（无 torch/模型）；精排（rerank）禁用，检索自动回退 RRF 原序。

需要注意：

- **维度必须 1024**：模型须输出 1024 维。`text-embedding-3-small` 等默认非 1024 维的需借助 `dimensions=1024` 参数（本项目已自动携带）；或直接选原生 1024 维模型（如智谱 embedding-2/3、硅基流动 BGE-M3、通义 text-embedding-v3 配 1024）。
- **切换即重嵌**：本地 Qwen3 与第三方向量不在同一语义空间，切换后必须由 admin 缺省 `project_id` 调用一次 `reindex_project_vectors` 全量重嵌（项目节点与悬浮需求均覆盖），并用 `scripts/calibrate_conflict_threshold.py` 重新标定冲突阈值（默认 `CONFLICT_SIMILARITY_THRESHOLD=0.85` 标定于本地 Qwen3）。传 `project_id` 时仍只重嵌该项目；全库请求须等待已有项目范围任务完成。
- **指令感知丢失**：本地模式 query 侧使用 Qwen3 非对称指令（`prompt_name="query"`），第三方 API 多不支持，会退化为对称编码，可能影响召回质量，建议切换后实测。
- **隐私边界**：embedding 文本会外发至第三方服务，与默认的「全自托管」定位相悖；默认仍 `local`，仅在明确知情下启用 `remote`。

### 3. 验证

```bash
docker compose ps                                                    # 三容器均为 healthy/running
docker compose logs mem-lake | grep "初始化完成"                      # DB 初始化成功
curl -X POST http://localhost:8000/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}'
```

### 4. 创建首个 Admin Access Key

```bash
docker exec -it deploy-mem-lake-1 memlake-bootstrap-admin
```

明文 Key 仅在 create/rotate 时返回；丢失可 rotate，彻底停用用 revoke。admin 接入后**按顺序**完成：

1. `manage_project_profile`（`action=create`）为项目建画像（`work_dir` 必填）；
2. `manage_system`（`action=create`）建 System 域，再用 `action=add_projects` 挂载项目；
3. `create_access_key` 为 PM / Dev 创建 Access Key，按用途同时配置 `project_scope`、`system_scope` 与可选 `read_only`（项目须已有画像）。

> 顺序不能颠倒：`create_access_key` / `update_access_key_scope` / `manage_system add|set_projects` 都会校验项目已建画像。

### 5. 配置 MCP 客户端

```json
{
  "mcpServers": {
    "mem-lake": {
      "url": "http://<服务器IP>:8000/mcp",
      "headers": { "X-MCP-Key": "ak_xxx.xxx" }
    }
  }
}
```

## 容器架构

| 容器 | 端口 | 职责 |
|------|------|------|
| postgres | 5432 | PostgreSQL 17 + AGE + pgvector + zhparser，数据持久化在 `pg_data` 卷 |
| embedding | 8001 | Qwen3-Embedding-0.6B 向量化服务，mem-lake 通过 HTTP 调用 |
| mem-lake | 8000 | MCP 网关，40 个工具 + RBAC + 限流 |
| mem-lake（可视化控制台） | 8090（默认不映射） | 只读观测台；需 `VISUAL_ENABLED=true` 且非空 `VISUAL_PASSWORD` |

启动顺序：postgres healthy → embedding healthy → mem-lake。默认 compose 会发布 5432/8001 端口，生产环境请通过防火墙限制或移除对应 `ports` 映射，仅对外放行 8000。

可视化控制台默认关闭且不发布 8090。开启前必须在 `.env` 设置强随机 `VISUAL_PASSWORD`（为空会拒绝启动），再按需取消 `deploy/docker-compose.yml` 中 `8090:8090` 的注释并配置访问控制。

## 数据备份与恢复

### 手动备份

```bash
cd deploy
./backup.sh                       # 备份到 backups/
./backup.sh /path/to/dir          # 指定目录
RETENTION_DAYS=14 ./backup.sh     # 保留 14 天（默认 30）
```

`pg_dump -F c` 自定义格式，覆盖关系表、AGE 图数据、pgvector 向量、ag_catalog 元数据。

### 恢复

```bash
cd deploy
./restore.sh                              # 恢复最新备份
./restore.sh backups/memlake_20260808.dump # 恢复指定文件
```

自动执行：停止 mem-lake → 重建数据库 → 恢复数据 → 重启。需输入 `YES` 确认。

### 定时备份

```bash
sudo cp deploy/memlake-backup.cron /etc/cron.d/memlake-backup
sudo chmod 644 /etc/cron.d/memlake-backup
```

每日 2:00 执行，保留 30 天，日志输出到 `deploy/backups/backup.log`。

## 运维操作

### 日志

```bash
docker compose logs -f mem-lake          # 实时应用日志
docker compose logs --tail 100 mem-lake  # 最近 100 行
```

### 重启

```bash
docker compose restart mem-lake   # 单容器
docker compose restart            # 全部
```

### 更新版本

```bash
git pull
docker compose --env-file ../.env up -d --build
```

Schema 说明：业务表 schema 变更由 Alembic 迁移管理（`alembic/versions/`），mem-lake 容器 CMD 先执行 `alembic upgrade head`（幂等）再启动应用；应用启动后校验 `alembic_version` 与迁移脚本目录一致，不一致拒绝启动并在日志中给出处置命令。`0008_audit_action_idx` 使用普通 `CREATE INDEX`，存量审计表较大时会短暂阻塞写入，升级请安排在维护窗口。新增列用 nullable 无默认值在线加列避免表重写。`create_tables()` 保留作为 v1.0.x 过渡期兜底，tsvector 触发器由 `init_knowledge_schema()` 存在性守卫处理（已存在跳过 DDL、缺失才重建）。

存量 v1.0.0 部署原地升级（保留数据）：

```bash
git pull
docker compose build mem-lake
docker compose run --rm mem-lake alembic stamp 0001_initial   # 登记基线（不改动 schema）
docker compose up -d                                           # 启动：容器 CMD 先 upgrade head（含 0002 向量索引 opclass 修复、0003 content_vector 列删除、0004 access_key name/owner、0005 approval_batch submission_id、0006 external_id 表达式索引、0007 索引名对齐），应用再校验版本一致
```

**升级行为变更（v1.1，请先阅读）**：

- **admin 不再持有 PM/Dev 内容写入工具**：`publish_requirement`、`publish_requirements`、`validate_requirements`、`update_requirement_relations`、`update_requirements`、`update_node`、`bind_requirement_to_project`、`submit_dev_artifacts` 仅 PM/Dev 可用；admin 仍保留 `manage_system` / `manage_project_profile` / 密钥管理 / `reindex_project_vectors` 等管理写操作。存量脚本若用 admin Key 调内容写入，需换 PM/Dev Key。
- **项目画像前置**：`create_access_key` / `update_access_key_scope` / `manage_system` 的 `add_projects|set_projects` 要求项目已建画像。存量项目升级后先补建：`manage_project_profile(action=create, work_dir=...)`。
- **`manage_project_profile.work_dir` 必填**：create 与 update 共用同一输入模型，存量画像即使只改描述也需重填 `work_dir`。
- **鉴权收紧（兼容模式）**：`publish_requirement(s)` / `validate_requirements` 会校验 `system_id` 在 Key 的允许集内（`system_scope ∪ project_scope 所隶属 system`）且 `project_id` 已挂载到该系统。只绑定项目的存量 Key 在其项目所属 system 内行为不变；写入未挂载 system 会收到可执行的授权错误。
- **迁移只涉及索引**：0006/0007 无列变更、无数据回写；「中方诊药云系统」「MemLake」等保留域数据不受影响。

早于 v1.0.0 的历史部署仍走备份迁移：`deploy/backup.sh` 备份 → 全新重建（`docker compose down -v` → `up -d --build`）→ `deploy/restore.sh` 恢复；恢复的旧数据须符合 v1.0.0 契约（节点 properties 不得含 `requirement_id` 等白名单外字段、`project_scope` 须为 `{systems,projects}` 字典结构），恢复完成后按上方存量升级流程登记 Alembic 基线。

### 数据库状态查询

```bash
# 节点数
docker exec deploy-postgres-1 psql -U memlake -d memlake -c \
  "SELECT status, count(*) FROM knowledge_node GROUP BY status;"

# 待审批批次
docker exec deploy-postgres-1 psql -U memlake -d memlake -c \
  "SELECT count(*) FROM approval_batch WHERE status='pending_review';"

# Access Key
docker exec deploy-postgres-1 psql -U memlake -d memlake -c \
  "SELECT role, status, count(*) FROM access_key GROUP BY role, status;"
```

## 故障排查

### 容器启动失败

```bash
docker compose ps
docker compose logs mem-lake
docker compose logs postgres
docker compose logs embedding
```

- postgres 首次构建慢：扩展编译需 10-15 分钟
- embedding 健康检查失败：local 模式查看 embedding 镜像构建日志确认模型下载成功；remote 模式确认第三方 API（`EMBEDDING_API_BASE`/`EMBEDDING_API_KEY`）可达且输出 1024 维
- mem-lake 连接数据库失败：检查 postgres healthcheck 状态

### 认证失败

- 请求头包含 `X-MCP-Key: ak_xxx.xxx`
- Key 状态为 active：`docker exec deploy-postgres-1 psql -U memlake -d memlake -c "SELECT key_id, role, status FROM access_key;"`
- 明文丢失只能重新创建

### 连接池耗尽

日志出现 `QueuePool limit reached`，调大 `.env` 中 `DATABASE_POOL_SIZE` 和 `DATABASE_MAX_OVERFLOW`，重启 mem-lake。

### 数据恢复

```bash
cd deploy
./restore.sh --yes backups/latest.dump
```

## 安全基线（生产必读）

- **必须修改默认口令**：`.env` 的 `POSTGRES_PASSWORD` 留空时 compose 会拒绝启动；`DATABASE_URL` 中的口令必须与之同步。Compose 部署由应用入口重新组装 URL 并 percent-encode 密码；非 Compose 直连需自行编码。
- **认证失败限流**：`MCP_AUTH_RATE_LIMIT_QPS` 按来源 IP 统计未携带 Key / 认证失败 / 认证 DB 异常的尝试（1 秒窗口），成功认证的请求不计数。反向代理部署时所有客户端共享代理 IP 的失败预算，建议在网关层同时配置认证失败封禁。
- **默认不暴露数据库/向量服务**：`docker-compose.yml` 不再发布 `5432`/`8001`。本机开发需要直连时使用：
  ```bash
  cd deploy
  docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
  ```
  生产环境不要使用 `docker-compose.dev.yml`；只通过反向代理暴露 HTTPS 443（或内网 8000）。
- **TLS/反向代理**：MCP 的 `X-MCP-Key` 是明文头，公网/跨网络部署必须由 Nginx/Caddy/Traefik 终止 TLS，并传递 `X-Forwarded-Proto: https`；`MCP_PUBLIC_URL` 使用 `https://` 地址。
- **embedding 服务**：默认仅容器网络访问。remote 模式会使用第三方 `EMBEDDING_API_KEY`，绝不能把 `8001` 暴露到公网。
- **备份权限**：`deploy/backup.sh` 已设置 `umask 077`，备份文件仅属主可读；请同时保护备份目录和宿主机磁盘。
