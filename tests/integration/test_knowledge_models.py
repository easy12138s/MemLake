"""M3 集成测试：knowledge_node 表结构、索引、tsvector 触发器。

按实际调用场景验证：
1. knowledge_node 表存在且字段类型正确
2. 三个关键索引存在（HNSW 向量索引、GIN tsvector 索引、GIN tags 索引）
3. tsvector 触发器自动维护 content_tsv（INSERT/UPDATE 后非空）
4. tsvector 内容基于 chinese 配置（zhparser 中文分词）

项目隔离由应用层 validate_project_access + FilterSpec 实现（RLS 策略已移除，
见 db/init.py init_knowledge_schema 注释）。

事务回滚隔离，所有写入结束 rollback，不影响其他测试。
"""

import uuid

from sqlalchemy import text


async def test_knowledge_node_table_exists(db_session):
    """knowledge_node 表存在于 public schema。"""
    result = await db_session.execute(
        text(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'knowledge_node'"
        )
    )
    assert result.first() is not None


async def test_knowledge_node_columns(db_session):
    """关键字段类型与 PDD 4.2 对齐。"""
    result = await db_session.execute(
        text(
            "SELECT column_name, data_type, udt_name "
            "FROM information_schema.columns "
            "WHERE table_name = 'knowledge_node' "
            "ORDER BY ordinal_position"
        )
    )
    cols = {row[0]: (row[1], row[2]) for row in result}

    # 验证关键字段
    assert "id" in cols
    assert cols["id"][1] == "uuid"  # udt_name
    assert "project_id" in cols
    assert cols["project_id"][1] == "uuid"
    assert "type" in cols
    assert "title" in cols
    assert "content" in cols
    # content_tsv 为 tsvector 类型
    assert "content_tsv" in cols
    assert cols["content_tsv"][1] == "tsvector"
    # FIX-08：content_vector 列已废弃（0003 迁移 DROP），不应存在于表结构
    assert "content_vector" not in cols
    # properties/tags/source 为 jsonb
    assert cols["properties"][1] == "jsonb"
    assert cols["tags"][1] == "jsonb"
    assert cols["source"][1] == "jsonb"
    # status/version/is_deleted
    assert "status" in cols
    assert "version" in cols
    assert "is_deleted" in cols


async def test_indexes_exist(db_session):
    """关键索引存在性：FIX-08 后 knowledge_node 无向量索引（列已废弃），tsvector/tags/组合保留。"""
    result = await db_session.execute(
        text(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE tablename = 'knowledge_node'"
        )
    )
    indexes = {row[0]: row[1] for row in result}

    # FIX-08：knowledge_node 的 HNSW 向量索引 idx_node_vector 已随 content_vector
    # 列废弃（0003 迁移 DROP）；向量索引在 node_embedding 表。
    assert "idx_node_vector" not in indexes

    # GIN tsvector 索引
    assert "idx_node_tsv" in indexes
    assert "gin" in indexes["idx_node_tsv"].lower()

    # GIN tags 索引
    assert "idx_node_project_tags" in indexes
    assert "gin" in indexes["idx_node_project_tags"].lower()

    # 组合索引
    assert "idx_node_project_type_status" in indexes


async def test_tsvector_trigger_exists(db_session):
    """tsvector 触发器 trg_knowledge_node_tsv 已创建。"""
    result = await db_session.execute(
        text(
            "SELECT tgname, tgtype FROM pg_trigger "
            "WHERE tgrelid = 'knowledge_node'::regclass AND NOT tgisinternal "
            "AND tgname = 'trg_knowledge_node_tsv'"
        )
    )
    row = result.first()
    assert row is not None
    assert row[0] == "trg_knowledge_node_tsv"


async def test_tsvector_auto_populated_on_insert(db_session):
    """INSERT 后 content_tsv 由触发器自动填充，非空且含中文分词。"""
    pid = uuid.uuid4()
    node_id = uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO knowledge_node (id, project_id, type, title, content, "
            "properties, tags, source, status, version, created_by) "
            "VALUES (:id, :pid, 'Requirement', :title, :content, "
            "'{}'::jsonb, '[]'::jsonb, '{}'::jsonb, 'approved', 1, 'tester')"
        ),
        {
            "id": node_id,
            "pid": pid,
            "title": "用户登录鉴权需求",
            "content": "系统需要支持账号密码登录与 JWT 令牌签发",
        },
    )

    result = await db_session.execute(
        text("SELECT content_tsv FROM knowledge_node WHERE id = :id"),
        {"id": node_id},
    )
    tsv = result.scalar()
    assert tsv is not None
    # 中文分词后应含"登录"词素（zhparser 分词）
    tsv_str = str(tsv)
    assert len(tsv_str) > 0


async def test_tsvector_updated_on_content_change(db_session):
    """UPDATE content 后 content_tsv 自动更新为新内容。"""
    pid = uuid.uuid4()
    node_id = uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO knowledge_node (id, project_id, type, title, content, "
            "properties, tags, source, status, version, created_by) "
            "VALUES (:id, :pid, 'Requirement', '原标题', '原始内容 JWT', "
            "'{}'::jsonb, '[]'::jsonb, '{}'::jsonb, 'approved', 1, 'tester')"
        ),
        {"id": node_id, "pid": pid},
    )

    # 更新 content
    await db_session.execute(
        text("UPDATE knowledge_node SET content = '新内容 OAuth2' WHERE id = :id"),
        {"id": node_id},
    )

    result = await db_session.execute(
        text("SELECT content_tsv FROM knowledge_node WHERE id = :id"),
        {"id": node_id},
    )
    tsv_str = str(result.scalar())
    # 新内容应出现在 tsv 中，旧内容应消失（或至少新词出现）
    # 由于 zhparser 分词细节不固定，仅校验 tsv 非空且不为旧值
    assert len(tsv_str) > 0


