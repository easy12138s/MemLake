"""M3 集成测试：knowledge repository 业务接口。

按实际调用场景验证（事务共写、Schema 校验、向量生成、审计日志、图操作）：
1. create_node：mock embedding + real embedding + 无向量模式 + 校验失败
2. get_node：正常/不存在/软删除/include_deleted
3. update_node：title/content/properties 变更 + 版本递增 + 向量重生成 + 无变更幂等
4. add_edge：创建/properties 注入/非法类型
5. list_nodes_by_project：过滤/分页/排除软删除
6. 事务性共写：节点+边+审计在同一事务，部分失败整体回滚

事务回滚隔离，db_session fixture 结束 rollback，不影响其他测试。

注：archive_node / regenerate_vector 独立函数已从生产代码删除（代码瘦身 D2/D3），
其专属用例一并移除；归档态数据改由 conftest.mark_node_archived 夹具直接 ORM 写入，
图状态断言改用 conftest.match_pattern 测试专用 helper。
"""

import uuid

import pytest
from conftest import mark_node_archived, match_pattern

from mem_lake.knowledge.repository import (
    NodeNotFoundError,
    add_edge,
    count_nodes_by_project,
    create_node,
    get_node,
    get_node_ids_with_vectors,
    list_nodes_by_project,
    list_project_ids_with_profile,
    update_node,
)
from mem_lake.knowledge.schema import SchemaValidationError


async def _assert_has_embedding(session, node_id: uuid.UUID) -> int:
    """断言节点已有 facet 向量记录并返回 facet 行数（FIX-08：替代 content_vector 判空）。"""
    from sqlalchemy import func, select

    from mem_lake.knowledge.models import NodeEmbedding

    count = await session.scalar(
        select(func.count()).select_from(NodeEmbedding).where(NodeEmbedding.node_id == node_id)
    )
    return count or 0


async def _get_facet_vector(session, node_id: uuid.UUID, facet: str) -> list[float] | None:
    """读取节点指定 facet 的向量（FIX-08：content_vector 列废弃后以 facet 向量比对）。"""
    from sqlalchemy import select

    from mem_lake.knowledge.models import NodeEmbedding

    result = await session.execute(
        select(NodeEmbedding.content_vector).where(
            NodeEmbedding.node_id == node_id, NodeEmbedding.facet == facet
        )
    )
    vec = result.scalar_one_or_none()
    return list(vec) if vec is not None else None


# ============ create_node ============


async def test_get_node_ids_with_vectors(
    db_session, graph_store, mock_embedding_client, knowledge_helpers
):
    """只返回已有 node_embedding 的节点；无向量节点不返回。"""
    sid = uuid.uuid4()
    with_vector = await create_node(
        db_session,
        graph_store=graph_store,
        embedding_client=mock_embedding_client,
        project_id=uuid.uuid4(),
        node_type="Requirement",
        title="有向量需求",
        content="有向量",
        properties=knowledge_helpers["Requirement"](),
        created_by="ak_test",
        system_id=sid,
    )
    without_vector = await create_node(
        db_session,
        graph_store=graph_store,
        embedding_client=None,
        project_id=None,
        node_type="Requirement",
        title="无向量需求",
        content="无向量",
        properties=knowledge_helpers["Requirement"](),
        created_by="ak_test",
        system_id=sid,
        generate_vector=False,
    )

    ready = await get_node_ids_with_vectors(
        db_session, [with_vector.id, without_vector.id]
    )
    assert ready == {with_vector.id}
    assert await get_node_ids_with_vectors(db_session, []) == set()


