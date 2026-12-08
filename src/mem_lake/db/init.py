"""扩展安装与初始化：CREATE EXTENSION age/pgvector/zhparser、AGE 图创建、业务表建表、
tsvector 触发器。

职责边界：
- init_database()：幂等存在性检查（fail-fast），不重复 CREATE EXTENSION。
  扩展与图的实体创建由 deploy/init/001_extensions.sql 在容器启动时完成，
  应用启动时调用验证它们就位，缺失则抛 RuntimeError 指引修复。
- create_tables()：用 Base.metadata.create_all 幂等建业务表（v1.0.0 全新安装-only，
  schema 由 create_all 按 models.py 全量生成）。
  通过 import 各模块 models 触发 ORM 注册到 Base.metadata。
- init_knowledge_schema()：在 knowledge_node 表存在后，创建 tsvector 触发器。
  必须在 create_tables 之后调用。幂等设计：DROP IF EXISTS + CREATE。

技术决策：
- tsvector 自动维护用内置触发器函数 tsvector_update_trigger(column, config, text_cols)
- 项目隔离由应用层 validate_project_access + FilterSpec 实现（部署连接用户是表 owner，
  RLS 不 FORCE 时天然绕过，故不创建 RLS 策略）
"""

import logging

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from mem_lake.config import get_settings

logger = logging.getLogger("mem_lake.db.init")

REQUIRED_EXTENSIONS = ("age", "vector", "zhparser")


async def create_tables(session: AsyncSession) -> None:
    """幂等创建所有已注册的业务表（v1.0.0 全新安装-only，schema 由 create_all 全量生成）。

    通过 import 各模块 models 触发 ORM 注册到 Base.metadata，再调用 create_all。
    create_all 对已存在的表跳过，幂等安全。
    """
    # 触发各模块 ORM 注册到 Base.metadata（import 即注册）
    from mem_lake.approval import models as _approval_models  # noqa: F401
    from mem_lake.audit import models as _audit_models  # noqa: F401
    from mem_lake.auth import models as _auth_models  # noqa: F401
    from mem_lake.db.base import Base
    from mem_lake.gateway import models as _gateway_models  # noqa: F401
    from mem_lake.knowledge import models as _knowledge_models  # noqa: F401

    conn = await session.connection()
    await conn.run_sync(Base.metadata.create_all)


async def check_extensions(session: AsyncSession) -> dict[str, bool]:
    """检查三个扩展是否已安装。返回 {扩展名: 是否已安装}。"""
    result = await session.execute(
        text("SELECT extname FROM pg_extension WHERE extname = ANY(:names)"),
        {"names": list(REQUIRED_EXTENSIONS)},
    )
    installed = {row[0] for row in result}
    return {ext: ext in installed for ext in REQUIRED_EXTENSIONS}


async def check_chinese_fts(session: AsyncSession) -> bool:
    """检查中文全文检索配置 'chinese' 是否存在。"""
    result = await session.execute(
        text("SELECT 1 FROM pg_ts_config WHERE cfgname = 'chinese'")
    )
    return result.first() is not None


async def check_graph_exists(session: AsyncSession, graph_name: str) -> bool:
    """检查指定名称的 AGE 图是否存在。"""
    result = await session.execute(
        text("SELECT 1 FROM ag_catalog.ag_graph WHERE name = :name"),
        {"name": graph_name},
    )
    return result.first() is not None


async def init_knowledge_schema(session: AsyncSession) -> None:
    """在 knowledge_node 表存在后，幂等创建 tsvector 触发器。

    必须在 create_tables 之后调用。

    创建内容：
    - tsvector 触发器 trg_knowledge_node_tsv：
      BEFORE INSERT OR UPDATE 时用 memlake_knowledge_tsv_trigger 维护 content_tsv
      基于 'chinese' 配置（zhparser 分词）从 title/content 和类型关键 properties 生成

    幂等：存在性守卫——触发器已存在则跳过 DDL（定义变更须走 Alembic 迁移），
    仅缺失时 DROP TRIGGER IF EXISTS + CREATE TRIGGER。

    注：项目隔离由应用层 validate_project_access + FilterSpec（project_id 过滤）
    实现，不创建 RLS 策略（部署连接用户是表 owner，RLS 不 FORCE 时天然绕过）。
    """
    exists = await session.execute(
        text(
            "SELECT 1 FROM pg_trigger WHERE tgname = 'trg_knowledge_node_tsv' "
            "AND tgrelid = 'knowledge_node'::regclass"
        )
    )
    if exists.first() is not None:
        return

    # 类型感知全文索引：仅选择关键 properties，title/content 与新属性均为默认权重。
    # 与 0009_expand_fts 迁移保持一致；既有触发器变更只能走 Alembic。
    await session.execute(
        text(
            """
            CREATE OR REPLACE FUNCTION memlake_knowledge_tsv_trigger() RETURNS trigger AS $$
            DECLARE
                props_text text := '';
            BEGIN
                CASE NEW.type
                    WHEN 'CodeSnippet' THEN
                        props_text := concat_ws(' ',
                            NEW.properties->>'name', NEW.properties->>'signature',
                            NEW.properties->>'file_path', NEW.properties->>'responsibility',
                            NEW.properties->>'language', NEW.properties->>'snippet');
                    WHEN 'Requirement' THEN
                        props_text := concat_ws(' ',
                            NEW.properties->>'module', NEW.properties->>'acceptance_criteria',
                            NEW.properties->>'external_id');
                    WHEN 'Pitfall' THEN
                        props_text := concat_ws(' ',
                            NEW.properties->>'symptom', NEW.properties->>'root_cause',
                            NEW.properties->>'solution', NEW.properties->>'severity');
                    WHEN 'Solution' THEN
                        props_text := concat_ws(' ',
                            NEW.properties->>'approach', NEW.properties->>'version',
                            NEW.properties->>'alternatives');
                    WHEN 'DesignIntent' THEN
                        props_text := concat_ws(' ',
                            NEW.properties->>'rationale', NEW.properties->>'trade_offs',
                            NEW.properties->>'references');
                    WHEN 'Decision' THEN
                        props_text := concat_ws(' ',
                            NEW.properties->>'decision_id', NEW.properties->>'decision');
                    WHEN 'ProjectProfile' THEN
                        props_text := concat_ws(' ',
                            NEW.properties->>'name', NEW.properties->>'description',
                            NEW.properties->>'tech_stack', NEW.properties->>'architecture',
                            NEW.properties->>'work_dir', NEW.properties->>'repo');
                    ELSE
                        props_text := '';
                END CASE;
                NEW.content_tsv := to_tsvector('public.chinese', coalesce(NEW.title, ''))
                    || to_tsvector('public.chinese', coalesce(NEW.content, ''))
                    || to_tsvector('public.chinese', props_text);
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            """
        )
    )
    await session.execute(text("DROP TRIGGER IF EXISTS trg_knowledge_node_tsv ON knowledge_node"))
    await session.execute(
        text(
            "CREATE TRIGGER trg_knowledge_node_tsv "
            "BEFORE INSERT OR UPDATE ON knowledge_node "
            "FOR EACH ROW EXECUTE FUNCTION memlake_knowledge_tsv_trigger()"
        )
    )