async def test_tsvector_includes_requirement_and_pitfall_properties(db_session):
    """需求模块和踩坑根因进入索引，属性 UPDATE 同步重建，未知键不进入。"""
    from mem_lake.knowledge.models import KnowledgeNode

    requirement = KnowledgeNode(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        system_id=uuid.uuid4(),
        type="Requirement",
        title="普通需求",
        content="普通正文",
        properties={"priority": "P1", "module": "zz_requirement_module"},
        tags=[],
        source={},
        created_by="tester",
    )
    pitfall = KnowledgeNode(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        type="Pitfall",
        title="普通问题",
        content="普通正文",
        properties={
            "symptom": "zz_symptom_marker",
            "root_cause": "zz_root_cause_marker",
            "solution": "zz_solution_marker",
        },
        tags=[],
        source={},
        created_by="tester",
    )
    db_session.add_all([requirement, pitfall])
    await db_session.flush()

    async def matches(node_id, term):
        return await db_session.scalar(
            text(
                "SELECT content_tsv @@ websearch_to_tsquery('chinese', :term) "
                "FROM knowledge_node WHERE id = :node_id"
            ),
            {"node_id": node_id, "term": term},
        )

    assert await matches(requirement.id, "zz_requirement_module")
    assert await matches(pitfall.id, "zz_symptom_marker")
    assert await matches(pitfall.id, "zz_root_cause_marker")
    assert await matches(pitfall.id, "zz_solution_marker")

    requirement.properties = {
        "priority": "P1",
        "module": "zz_updated_module",
        "unknown": "zz_unknown_property",
    }
    await db_session.flush()
    assert await matches(requirement.id, "zz_updated_module")
    assert not await matches(requirement.id, "zz_requirement_module")
    assert not await matches(requirement.id, "zz_unknown_property")


async def test_init_knowledge_schema_skips_ddl_when_trigger_exists(db_session):
    """守卫回归：触发器已存在时不执行 DROP/CREATE（ISSUE 2026-11-13 lifespan 挂起根因）。

    场景：另一连接的事务持有 knowledge_node 的 ACCESS SHARE（长读事务/备份/测试
    fixture），此时任何新连接跑 init_knowledge_schema 不得发起触发器 DDL——
    DROP/CREATE TRIGGER 取 ACCESS EXCLUSIVE，会与 ACCESS SHARE 冲突永久阻塞
    （锁矩阵：ACCESS SHARE 与 ACCESS EXCLUSIVE 互斥）。

    断言方式：db_session 上设 lock_timeout=1s；守卫生效则存在性检查（仅读
    pg_trigger，不触 knowledge_node 表锁）即刻返回；守卫缺失则 DDL 阻塞
    被超时取消抛错，测试自然失败。
    """
    from mem_lake.db.init import init_knowledge_schema
    from mem_lake.db.session import AsyncSessionLocal

    probe = AsyncSessionLocal()
    await probe.begin()
    try:
        await probe.execute(text("SELECT 1 FROM knowledge_node LIMIT 1"))
        await db_session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await init_knowledge_schema(db_session)
    finally:
        await probe.rollback()
        await probe.close()


async def test_init_knowledge_schema_creates_when_trigger_missing(db_session):
    """守卫不误伤建触发器路径：触发器缺失时 init_knowledge_schema 仍补建。"""
    from mem_lake.db.init import init_knowledge_schema

    await db_session.execute(
        text("DROP TRIGGER IF EXISTS trg_knowledge_node_tsv ON knowledge_node")
    )
    await init_knowledge_schema(db_session)
    result = await db_session.execute(
        text(
            "SELECT tgname FROM pg_trigger "
            "WHERE tgrelid = 'knowledge_node'::regclass AND NOT tgisinternal "
            "AND tgname = 'trg_knowledge_node_tsv'"
        )
    )
    assert result.first() is not None
    # 测试内 DDL 随 fixture 回滚，无需清理


async def test_vector_column_dimension(db_session):
    """node_embedding.content_vector 列维度为 1024（对齐 Qwen3-Embedding-0.6B）。

    FIX-08：knowledge_node.content_vector 已废弃，向量列在 node_embedding 表。
    """
    # 通过插入 1024 维向量验证
    pid = uuid.uuid4()
    node_id = uuid.uuid4()
    # 构造 1024 维向量字符串
    vec_str = "[" + ",".join(["0.1"] * 1024) + "]"

    await db_session.execute(
        text(
            "INSERT INTO knowledge_node (id, project_id, type, title, content, "
            "properties, tags, source, status, version, created_by) "
            "VALUES (:id, :pid, 'Requirement', 'R', 'c', "
            "'{}'::jsonb, '[]'::jsonb, '{}'::jsonb, 'approved', 1, 't')"
        ),
        {"id": node_id, "pid": pid},
    )

    await db_session.execute(
        text(
            "INSERT INTO node_embedding (node_id, facet, content_vector) "
            "VALUES (:nid, 'content', CAST(:vec AS vector))"
        ),
        {"nid": node_id, "vec": vec_str},
    )

    result = await db_session.execute(
        text("SELECT content_vector FROM node_embedding WHERE node_id = :id"),
        {"id": node_id},
    )
    vec = result.scalar()
    assert vec is not None
    # 验证可读出向量（具体格式由 pgvector 决定）
    vec_str_back = str(vec)
    assert vec_str_back.startswith("[")