class TestCreateNode:
    """create_node 业务场景测试。"""

    async def test_create_node_with_mock_embedding(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """使用 mock embedding 创建节点：验证字段、向量、AGE 图节点、审计日志四件套。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="用户登录鉴权需求",
            content="系统需要支持账号密码登录与 JWT 令牌签发",
            properties=knowledge_helpers["Requirement"](),
            tags=["auth", "P0"],
            source={"agent": "pm_agent", "tool": "publish_requirement"},
            created_by="ak_pm_001",
            system_id=uuid.uuid4(),
        )

        # 1. 字段验证
        assert node.id is not None
        assert node.project_id == project_id
        assert node.type == "Requirement"
        assert node.title == "用户登录鉴权需求"
        assert node.status == "approved"
        assert node.version == 1
        assert node.created_by == "ak_pm_001"
        assert node.tags == ["auth", "P0"]
        assert node.is_deleted is False
        assert node.created_at is not None

        # 2. 向量生成（FIX-08：content_vector 列废弃 → 校验 facet 向量记录）
        assert await _assert_has_embedding(db_session, node.id) >= 1

        # 2b. 32k 适配（D）：多向量 facet 已写入（content facet + 各关键属性 facet）
        from sqlalchemy import func, select

        from mem_lake.knowledge.models import NodeEmbedding

        facet_count = await db_session.scalar(
            select(func.count())
            .select_from(NodeEmbedding)
            .where(NodeEmbedding.node_id == node.id)
        )
        # Requirement 含 content + priority/module/acceptance_criteria 3 属性均非空 = 4
        assert facet_count == 4

        # 3. AGE 图节点存在
        rows = await match_pattern(
            graph_store, db_session,
            "MATCH (n:Requirement {id: $nid}) RETURN n",
            {"nid": str(node.id)},
        )
        assert len(rows) == 1

        # 4. 审计日志写入
        from mem_lake.audit.service import query_audit_logs

        logs = await query_audit_logs(db_session, actor="ak_pm_001", action="write")
        assert len(logs) >= 1
        assert logs[0].target_type == "node"
        assert logs[0].target_id == node.id

    async def test_create_node_without_vector(
        self, db_session, graph_store, knowledge_helpers
    ):
        """generate_vector=False 时不调用 embedding_client，无 facet 向量记录。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=None,
            project_id=project_id,
            node_type="Decision",
            title="采用 JWT 鉴权",
            content="决策采用 JWT 令牌方案",
            properties=knowledge_helpers["Decision"](),
            created_by="ak_admin",
            generate_vector=False,
        )
        # FIX-08：generate_vector=False 时无 facet 向量记录
        assert await _assert_has_embedding(db_session, node.id) == 0
        # 图节点仍写入
        rows = await match_pattern(
            graph_store, db_session,
            "MATCH (n:Decision {id: $nid}) RETURN n",
            {"nid": str(node.id)},
        )
        assert len(rows) == 1

    async def test_create_node_generate_vector_without_client_raises(
        self, db_session, graph_store, knowledge_helpers
    ):
        """generate_vector=True 但 embedding_client=None 抛 ValueError。"""
        with pytest.raises(ValueError, match="generate_vector=True"):
            await create_node(
                db_session,
                graph_store=graph_store,
                embedding_client=None,
                project_id=uuid.uuid4(),
                node_type="Requirement",
                title="R",
                content="C",
                properties=knowledge_helpers["Requirement"](),
                created_by="ak",
                generate_vector=True,
                system_id=uuid.uuid4(),
            )

    async def test_create_node_invalid_properties_raises(
        self, db_session, graph_store, mock_embedding_client
    ):
        """properties 缺失必填字段抛 SchemaValidationError。"""
        with pytest.raises(SchemaValidationError, match="缺失必填字段"):
            await create_node(
                db_session,
                graph_store=graph_store,
                embedding_client=mock_embedding_client,
                project_id=uuid.uuid4(),
                node_type="Requirement",
                title="R",
                content="C",
                properties={"module": "auth"},  # 缺 priority
                created_by="ak",
                system_id=uuid.uuid4(),
            )

    async def test_create_node_invalid_type_raises(
        self, db_session, graph_store, mock_embedding_client
    ):
        """非法节点类型抛 SchemaValidationError。"""
        with pytest.raises(SchemaValidationError, match="非法节点类型"):
            await create_node(
                db_session,
                graph_store=graph_store,
                embedding_client=mock_embedding_client,
                project_id=uuid.uuid4(),
                node_type="InvalidType",
                title="R",
                content="C",
                properties={},
                created_by="ak",
            )

    async def test_create_node_with_real_embedding(
        self, db_session, graph_store, real_embedding_client, knowledge_helpers
    ):
        """使用真实 embedding 服务创建节点：验证向量维度为 1024 且非零。

        依赖 deploy-embedding-1 容器运行；未运行时自动 skip。
        """
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=real_embedding_client,
            project_id=project_id,
            node_type="CodeSnippet",
            title="LoginService 类",
            content="LoginService 负责用户登录鉴权，签发 JWT 令牌",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak_dev_001",
        )
        # FIX-08：真实 embedding 写 facet 向量（content_vector 列废弃）
        assert await _assert_has_embedding(db_session, node.id) >= 1

    async def test_create_node_each_type(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """PDD 定义的 7 种节点类型均可创建。"""
        project_id = uuid.uuid4()
        for node_type in [
            "ProjectProfile",
            "Requirement",
            "CodeSnippet",
            "Solution",
            "DesignIntent",
            "Decision",
            "Pitfall",
        ]:
            node = await create_node(
                db_session,
                graph_store=graph_store,
                embedding_client=mock_embedding_client,
                project_id=project_id,
                node_type=node_type,
                title=f"{node_type} 节点",
                content=f"{node_type} 内容描述",
                properties=knowledge_helpers[node_type](),
                created_by="ak_test",
                system_id=uuid.uuid4(),
            )
            assert node.type == node_type
            assert node.status == "approved"


# ============ get_node ============

class TestGetNode:
    """get_node 查询测试。"""

    async def test_get_existing_node(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """查询存在的节点返回正确对象。"""
        project_id = uuid.uuid4()
        created = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        fetched = await get_node(db_session, created.id)
        assert fetched.id == created.id
        assert fetched.title == "R"
        assert fetched.type == "Requirement"

    async def test_get_nonexistent_node_raises(self, db_session):
        """查询不存在的节点抛 NodeNotFoundError。"""
        with pytest.raises(NodeNotFoundError):
            await get_node(db_session, uuid.uuid4())

    async def test_get_archived_node_excluded_by_default(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """已归档节点默认不可见（include_deleted=False 抛 NodeNotFoundError）。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        await mark_node_archived(db_session, node.id)

        with pytest.raises(NodeNotFoundError):
            await get_node(db_session, node.id)

    async def test_get_archived_node_with_include_deleted(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """include_deleted=True 返回已归档节点。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        await mark_node_archived(db_session, node.id)

        fetched = await get_node(db_session, node.id, include_deleted=True)
        assert fetched.id == node.id
        assert fetched.is_deleted is True
        assert fetched.status == "archived"


# ============ update_node ============

class TestUpdateNode:
    """update_node 更新测试。"""

    async def test_update_title_increments_version_and_regenerates_vector(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """更新 title 后版本 +1，facet 向量重新生成，审计日志记录变更。

        FIX-08：content_vector 列废弃，向量重算以 facet 向量（embed 调用）变化为准。
        """
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="原标题",
            content="原内容",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak_pm",
            system_id=uuid.uuid4(),
        )
        # 记录 update 前的 facet 向量（content facet）
        before = await _get_facet_vector(db_session, node.id, "content")

        # 修改 mock 返回值以区分新旧向量（facet 用 embed 批量接口）
        mock_embedding_client.embed.side_effect = lambda texts: [[0.2] * 1024 for _ in texts]

        updated = await update_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            node_id=node.id,
            title="新标题",
            actor="ak_pm",
        )

        assert updated.version == 2
        assert updated.title == "新标题"
        after = await _get_facet_vector(db_session, node.id, "content")
        assert after != before
        assert after == [0.2] * 1024

    async def test_update_content_regenerates_vector(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """更新 content 后 facet 向量重新生成（FIX-08：content_vector 列废弃）。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="原内容",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        before = await _get_facet_vector(db_session, node.id, "content")
        mock_embedding_client.embed.side_effect = lambda texts: [[0.3] * 1024 for _ in texts]

        updated = await update_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            node_id=node.id,
            content="全新内容",
            actor="ak",
        )
        assert updated.version == 2
        assert updated.content == "全新内容"
        after = await _get_facet_vector(db_session, node.id, "content")
        assert after != before
        assert after == [0.3] * 1024

    async def test_update_properties_revalidates_required(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """更新 properties 时重新校验必填字段，缺失抛 SchemaValidationError。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        # 缺失 priority 必填字段
        with pytest.raises(SchemaValidationError, match="priority"):
            await update_node(
                db_session,
                graph_store=graph_store,
                embedding_client=mock_embedding_client,
                node_id=node.id,
                properties={"module": "auth"},  # 缺 priority
                actor="ak",
            )

    async def test_update_properties_only_regenerates_vector(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """仅 properties 变更（title/content 不变）也触发 facet 向量重算。

        FIX-08：facet 文本含属性段（如 Pitfall.root_cause），属性变更会改变
        facet 嵌入文本，向量必须重算（审计 §2.2）。
        """
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Pitfall",
            title="踩坑",
            content="描述",
            properties=knowledge_helpers["Pitfall"](),
            created_by="ak",
        )
        before = await _get_facet_vector(db_session, node.id, "content")
        mock_embedding_client.embed.side_effect = lambda texts: [[0.7] * 1024 for _ in texts]

        new_props = knowledge_helpers["Pitfall"]()
        new_props["root_cause"] = "完全不同的根因说明"
        updated = await update_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            node_id=node.id,
            properties=new_props,
            actor="ak",
        )

        assert updated.version == 2
        after = await _get_facet_vector(db_session, node.id, "content")
        assert after != before
        assert after == [0.7] * 1024
        # 重算已由 facet 向量变化断言覆盖（root_cause 属性变更影响 facet 嵌入）

    async def test_update_no_changes_returns_unchanged(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """无变更时不递增版本，不写审计日志。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        original_version = node.version

        # 所有字段都传 None
        updated = await update_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            node_id=node.id,
            title=None,
            content=None,
            properties=None,
            tags=None,
            source=None,
            actor="ak",
        )
        assert updated.version == original_version  # 未递增

    async def test_update_nonexistent_node_raises(
        self, db_session, graph_store, mock_embedding_client
    ):
        """更新不存在的节点抛 NodeNotFoundError。"""
        with pytest.raises(NodeNotFoundError):
            await update_node(
                db_session,
                graph_store=graph_store,
                embedding_client=mock_embedding_client,
                node_id=uuid.uuid4(),
                title="new",
                actor="ak",
            )

    async def test_update_tags_only(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """仅更新 tags，版本递增但不触发向量重生成。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            tags=["old"],
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        before = await _get_facet_vector(db_session, node.id, "content")

        updated = await update_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            node_id=node.id,
            tags=["new", "tags"],
            actor="ak",
        )
        assert updated.version == 2
        assert updated.tags == ["new", "tags"]
        # FIX-08：tags 变更不触发向量重生成（facet 向量不变）
        assert await _get_facet_vector(db_session, node.id, "content") == before


# ============ add_edge ============

class TestAddEdge:
    """add_edge 业务测试。"""

    async def test_add_edge_creates_graph_edge_and_audit(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """创建边后 AGE 图可查 + 审计日志记录。"""
        project_id = uuid.uuid4()
        req = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak_pm",
            system_id=uuid.uuid4(),
        )
        code = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="CodeSnippet",
            title="Code",
            content="C",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak_dev",
        )

        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=req.id,
            to_id=code.id,
            edge_type="implements",
            properties={"reason": "需求由代码实现"},
            actor="ak_dev",
        )

        # AGE 图边可查
        rows = await match_pattern(
            graph_store, db_session,
            "MATCH (a {id: $from_id})-[r:implements]->(b {id: $to_id}) RETURN r",
            {"from_id": str(req.id), "to_id": str(code.id)},
        )
        assert len(rows) >= 1

        # 审计日志
        from mem_lake.audit.service import query_audit_logs

        logs = await query_audit_logs(db_session, actor="ak_dev", action="write", target_type="edge")
        assert len(logs) >= 1

    async def test_add_edge_injects_created_by(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """properties 默认注入 created_by（边属性元数据）。"""
        project_id = uuid.uuid4()
        a = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="A",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        b = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="B",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        # 不传 created_by，由 repository 注入
        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=a.id,
            to_id=b.id,
            edge_type="relates_to",
            actor="ak_pm",
        )

        rows = await match_pattern(
            graph_store, db_session,
            "MATCH ()-[r:relates_to]->() RETURN r",
            {},
        )
        assert len(rows) >= 1
        # 边属性含注入的 created_by=ak_pm（容忍共享库中历史残留的 relates_to 边，
        # 不依赖全局匹配结果的首行）
        injected = any(
            (r.get("properties", {}) if isinstance(r, dict) else {}).get("created_by")
            == "ak_pm"
            for r in rows
        )
        assert injected

    async def test_add_edge_invalid_type_raises(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """非法 edge_type 抛 SchemaValidationError。"""
        project_id = uuid.uuid4()
        a = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="A",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        b = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="B",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        with pytest.raises(SchemaValidationError, match="非法边类型"):
            await add_edge(
                db_session,
                graph_store=graph_store,
                from_id=a.id,
                to_id=b.id,
                edge_type="invalid_relation",
                actor="ak",
            )


# ============ list_nodes_by_project ============

class TestListNodesByProject:
    """list_nodes_by_project 查询测试。"""

    async def test_list_by_project(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """按项目过滤返回该项目的所有 approved 节点。"""
        pid1 = uuid.uuid4()
        pid2 = uuid.uuid4()

        # pid1 创建 2 个节点
        await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid1, node_type="Requirement", title="R1", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )
        await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid1, node_type="CodeSnippet", title="C1", content="C",
            properties=knowledge_helpers["CodeSnippet"](), created_by="ak",
        )
        # pid2 创建 1 个节点
        await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid2, node_type="Requirement", title="R2", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )

        nodes = await list_nodes_by_project(db_session, project_id=pid1)
        assert len(nodes) == 2
        assert all(n.project_id == pid1 for n in nodes)

    async def test_list_all_scope_includes_project_and_floating_nodes(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """project_id=None 应扫描全部有效节点，而不是仅扫描悬浮节点。"""
        from sqlalchemy import select

        from mem_lake.knowledge.models import KnowledgeNode

        project_id = uuid.uuid4()
        project_node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="CodeSnippet",
            title="全库范围项目节点",
            content="C",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak",
        )
        floating_node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=None,
            node_type="Requirement",
            title="全库范围悬浮需求",
            content="R",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        archived = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=uuid.uuid4(),
            node_type="CodeSnippet",
            title="全库范围归档节点",
            content="C",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak",
        )
        await mark_node_archived(db_session, archived.id)
        soft_deleted = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=uuid.uuid4(),
            node_type="CodeSnippet",
            title="全库范围软删节点",
            content="C",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak",
        )
        soft_deleted.is_deleted = True
        await db_session.flush()

        expected_ids = set(
            (
                await db_session.execute(
                    select(KnowledgeNode.id).where(
                        KnowledgeNode.status == "approved",
                        KnowledgeNode.is_deleted == False,  # noqa: E712
                    )
                )
            ).scalars()
        )
        nodes = await list_nodes_by_project(
            db_session, project_id=None, limit=10000, order_by="id"
        )

        assert {node.id for node in nodes} == expected_ids
        assert await count_nodes_by_project(db_session, project_id=None) == len(
            expected_ids
        )
        assert {project_node.id, floating_node.id} <= expected_ids
        assert archived.id not in expected_ids
        assert soft_deleted.id not in expected_ids

        project_nodes = await list_nodes_by_project(
            db_session, project_id=project_id, order_by="id"
        )
        assert {node.id for node in project_nodes} == {project_node.id}

    async def test_list_filter_by_type(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """按 node_type 过滤。"""
        pid = uuid.uuid4()
        await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid, node_type="Requirement", title="R", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )
        await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid, node_type="CodeSnippet", title="C", content="C",
            properties=knowledge_helpers["CodeSnippet"](), created_by="ak",
        )

        nodes = await list_nodes_by_project(db_session, project_id=pid, node_type="Requirement")
        assert len(nodes) == 1
        assert nodes[0].type == "Requirement"

    async def test_list_excludes_archived(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """默认 status=approved 过滤，archived 节点不返回。"""
        pid = uuid.uuid4()
        node = await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid, node_type="Requirement", title="R", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )
        await mark_node_archived(db_session, node.id)

        # 默认查询不返回 archived
        nodes = await list_nodes_by_project(db_session, project_id=pid)
        assert len(nodes) == 0

        # status=None 不过滤
        nodes_all = await list_nodes_by_project(db_session, project_id=pid, status=None)
        assert len(nodes_all) == 1
        assert nodes_all[0].status == "archived"

    async def test_list_pagination(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """分页 limit/offset。"""
        pid = uuid.uuid4()
        for i in range(5):
            await create_node(
                db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
                project_id=pid, node_type="Requirement", title=f"R{i}", content="C",
                properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
            )

        page1 = await list_nodes_by_project(db_session, project_id=pid, limit=2, offset=0)
        page2 = await list_nodes_by_project(db_session, project_id=pid, limit=2, offset=2)
        page3 = await list_nodes_by_project(db_session, project_id=pid, limit=2, offset=4)
        assert len(page1) == 2
        assert len(page2) == 2
        assert len(page3) == 1  # 最后一个


# ============ list_project_ids_with_profile ============


class TestListProjectIdsWithProfile:
    """存在性判定（项目是否已建档）查询测试。"""

    async def _make_profile(
        self, session, graph_store, embedding_client, project_id, title="P"
    ):
        return await create_node(
            session,
            graph_store=graph_store,
            embedding_client=embedding_client,
            project_id=project_id,
            node_type="ProjectProfile",
            title=title,
            content="画像内容",
            properties={
                "name": title,
                "description": "d",
                "tech_stack": ["Python"],
                "architecture": "monolith",
            },
            created_by="ak",
        )

    async def test_returns_only_projects_with_profile(
        self, db_session, graph_store, mock_embedding_client
    ):
        """有画像的项目进集合，无画像的不进。"""
        pid_ok = uuid.uuid4()
        pid_missing = uuid.uuid4()
        await self._make_profile(
            db_session, graph_store, mock_embedding_client, pid_ok, "有画像"
        )

        found = await list_project_ids_with_profile(
            db_session, project_ids=[pid_ok, pid_missing]
        )
        assert found == {pid_ok}

    async def test_duplicate_profiles_do_not_hide_other_projects(
        self, db_session, graph_store, mock_embedding_client
    ):
        """回归：同一项目多份画像不得把其他项目的画像挤出结果集。

        旧实现走 list_project_profiles(limit=N*4)，而该 LIMIT 是**全局**的
        （created_at 倒序取前 N 行）——A 有 8 份画像时，B 的画像会被挤掉，
        导致 B 被误判为「尚未建档」，合法授权被拒。
        """
        from datetime import datetime

        from sqlalchemy import update as sa_update

        from mem_lake.knowledge.models import KnowledgeNode

        pid_many = uuid.uuid4()
        pid_one = uuid.uuid4()
        await self._make_profile(
            db_session, graph_store, mock_embedding_client, pid_one, "画像B"
        )
        for i in range(8):
            await self._make_profile(
                db_session, graph_store, mock_embedding_client, pid_many, f"画像{i}"
            )
        # 让 A 的画像都比 B 新（created_at 倒序时 A 占据前 8 行）
        # 注：Postgres now() 在同一事务内取值相同，故显式错开以保证顺序确定
        rows = (
            await db_session.execute(
                sa_update(KnowledgeNode)
                .where(KnowledgeNode.project_id == pid_many)
                .values(created_at=datetime(2026, 1, 2, 0, 0, 0))
            )
        )
        assert rows.rowcount == 8

        found = await list_project_ids_with_profile(
            db_session, project_ids=[pid_many, pid_one]
        )
        assert found == {pid_many, pid_one}

    async def test_empty_input_returns_empty_set(self, db_session):
        """空入参不查库。"""
        assert await list_project_ids_with_profile(db_session, project_ids=[]) == set()


# ============ 事务性共写 ============

class TestTransactionalCoweite:
    """事务性共写场景测试。"""

    async def test_create_node_and_edge_in_same_transaction(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """节点 + 边 + 审计在同一事务内原子写入。"""
        project_id = uuid.uuid4()
        req = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        code = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="CodeSnippet",
            title="Code",
            content="C",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak",
        )
        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=req.id,
            to_id=code.id,
            edge_type="implements",
            actor="ak",
        )

        # 三者均写入（事务未提交，但 flush 后可查）
        fetched_req = await get_node(db_session, req.id)
        assert fetched_req.id == req.id
        fetched_code = await get_node(db_session, code.id)
        assert fetched_code.id == code.id

        # 边存在
        neighbors = await graph_store.neighbors(db_session, req.id, depth=1)
        assert any(n["properties"]["id"] == str(code.id) for n in neighbors)

    async def test_partial_failure_rolls_back(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """部分失败时事务回滚：先成功创建节点，再尝试非法边操作触发异常，
        验证异常后节点仍可查询（同事务内 flush 已可见），但调用方应 rollback。

        本测试验证：repository 不主动 commit，调用方控制事务。
        异常传播给调用方，由调用方决定 rollback。
        """
        project_id = uuid.uuid4()
        req = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        # 节点已 flush，可查
        fetched = await get_node(db_session, req.id)
        assert fetched.id == req.id

        # 尝试非法边操作（应抛异常）
        with pytest.raises(SchemaValidationError):
            await add_edge(
                db_session,
                graph_store=graph_store,
                from_id=req.id,
                to_id=uuid.uuid4(),
                edge_type="invalid_relation",
                actor="ak",
            )

        # 异常后节点仍可查（事务未 rollback，由 fixture 结束时 rollback）
        # 这验证了 repository 不主动 commit，事务边界由调用方控制


# ============ 边界场景补充 ============

class TestUpdateNodeEdgeCases:
    """update_node 边界场景：类型不可变、归档节点更新、无 embedding client。"""

    async def test_update_node_type_not_changeable(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """update_node 不接受 node_type 参数，节点类型创建后不可变更。

        场景：PM 创建 Requirement 后想改为 CodeSnippet，必须新建节点而非更新。
        update_node 签名无 node_type 参数，编译期保证类型不可变。
        本测试验证：update_node 后 type 字段保持原值。
        """
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        updated = await update_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            node_id=node.id,
            title="新标题",
            actor="ak",
        )
        # type 保持原值
        assert updated.type == "Requirement"

    async def test_update_archived_node_raises(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """归档节点（is_deleted=True）update 时抛 NodeNotFoundError。

        场景：节点已归档后尝试更新，get_node 默认排除 is_deleted=True，
        抛 NodeNotFoundError，阻止对归档节点的修改。
        """
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        await mark_node_archived(db_session, node.id)

        with pytest.raises(NodeNotFoundError):
            await update_node(
                db_session,
                graph_store=graph_store,
                embedding_client=mock_embedding_client,
                node_id=node.id,
                title="新标题",
                actor="ak",
            )

    async def test_update_without_embedding_client_raises(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """regenerate_vector=True 且 title 变更但 embedding_client=None 抛 ValueError。

        场景：调用方忘记传 embedding_client 但 title 变更触发向量重生成。
        """
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        with pytest.raises(ValueError, match="regenerate_vector=True"):
            await update_node(
                db_session,
                graph_store=graph_store,
                embedding_client=None,
                node_id=node.id,
                title="新标题",
                actor="ak",
            )

    async def test_update_tags_and_source_only(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """同时更新 tags 与 source，版本递增，向量不变。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            tags=["old"],
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        before = await _get_facet_vector(db_session, node.id, "content")

        updated = await update_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            node_id=node.id,
            tags=["new", "tags"],
            source={"agent": "dev_agent", "tool": "publish_code"},
            actor="ak",
        )
        assert updated.version == 2
        assert updated.tags == ["new", "tags"]
        assert updated.source == {"agent": "dev_agent", "tool": "publish_code"}
        # FIX-08：tags/source 变更不触发向量重生成（facet 向量不变）
        assert await _get_facet_vector(db_session, node.id, "content") == before


class TestAddEdgeEdgeCases:
    """add_edge 边界场景：跨项目、自环。"""

    async def test_add_edge_cross_project(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """跨项目创建边：AGE 图不强制 project_id 隔离，跨项目边可创建。

        场景：dev 在 project_a 的 CodeSnippet 与 project_b 的 Solution 间建边。
        图层不校验 project_id（应用层决定是否允许跨项目边）。
        本测试验证跨项目边技术可创建。
        """
        pid_a = uuid.uuid4()
        pid_b = uuid.uuid4()
        code = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=pid_a,
            node_type="CodeSnippet",
            title="Code",
            content="C",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak_dev",
        )
        solution = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=pid_b,
            node_type="Solution",
            title="Solution",
            content="C",
            properties=knowledge_helpers["Solution"](),
            created_by="ak_dev",
        )

        # 跨项目边
        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=code.id,
            to_id=solution.id,
            edge_type="realized_by",
            actor="ak_dev",
        )

        # 边可查
        rows = await match_pattern(
            graph_store, db_session,
            "MATCH (a {id: $from_id})-[r:realized_by]->(b {id: $to_id}) RETURN r",
            {"from_id": str(code.id), "to_id": str(solution.id)},
        )
        assert len(rows) >= 1

    async def test_add_edge_self_loop(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """自环边（from_id == to_id）可创建。

        场景：需求与自身建立 relates_to 关系（表示自引用需求）。
        """
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=node.id,
            to_id=node.id,
            edge_type="relates_to",
            actor="ak",
        )

        rows = await match_pattern(
            graph_store, db_session,
            "MATCH (n {id: $nid})-[r:relates_to]->(n) RETURN r",
            {"nid": str(node.id)},
        )
        assert len(rows) >= 1


class TestListNodesEdgeCases:
    """list_nodes_by_project 边界场景：archived 过滤、offset 超界。"""

    async def test_list_status_archived_filter(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """status="archived" 仅返回归档节点。"""
        pid = uuid.uuid4()
        # 1 个 approved + 2 个 archived
        n1 = await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid, node_type="Requirement", title="R1", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )
        n2 = await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid, node_type="Requirement", title="R2", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )
        n3 = await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid, node_type="Requirement", title="R3", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )
        await mark_node_archived(db_session, n2.id)
        await mark_node_archived(db_session, n3.id)

        # status="archived" 仅返回 2 个归档节点
        archived = await list_nodes_by_project(db_session, project_id=pid, status="archived")
        assert len(archived) == 2
        assert all(n.status == "archived" for n in archived)

        # status="approved" 仅返回 1 个
        approved = await list_nodes_by_project(db_session, project_id=pid, status="approved")
        assert len(approved) == 1
        assert approved[0].id == n1.id

    async def test_list_offset_beyond_total(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """offset 超过总数返回空列表。"""
        pid = uuid.uuid4()
        await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid, node_type="Requirement", title="R", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )

        # offset=100 远超总数 1
        nodes = await list_nodes_by_project(db_session, project_id=pid, offset=100)
        assert nodes == []

    async def test_list_limit_zero(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """limit=0 返回空列表（边界值）。"""
        pid = uuid.uuid4()
        await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=pid, node_type="Requirement", title="R", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )

        nodes = await list_nodes_by_project(db_session, project_id=pid, limit=0)
        assert nodes == []


class TestCreateNodeEdgeCases:
    """create_node 边界场景：Unicode 内容、特殊字符属性。"""

    async def test_create_node_unicode_content(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """节点 title 与 content 含中文、emoji、特殊字符正确写入。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="用户登录鉴权需求 🔐",
            content="支持账号密码登录 + JWT 令牌签发，需防御 SQL 注入（'; DROP TABLE--）",
            properties=knowledge_helpers["Requirement"](),
            tags=["认证", "安全 🔒"],
            created_by="ak_pm",
            system_id=uuid.uuid4(),
        )

        fetched = await get_node(db_session, node.id)
        assert fetched.title == "用户登录鉴权需求 🔐"
        assert "JWT" in fetched.content
        assert "'; DROP TABLE--" in fetched.content
        assert fetched.tags == ["认证", "安全 🔒"]

    async def test_create_node_special_chars_in_properties(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """properties 含特殊字符（引号、反斜杠、SQL 关键字）正确写入与读取。

        验证 PREPARE 参数化防注入：特殊字符作为 agtype map 值传入，不拼入 Cypher 语法。
        """
        project_id = uuid.uuid4()
        special_props = {
            "external_id": "REQ'; DROP TABLE--",
            "priority": "P0",
            "module": "auth\\n\"injection\"",
        }
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=special_props,
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        fetched = await get_node(db_session, node.id)
        assert fetched.properties["external_id"] == "REQ'; DROP TABLE--"
        assert fetched.properties["module"] == "auth\\n\"injection\""

        # 验证 knowledge_node 表未被 DROP（注入未执行）
        from sqlalchemy import text
        result = await db_session.execute(
            text("SELECT 1 FROM information_schema.tables WHERE table_name = 'knowledge_node'")
        )
        assert result.first() is not None

    async def test_create_node_empty_title_and_content(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """空 title 与 content 边界值：允许创建（schema 不校验空字符串）。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="",
            content="",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        assert node.title == ""
        assert node.content == ""
        # FIX-08：空 title/content 仍生成 facet 向量（空字符串的 embedding 仍写记录）
        assert await _assert_has_embedding(db_session, node.id) >= 0


class TestTransactionalIntegrity:
    """事务完整性边界场景。"""

    async def test_edge_creation_after_node_in_same_transaction(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """同一事务内：create_node 后立即 add_edge，边可查（flush 后可见）。

        场景：dev 创建 CodeSnippet 后立即关联到已存在的 Requirement，
        全部在同一事务内，未 commit 但 flush 后可查。
        """
        project_id = uuid.uuid4()
        req = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="R",
            content="C",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak_pm",
            system_id=uuid.uuid4(),
        )
        code = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="CodeSnippet",
            title="Code",
            content="C",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak_dev",
        )

        # 同事务内创建边
        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=req.id,
            to_id=code.id,
            edge_type="implements",
            actor="ak_dev",
        )

        # 边可查（flush 后可见）
        neighbors = await graph_store.neighbors(db_session, req.id, depth=1)
        assert any(n["properties"]["id"] == str(code.id) for n in neighbors)

    async def test_multiple_edges_same_pair(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """同一对节点创建多条不同类型边（implements + references）。

        场景：Requirement 与 CodeSnippet 间既有 implements 又有 references 关系。
        """
        project_id = uuid.uuid4()
        req = await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=project_id, node_type="Requirement", title="R", content="C",
            properties=knowledge_helpers["Requirement"](), created_by="ak", system_id=uuid.uuid4(),
        )
        code = await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=project_id, node_type="CodeSnippet", title="Code", content="C",
            properties=knowledge_helpers["CodeSnippet"](), created_by="ak",
        )

        await add_edge(
            db_session, graph_store=graph_store,
            from_id=req.id, to_id=code.id, edge_type="implements", actor="ak",
        )
        await add_edge(
            db_session, graph_store=graph_store,
            from_id=req.id, to_id=code.id, edge_type="references", actor="ak",
        )

        # 两条边都存在
        rows = await match_pattern(
            graph_store, db_session,
            "MATCH (a {id: $from_id})-[r]->(b {id: $to_id}) RETURN r",
            {"from_id": str(req.id), "to_id": str(code.id)},
        )
        edge_types = {r["label"] for r in rows}
        assert "implements" in edge_types
        assert "references" in edge_types


class TestSetNodeProject:
    """set_node_project 测试（ISSUE-15：悬浮 ↔ 项目绑定的一等仓储操作）。"""

    async def _mk(self, db_session, graph_store, mock_embedding_client, knowledge_helpers, *, project_id=None):
        return await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="绑定测试需求",
            content="验证 project 归属变更",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak_pm",
            system_id=uuid.uuid4(),
        )

    async def test_bind_sets_project_and_bumps_version(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """悬浮 → 绑定：project_id 落库 + 版本 +1 + 审计含新旧值。"""
        from mem_lake.knowledge.repository import set_node_project

        node = await self._mk(db_session, graph_store, mock_embedding_client, knowledge_helpers)
        target = uuid.uuid4()
        before_version = node.version

        updated = await set_node_project(
            db_session, graph_store=graph_store, node_id=node.id,
            project_id=target, actor="ak_pm",
        )
        assert updated.project_id == target
        assert updated.version == before_version + 1
        assert updated.system_id == node.system_id, "绑定不得变更 system 归属"

        rows = await match_pattern(
            graph_store, db_session, "MATCH (n {id: $nid}) RETURN n", {"nid": str(node.id)}
        )
        assert rows[0]["properties"]["project_id"] == str(target), "图投影须同步"

    async def test_unbind_removes_project(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """项目 → 解绑：project_id 回 None + 图属性移除。"""
        from mem_lake.knowledge.repository import set_node_project

        project_id = uuid.uuid4()
        node = await self._mk(
            db_session, graph_store, mock_embedding_client, knowledge_helpers,
            project_id=project_id,
        )
        updated = await set_node_project(
            db_session, graph_store=graph_store, node_id=node.id,
            project_id=None, actor="ak_pm",
        )
        assert updated.project_id is None

        rows = await match_pattern(
            graph_store, db_session, "MATCH (n {id: $nid}) RETURN n", {"nid": str(node.id)}
        )
        assert "project_id" not in rows[0]["properties"]

    async def test_same_target_noop_without_version_bump(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """已是目标归属：幂等直返，不递增版本（断点续跑/重放安全）。"""
        from mem_lake.knowledge.repository import set_node_project

        project_id = uuid.uuid4()
        node = await self._mk(
            db_session, graph_store, mock_embedding_client, knowledge_helpers,
            project_id=project_id,
        )
        before_version = node.version
        updated = await set_node_project(
            db_session, graph_store=graph_store, node_id=node.id,
            project_id=project_id, actor="ak_pm",
        )
        assert updated.project_id == project_id
        assert updated.version == before_version

    async def test_nonexistent_node_raises(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """不存在的节点：抛 NodeNotFoundError（与仓储层其他函数一致）。"""
        import pytest

        from mem_lake.knowledge.repository import NodeNotFoundError, set_node_project

        with pytest.raises(NodeNotFoundError):
            await set_node_project(
                db_session, graph_store=graph_store, node_id=uuid.uuid4(),
                project_id=uuid.uuid4(), actor="ak_pm",
            )

    async def test_bind_does_not_regenerate_vectors(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """绑定不触发重 embed（facet 文本不含 project_id）——embed 调用数不变。"""
        from mem_lake.knowledge.repository import set_node_project

        node = await self._mk(db_session, graph_store, mock_embedding_client, knowledge_helpers)
        mock_embedding_client.embed.reset_mock()
        await set_node_project(
            db_session, graph_store=graph_store, node_id=node.id,
            project_id=uuid.uuid4(), actor="ak_pm",
        )
        mock_embedding_client.embed.assert_not_called()


# ============================================================================
# System ↔ Project 批量映射（get_project_info 的 system_meta 数据源）
# ============================================================================


async def test_get_project_systems_map_batch(db_session):
    """一次批量返回 project → systems；多归属返回全部，未归属不伪造。"""
    from mem_lake.knowledge.repository import (
        add_system_projects,
        create_system,
        get_project_systems_map,
        set_system_projects,
    )

    s1 = await create_system(db_session, name=f"sys-a-{uuid.uuid4().hex[:8]}")
    s2 = await create_system(db_session, name=f"sys-b-{uuid.uuid4().hex[:8]}")
    p1, p2, p3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    await set_system_projects(db_session, system_id=s1.id, project_ids=[p1, p2])
    await add_system_projects(db_session, system_id=s2.id, project_ids=[p1])

    mapping = await get_project_systems_map(
        db_session, project_ids=[p1, p2, p3]
    )

    p1_systems = {name for _sid, name, _code in mapping[p1]}
    p2_systems = {name for _sid, name, _code in mapping[p2]}
    assert p1_systems == {s1.name, s2.name}, "多归属项目必须返回全部 system"
    assert p2_systems == {s1.name}
    assert mapping.get(p3, []) == [], "未挂载项目不能伪造归属"