async def init_database() -> None:
    """应用启动时的幂等检查：扩展、中文 FTS 配置、AGE 图。

    任一缺失抛 RuntimeError，指引运行 deploy/init/001_extensions.sql。

    注意：本函数不创建业务表与触发器/RLS，由应用启动流程在 init_database 后
    调用 create_tables + init_knowledge_schema 完成。
    """
    from mem_lake.db.session import AsyncSessionLocal

    settings = get_settings()
    async with AsyncSessionLocal() as session:
        exts = await check_extensions(session)
        missing = [k for k, v in exts.items() if not v]
        if missing:
            raise RuntimeError(
                f"缺少 PostgreSQL 扩展: {missing}。"
                "请确认 PostgreSQL 容器已启动且 deploy/init/001_extensions.sql 已执行。"
            )

        if not await check_chinese_fts(session):
            raise RuntimeError(
                "缺少中文全文检索配置 'chinese'。"
                "请确认 deploy/init/001_extensions.sql 已执行。"
            )

        if not await check_graph_exists(session, settings.AGE_GRAPH_NAME):
            raise RuntimeError(
                f"缺少 AGE 图 '{settings.AGE_GRAPH_NAME}'。"
                "请确认 deploy/init/001_extensions.sql 已执行。"
            )


async def check_embedding_dimension(session: AsyncSession, expected: int) -> None:
    """启动时校验 node_embedding.content_vector 的维度与配置一致。

    维度变更需要重建列 + 全量重嵌，不能只改环境变量；不一致时 fail-fast。
    """
    try:
        result = await session.execute(
            text(
                "SELECT format_type(atttypid, atttypmod) "
                "FROM pg_attribute "
                "WHERE attrelid = 'node_embedding'::regclass "
                "AND attname = 'content_vector'"
            )
        )
    except SQLAlchemyError as exc:
        raise RuntimeError(
            "无法读取 node_embedding.content_vector 类型：表/列不存在或数据库不可用；"
            "请先执行 alembic upgrade head"
        ) from exc
    actual = result.scalar()
    if actual is None:
        raise RuntimeError("node_embedding.content_vector 列不存在，请检查迁移")
    expected_type = f"vector({expected})"
    if str(actual) != expected_type:
        raise RuntimeError(
            f"embedding 维度不匹配：配置 {expected}，数据库列类型 {actual}。"
            "维度变更需要迁移并全量重嵌，不能只改 EMBEDDING_DIMENSION。"
        )


async def check_migrations_synced(session: AsyncSession) -> None:
    """启动时校验 Alembic 迁移版本与脚本目录一致。

    比对数：
    - 数据库 alembic_version 表登记的当前版本
    - 脚本目录 alembic/versions 的 head revision

    不一致（含缺 alembic_version 表的全新/存量库）→ 抛 RuntimeError，
    指明处置命令（upgrade head / stamp head），避免 schema 静默漂移。

    过渡约定：v1.0.x 内 create_tables 的幂等 ALTER 与 Alembic revision 并存
    且保持一致；本校验确保两者之一缺失时启动即暴露。
    """
    from alembic.config import Config
    from sqlalchemy import inspect

    conn = await session.connection()
    tables = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names())

    if "alembic_version" not in tables:
        raise RuntimeError(
            "数据库未登记 Alembic 迁移版本（缺 alembic_version 表）。"
            "全新安装请执行：alembic upgrade head；存量库请执行：alembic stamp head。"
            "详见 DEPLOYMENT.md「更新版本」章节。"
        )

    result = await session.execute(text("SELECT version_num FROM alembic_version"))
    db_current = result.scalar()

    cfg = Config()
    cfg.set_main_option("script_location", "alembic")
    from alembic.script import ScriptDirectory

    script_head = ScriptDirectory.from_config(cfg).get_current_head()

    if db_current != script_head:
        raise RuntimeError(
            f"数据库 Alembic 版本（{db_current!r}）与脚本目录 head（{script_head!r}）不一致。"
            "处置：执行 alembic upgrade head 应用增量迁移；"
            "若确认库 schema 实际已是最新（仅版本登记错位），执行 alembic stamp head 重新登记。"
            "（容器部署由启动命令自动执行 upgrade；本地开发在项目根目录、conda memlake 环境执行）"
        )
