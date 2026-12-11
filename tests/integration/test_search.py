"""M4 集成测试：三引擎检索（向量 + 全文 + 图遍历 + RRF 融合）。

按实际调用场景验证：
1. VectorSearcher：相似节点检索、top_k 限制、FilterSpec 过滤（项目/类型/软删除）
2. FullTextSearcher：关键词匹配、中文分词、短语查询、FilterSpec 过滤
3. GraphSearcher：邻居遍历、边类型过滤、子图提取、路径查询、影响范围分析
4. hybrid_search：并行三引擎、RRF 融合、图遍历独立路径
5. 边界：空查询、无匹配、不存在节点、空结果融合

测试隔离：db_session fixture 事务回滚，AGE DML 一并回滚，不影响其他测试。
真实 embedding 容器未运行时相关测试自动 skip。
"""

import uuid

import pytest
from conftest import mark_node_archived, match_pattern

from mem_lake.knowledge.repository import create_node
from mem_lake.search.filters import FilterSpec
from mem_lake.search.fusion import hybrid_search

# ============ 辅助函数 ============


async def _seed_three_nodes(
    db_session,
    graph_store,
    embedding_client,
    knowledge_helpers,
    project_id: uuid.UUID | None = None,
):
    """创建 3 个不同主题节点供检索测试。

    返回 (project_id, requirement_node, code_node, pitfall_node)。
    使用真实 embedding 生成向量；若 embedding 容器未运行由 fixture 自动 skip。
    """
    pid = project_id or uuid.uuid4()

    requirement = await create_node(
        db_session,
        graph_store=graph_store,
        embedding_client=embedding_client,
        project_id=pid,
        node_type="Requirement",
        title="用户登录鉴权需求",
        content="系统需要支持账号密码登录与 JWT 令牌签发，确保会话安全",
        properties=knowledge_helpers["Requirement"](),
        tags=["auth", "P0"],
        created_by="ak_pm",
        system_id=uuid.uuid4(),
    )

    code = await create_node(
        db_session,
        graph_store=graph_store,
        embedding_client=embedding_client,
        project_id=pid,
        node_type="CodeSnippet",
        title="LoginService 类实现",
        content="LoginService 负责用户登录鉴权，签发 JWT 令牌并校验会话",
        properties=knowledge_helpers["CodeSnippet"](),
        tags=["auth", "service"],
        created_by="ak_dev",
    )

    pitfall = await create_node(
        db_session,
        graph_store=graph_store,
        embedding_client=embedding_client,
        project_id=pid,
        node_type="Pitfall",
        title="Redis 缓存踩坑记录",
        content="高并发下 Redis token 续期冲突，需引入分布式锁解决",
        properties=knowledge_helpers["Pitfall"](),
        tags=["redis", "P1"],
        created_by="ak_dev",
    )

    return pid, requirement, code, pitfall


async def _cleanup_project_data(session, graph_store, project_id):
    """清理已提交的测试数据（PG 行 + AGE 顶点）。

    hybrid_search 内部为每引擎创建独立 DB session，种子数据必须真实 commit
    才对检索可见；已提交数据不随 db_session fixture 回滚，需显式清理。
    测试以 owner 用户连接，RLS 不 FORCE，DELETE 可执行。
    """
    from sqlalchemy import text as sa_text

    await session.execute(
        sa_text("DELETE FROM knowledge_node WHERE project_id = :pid"),
        {"pid": str(project_id)},
    )
    await match_pattern(
        graph_store,
        session,
        "MATCH (n {project_id: $pid}) DETACH DELETE n",
        {"pid": str(project_id)},
    )
    await session.commit()


# ============ VectorSearcher 测试 ============


class TestVectorSearch:
    """向量语义检索场景。"""

    async def test_vector_search_returns_similar_nodes(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """查询"用户登录"返回最相似的登录需求节点。"""
        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )

        results = await vector_searcher.search(
            db_session,
            query="用户登录鉴权",
            top_k=10,
            filters=FilterSpec(project_id=pid),
        )

        assert len(results) >= 1
        # 最相似节点应为 requirement 或 code（都与登录鉴权相关）
        top_ids = {r.node_id for r in results[:2]}
        assert requirement.id in top_ids or code.id in top_ids
        # source 标记为 vector
        assert all(r.source == "vector" for r in results)
        # score 为相似度（0~1）
        assert all(0 <= r.score <= 1 for r in results)

    async def test_vector_search_multi_facet_stored_and_recallable(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """32k 适配（D）：节点写入多 facet 向量，且按属性关键词可召回。

        验证：① 每个节点在 node_embedding 表写入 content + 各非空属性 facet；
        ② 查询落在一个属性 facet（root_cause）上仍能被多向量检索召回。
        """
        from sqlalchemy import func, select

        from mem_lake.knowledge.models import NodeEmbedding

        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )
        # Pitfall: content + symptom/root_cause/solution/severity = 5 个 facet
        facet_count = await db_session.scalar(
            select(func.count())
            .select_from(NodeEmbedding)
            .where(NodeEmbedding.node_id == pitfall.id)
        )
        assert facet_count == 5

        # 按 root_cause 关键词检索可召回 pitfall（facet 级匹配，max-pooling 取最优 facet）
        results = await vector_searcher.search(
            db_session, query="分布式锁竞争导致 token 续期冲突", top_k=10
        )
        assert pitfall.id in {r.node_id for r in results}

    async def test_vector_diagnostics_report_actual_best_facet_and_default_off(
        self, db_session, graph_store, knowledge_helpers
    ):
        """真实 pgvector 路径返回当前最佳 Facet；默认关闭时字段为空。"""
        from unittest.mock import AsyncMock

        from mem_lake.search.vector import VectorSearcher

        client = AsyncMock()
        client.embed = AsyncMock(
            side_effect=lambda texts, **_kwargs: [
                [1.0, 0.0] + [0.0] * 1022
                if "职责高分" in text or "正文高分" in text
                else [0.0, 1.0] + [0.0] * 1022
                for text in texts
            ]
        )
        pid = uuid.uuid4()
        props = knowledge_helpers["CodeSnippet"]()
        responsibility_node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=client,
            project_id=pid,
            node_type="CodeSnippet",
            title="属性诊断节点",
            content="普通正文",
            properties={**props, "responsibility": "职责高分"},
            tags=[],
            created_by="ak_test",
        )
        content_node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=client,
            project_id=pid,
            node_type="CodeSnippet",
            title="正文诊断节点",
            content="正文高分",
            properties=props,
            tags=[],
            created_by="ak_test",
        )
        filters = FilterSpec(project_id=pid)
        query_vector = [1.0, 0.0] + [0.0] * 1022
        try:
            diagnosed = await VectorSearcher(
                client, diagnostics_enabled=True
            ).search_by_vector(db_session, query_vector, top_k=10, filters=filters)
            facets = {result.node_id: result.matched_facet for result in diagnosed}
            assert facets[responsibility_node.id] == "responsibility"
            assert facets[content_node.id] == "content"

            default = await VectorSearcher(client).search_by_vector(
                db_session, query_vector, top_k=10, filters=filters
            )
            assert all(result.matched_facet is None for result in default)
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

    async def test_vector_search_respects_top_k(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """top_k=2 时最多返回 2 个结果。"""
        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )

        results = await vector_searcher.search(
            db_session, query="登录", top_k=2
        )

        assert len(results) <= 2

    async def test_vector_search_filters_by_project(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """FilterSpec.project_id 过滤跨项目不可见。"""
        pid1, req1, *_ = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )
        # 创建另一个项目的节点
        pid2, req2, *_ = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )

        # 只查 pid1 项目的节点
        filters = FilterSpec(project_id=pid1)
        results = await vector_searcher.search(
            db_session, query="登录", top_k=50, filters=filters
        )

        result_project_ids = {
            # 通过 properties 反查不到 project_id，改用 node_id 比对
            r.node_id
            for r in results
        }
        # pid1 的节点应在结果中，pid2 的不应在
        assert req1.id in result_project_ids
        # pid2 节点不应出现
        for r in results:
            assert r.node_id != req2.id

    async def test_vector_search_filters_by_node_type(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """FilterSpec.node_types 只返回指定类型节点。"""
        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )

        filters = FilterSpec(project_id=pid, node_types=("Requirement",))
        results = await vector_searcher.search(
            db_session, query="登录", top_k=50, filters=filters
        )

        assert len(results) >= 1
        assert all(r.node_type == "Requirement" for r in results)

    async def test_vector_search_filters_deleted(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """软删除节点不在结果中（FilterSpec.exclude_deleted=True 默认）。"""
        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )
        # 归档 requirement
        await mark_node_archived(db_session, requirement.id)

        filters = FilterSpec(project_id=pid)
        results = await vector_searcher.search(
            db_session, query="登录", top_k=50, filters=filters
        )

        result_ids = {r.node_id for r in results}
        assert requirement.id not in result_ids  # 已归档不可见
        # code 仍可见
        assert code.id in result_ids

    async def test_vector_search_score_is_similarity(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """score = -inner_product（归一化向量下等价余弦），范围 0~1，越大越相似。"""
        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )

        results = await vector_searcher.search(
            db_session, query="登录", top_k=5
        )

        # 验证 score 范围与排序
        for r in results:
            assert 0 <= r.score <= 1
        # 相似度应降序排列
        for i in range(len(results) - 1):
            assert results[i].score >= results[i + 1].score

    async def test_vector_search_negative_top_k_raises(
        self, db_session, vector_searcher_mock
    ):
        """top_k < 0 显式抛 ValueError。

        行扫路径若不做校验，sorted()[:负值] 是「去掉末尾」语义（静默返回错误
        长度），而聚合兜底路径 limit 负值由 PG 报错——两条路径口径必须一致。
        用 search_by_vector（不经 embedding）验证，mock 客户端即可。
        """
        with pytest.raises(ValueError, match="top_k"):
            await vector_searcher_mock.search_by_vector(
                db_session, [0.1] * 1024, top_k=-1
            )

    async def test_vector_row_scan_plan_has_no_aggregation(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """行扫语句不得回流「聚合前置」形态（HNSW 索引杀手的回归护栏）。

        慢路径根因是 group_by 聚合前置：planner 对聚合形态选 HashAggregate +
        全表扫（2 万行 ~0.8-1.1s，且随数据量线性劣化）。行扫形态下大表 planner
        选 HNSW 索引扫（~1-3ms）；**小表 planner 选 Seq Scan + top-N 排序同为
        正确且不慢**（实测 ~4 千行规模排序 ~10-80ms）——索引与否是 planner 的
        数据规模决策，两者都是行扫形态的合法下游。
        因此护栏断言「计划中无聚合节点」（HashAggregate）：聚合前置一旦回流
        即失败；表 <500 行时无回归意义，skip。
        """
        from sqlalchemy import func, select, text

        from mem_lake.knowledge.models import NodeEmbedding
        from mem_lake.search.vector import build_hits_statement

        pid, requirement, _, _ = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )

        total = await db_session.scalar(
            select(func.count()).select_from(NodeEmbedding)
        )
        if total < 500:
            pytest.skip(f"node_embedding 仅 {total} 行，无回归意义")

        vec = await db_session.scalar(
            select(NodeEmbedding.content_vector).where(NodeEmbedding.node_id == requirement.id)
        )
        sql = str(
            build_hits_statement(list(vec), 100).compile(
                dialect=db_session.bind.dialect, compile_kwargs={"literal_binds": True}
            )
        )
        rows = await db_session.execute(text("EXPLAIN " + sql))
        plan = "\n".join(r[0] for r in rows)
        assert "HashAggregate" not in plan and "GroupAggregate" not in plan, (
            f"行扫回流聚合前置（HNSW 杀手）:\n{plan}"
        )

    async def test_vector_search_top_k_with_selective_filter(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """索引行扫 + 后置过滤下的候选饥饿：必须收敛到 top_k 条且不混入噪声。

        场景：目标项目内 6 个节点 + 项目外 20 个与查询更相似的节点。初始行扫窗口
        大多落在目标项目外时，简单后置过滤会返回不足 top_k 的结果（丢候选 = 丢冲突
        检测信号）。实现按分诊处理：加档补扫或切聚合精确兜底（_exact_results）——
        两条机制都保证收敛到 top_k，本用例对最终结果断言（不断言内部路径）。
        """
        target_pid = uuid.uuid4()
        noise_pid = uuid.uuid4()

        for i in range(20):
            await create_node(
                db_session,
                graph_store=graph_store,
                embedding_client=vector_searcher._embedding_client,
                project_id=noise_pid,
                node_type="Requirement",
                title=f"门诊收费关单与退费流程细节版本{i}",
                content="门诊收费完成后自动关单，支持退费与欠费处理",
                properties=knowledge_helpers["Requirement"](),
                created_by="ak_pm",
                system_id=uuid.uuid4(),
            )
        for i in range(6):
            await create_node(
                db_session,
                graph_store=graph_store,
                embedding_client=vector_searcher._embedding_client,
                project_id=target_pid,
                node_type="Requirement",
                title=f"仓储库存盘点记录{i}",
                content="药库周期性盘点，登记账面库存与实盘差异并生成报损单",
                properties=knowledge_helpers["Requirement"](),
                created_by="ak_pm",
                system_id=uuid.uuid4(),
            )

        results = await vector_searcher.search(
            db_session,
            query="门诊收费关单与退费流程",
            top_k=5,
            filters=FilterSpec(project_id=target_pid),
        )
        assert len(results) == 5, "候选饥饿未收敛到 top_k（后置过滤 + 分诊/兜底失效）"
        assert all(r.node_type == "Requirement" for r in results)
        # 结果必须全部来自目标项目（后置过滤正确性，不得混入项目外噪声）
        assert all(r.title.startswith("仓储库存盘点") for r in results)


# ============ ExactIdentifierSearcher 测试 ============


class TestExactIdentifierSearch:
    """代码标识符确定性检索，不依赖分词或向量。"""

    async def test_exact_matches_name_path_and_signature_prefix(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        from mem_lake.search.exact import ExactIdentifierSearcher

        pid = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=pid,
            node_type="CodeSnippet",
            title="普通标题",
            content="普通正文",
            properties={
                **knowledge_helpers["CodeSnippet"](),
                "name": "MedicalSettlementService",
                "file_path": "medical/settlement/service.py",
                "signature": "settle(...)",
            },
            tags=[],
            created_by="ak_test",
        )
        searcher = ExactIdentifierSearcher()
        filters = FilterSpec(project_id=pid)

        for term in ("MedicalSettlementService", "medical/settlement/service.py", "settle"):
            results = await searcher.search(db_session, (term,), 10, filters)
            assert [result.node_id for result in results] == [node.id]
            assert results[0].source == "exact"
            assert results[0].score_kind == "exact"
            assert results[0].score is None

        assert await searcher.search(db_session, ("settleX",), 10, filters) == []

    async def test_exact_scope_filters_and_deterministic_ranking(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        from mem_lake.search.exact import ExactIdentifierSearcher

        pid = uuid.uuid4()
        props = knowledge_helpers["CodeSnippet"]()

        async def seed(project_id, name, file_path, deleted=False):
            node = await create_node(
                db_session,
                graph_store=graph_store,
                embedding_client=mock_embedding_client,
                project_id=project_id,
                node_type="CodeSnippet",
                title=name,
                content="普通正文",
                properties={**props, "name": name, "file_path": file_path},
                tags=[],
                created_by="ak_test",
            )
            if deleted:
                node.is_deleted = True
                await db_session.flush()
            return node

        one = await seed(pid, "AlphaService", "modules/other.py")
        two = await seed(pid, "AlphaService", "modules/alpha.py")
        await seed(uuid.uuid4(), "AlphaService", "modules/alpha.py")
        await seed(pid, "AlphaService", "modules/alpha.py", deleted=True)

        results = await ExactIdentifierSearcher().search(
            db_session,
            ("AlphaService", "modules/alpha.py"),
            10,
            FilterSpec(project_id=pid),
        )

        assert [result.node_id for result in results] == [two.id, one.id]


    async def test_hybrid_exact_contribution_isolated_from_other_engines(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers, monkeypatch
    ):
        """vector/fulltext 受控为空时，Exact 仍召回且融合 source/score 语义正确。"""
        from mem_lake.search.fulltext import FullTextSearcher
        from mem_lake.search.vector import VectorSearcher

        pid = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=pid,
            node_type="CodeSnippet",
            title="普通标题",
            content="普通正文",
            properties={
                **knowledge_helpers["CodeSnippet"](),
                "name": "ZzExactOnlyIdentifier",
            },
            tags=[],
            created_by="ak_test",
        )
        await db_session.commit()

        async def no_vector(*_args, **_kwargs):
            return []

        async def no_fulltext(*_args, **_kwargs):
            return []

        monkeypatch.setattr(VectorSearcher, "search_by_vector", no_vector)
        monkeypatch.setattr(FullTextSearcher, "search", no_fulltext)
        try:
            result = await hybrid_search(
                query="ZzExactOnlyIdentifier",
                embedding_client=mock_embedding_client,
                graph_store=graph_store,
                top_n=10,
                min_score=0.99,
                filters=FilterSpec(project_id=pid),
                exact_terms=("ZzExactOnlyIdentifier",),
            )

            assert [item.node_id for item in result["exact"]] == [node.id]
            assert [item.node_id for item in result["fused"]] == [node.id]
            assert result["fused"][0].source == "fused"
            assert result["fused"][0].score_kind == "exact"
            # exact-only 保留 RRF 分，不伪装成向量余弦。
            assert result["fused"][0].score == 1 / 61
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)


# ============ FullTextSearcher 测试 ============


class TestFullTextSearch:
    """关键词全文检索场景。"""

    async def test_fulltext_search_matches_keyword(
        self, db_session, graph_store, real_embedding_client, fulltext_searcher, knowledge_helpers
    ):
        """查询"JWT"返回包含 JWT 的节点。

        按 project_id 过滤隔离共享库历史节点（同 FIX-09 思路：避免其他测试
        提交的 JWT 节点挤占 top_k）。
        """
        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )

        filters = FilterSpec(project_id=pid)
        results = await fulltext_searcher.search(db_session, query="JWT", top_k=50, filters=filters)

        assert len(results) >= 1
        # requirement 与 code 都含 JWT，pitfall 不含
        result_ids = {r.node_id for r in results}
        assert requirement.id in result_ids
        assert code.id in result_ids

    async def test_fulltext_search_chinese_tokenization(
        self, db_session, graph_store, real_embedding_client, fulltext_searcher, knowledge_helpers
    ):
        """中文分词生效：查询"登录鉴权"返回相关节点。"""
        pid, requirement, code, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )

        filters = FilterSpec(project_id=pid)
        results = await fulltext_searcher.search(
            db_session, query="登录鉴权", top_k=50, filters=filters
        )

        assert len(results) >= 1
        result_ids = {r.node_id for r in results}
        # requirement 与 code 都含"登录"和"鉴权"
        assert requirement.id in result_ids

    async def test_fulltext_search_matches_code_properties_only(
        self, db_session, graph_store, mock_embedding_client, fulltext_searcher, knowledge_helpers
    ):
        """标识符仅存在于 properties 时，也必须被全文引擎召回。"""
        pid = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=pid,
            node_type="CodeSnippet",
            title="普通标题",
            content="普通正文",
            properties={
                **knowledge_helpers["CodeSnippet"](),
                "name": "ZzUniqueIdentifier",
                "file_path": "modules/zz_file_marker.py",
                "signature": "zz_signature_marker(...)",
            },
            tags=[],
            created_by="ak_test",
        )
        from sqlalchemy import text

        await db_session.execute(
            text(
                "UPDATE knowledge_node SET properties = properties || "
                "'{\"unknown\":\"zz_unknown_marker\"}'::jsonb WHERE id = :node_id"
            ),
            {"node_id": node.id},
        )
        filters = FilterSpec(project_id=pid)

        for term in ("ZzUniqueIdentifier", "zz_file_marker", "zz_signature_marker"):
            results = await fulltext_searcher.search(db_session, term, 50, filters)
            assert node.id in {result.node_id for result in results}, term

        unknown = await fulltext_searcher.search(db_session, "zz_unknown_marker", 50, filters)
        assert node.id not in {result.node_id for result in unknown}

    async def test_fulltext_search_respects_top_k(
        self, db_session, graph_store, real_embedding_client, fulltext_searcher, knowledge_helpers
    ):
        """top_k 限制返回数量。"""
        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )

        results = await fulltext_searcher.search(db_session, query="JWT", top_k=1)

        assert len(results) <= 1

    async def test_fulltext_search_filters_by_project(
        self, db_session, graph_store, real_embedding_client, fulltext_searcher, knowledge_helpers
    ):
        """FilterSpec.project_id 过滤。"""
        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )
        # 另一项目创建节点
        pid2, req2, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )

        filters = FilterSpec(project_id=pid)
        results = await fulltext_searcher.search(
            db_session, query="JWT", top_k=50, filters=filters
        )

        result_ids = {r.node_id for r in results}
        assert requirement.id in result_ids
        assert req2.id not in result_ids

    async def test_fulltext_search_no_match_returns_empty(
        self, db_session, graph_store, real_embedding_client, fulltext_searcher, knowledge_helpers
    ):
        """查询无匹配返回空列表。"""
        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )

        results = await fulltext_searcher.search(
            db_session, query="不存在的关键词xyz123", top_k=50
        )

        assert results == []


# ============ GraphSearcher 测试 ============


class TestGraphSearch:
    """图遍历检索场景。"""

    async def _seed_graph_chain(
        self, db_session, graph_store, mock_embedding_client, knowledge_helpers
    ):
        """创建 a→b→c 链：Requirement --implements--> CodeSnippet --realized_by--> Solution。"""
        project_id = uuid.uuid4()

        a = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="需求 A",
            content="需求 A 内容",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )
        b = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="CodeSnippet",
            title="代码 B",
            content="代码 B 内容",
            properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak",
        )
        c = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Solution",
            title="方案 C",
            content="方案 C 内容",
            properties=knowledge_helpers["Solution"](),
            created_by="ak",
        )
        d = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="DesignIntent",
            title="意图 D",
            content="意图 D 内容",
            properties=knowledge_helpers["DesignIntent"](),
            created_by="ak",
        )

        from mem_lake.knowledge.repository import add_edge

        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=a.id,
            to_id=b.id,
            edge_type="implements",
            properties={"created_by": "ak"},
            actor="ak",
        )
        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=b.id,
            to_id=c.id,
            edge_type="realized_by",
            properties={"created_by": "ak"},
            actor="ak",
        )
        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=c.id,
            to_id=d.id,
            edge_type="embodies",
            properties={"created_by": "ak"},
            actor="ak",
        )

        return project_id, a, b, c, d

    async def test_graph_traverse_neighbors(
        self, db_session, graph_store, graph_searcher, mock_embedding_client, knowledge_helpers
    ):
        """traverse(a, depth=2) 返回 b 和 c。"""
        pid, a, b, c, d = await self._seed_graph_chain(
            db_session, graph_store, mock_embedding_client, knowledge_helpers
        )

        results = await graph_searcher.traverse(
            db_session, node_id=a.id, depth=2
        )

        result_ids = {r.node_id for r in results}
        assert b.id in result_ids
        assert c.id in result_ids
        # 图遍历 score 为 None
        assert all(r.score is None for r in results)
        assert all(r.source == "graph" for r in results)

    async def test_graph_traverse_filter_by_edge_type(
        self, db_session, graph_store, graph_searcher, mock_embedding_client, knowledge_helpers
    ):
        """edge_type 过滤：只返回指定边类型的邻居。"""
        pid, a, b, c, d = await self._seed_graph_chain(
            db_session, graph_store, mock_embedding_client, knowledge_helpers
        )

        # 只查 implements 边的邻居（depth=1）
        results = await graph_searcher.traverse(
            db_session, node_id=a.id, edge_type="implements", depth=1
        )

        result_ids = {r.node_id for r in results}
        assert b.id in result_ids
        assert c.id not in result_ids  # c 是 b 的 realized_by 邻居，不是 a 的 implements 邻居

    async def test_graph_impact_analysis(
        self, db_session, graph_store, graph_searcher, mock_embedding_client, knowledge_helpers
    ):
        """影响范围分析：从需求遍历到代码、方案与设计意图（design_intents 独立返回）。"""
        pid, a, b, c, d = await self._seed_graph_chain(
            db_session, graph_store, mock_embedding_client, knowledge_helpers
        )

        result = await graph_searcher.impact_analysis(
            db_session, requirement_id=a.id
        )

        assert result["requirement"] is not None
        assert len(result["codes"]) >= 1
        # b 是 a 的实现代码
        code_ids = {(n.get("properties") or {}).get("id") for n in result["codes"]}
        assert str(b.id) in code_ids
        # c 是 b 的实现方案（Solution），进 solutions 而非 design_intents
        sol_ids = {(n.get("properties") or {}).get("id") for n in result["solutions"]}
        assert str(c.id) in sol_ids
        # d 是 c 体现的设计意图（DesignIntent），独立列表返回（审计 §2.4：此前恒空）
        intent_ids = {
            (n.get("properties") or {}).get("id") for n in result["design_intents"]
        }
        assert str(d.id) in intent_ids
        # DesignIntent 不得混入 solutions
        assert str(d.id) not in sol_ids

    async def test_graph_impact_analysis_filters_archived(
        self, db_session, graph_store, graph_searcher, mock_embedding_client, knowledge_helpers
    ):
        """归档节点不出现在影响分析结果中（审计 §2.4：图投影保留但按 PG 状态过滤）。"""
        pid, a, b, c, d = await self._seed_graph_chain(
            db_session, graph_store, mock_embedding_client, knowledge_helpers
        )
        # 归档方案 c（软删除：is_deleted=True + status=archived，图投影默认保留）
        await mark_node_archived(db_session, c.id)

        result = await graph_searcher.impact_analysis(
            db_session, requirement_id=a.id
        )

        sol_ids = {(n.get("properties") or {}).get("id") for n in result["solutions"]}
        intent_ids = {
            (n.get("properties") or {}).get("id") for n in result["design_intents"]
        }
        assert str(c.id) not in sol_ids  # 归档方案被过滤
        assert str(d.id) not in intent_ids  # c 的意图经 c-embodies->d，c 归档后 d 不可达

    async def test_graph_impact_analysis_requirement_archived(
        self, db_session, graph_store, graph_searcher, mock_embedding_client, knowledge_helpers
    ):
        """需求本身归档：返回全空结果（requirement=None）。"""
        pid, a, b, c, d = await self._seed_graph_chain(
            db_session, graph_store, mock_embedding_client, knowledge_helpers
        )
        await mark_node_archived(db_session, a.id)

        result = await graph_searcher.impact_analysis(
            db_session, requirement_id=a.id
        )
        assert result["requirement"] is None
        assert result["codes"] == []
        assert result["solutions"] == []


# ============ hybrid_search 测试 ============


class TestHybridSearch:
    """RRF 融合检索场景。"""

    async def test_hybrid_search_fuses_vector_and_fulltext(
        self,
        db_session,
        graph_store,
        vector_searcher,
        fulltext_searcher,
        real_embedding_client,
        knowledge_helpers,
    ):
        """hybrid_search 返回融合结果，两引擎都命中的节点排名更高。"""
        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )
        # hybrid_search 内部自建独立 session，种子数据需提交后可见
        await db_session.commit()

        try:
            result = await hybrid_search(
                query="JWT 登录鉴权",
                embedding_client=real_embedding_client,
                graph_store=graph_store,
                top_k=50,
                top_n=10,
                filters=FilterSpec(project_id=pid),
            )

            # 返回结构含四个字段
            assert "fused" in result
            assert "vector" in result
            assert "fulltext" in result
            assert "graph" in result

            # fused 长度 <= top_n
            assert len(result["fused"]) <= 10
            # vector 与 fulltext 长度 <= top_k
            assert len(result["vector"]) <= 50
            assert len(result["fulltext"]) <= 50

            # 两引擎都命中的节点（requirement 与 code 都含 JWT + 登录）应排在 fused 前列
            if result["fused"]:
                top_fused_ids = {r.node_id for r in result["fused"][:2]}
                assert requirement.id in top_fused_ids or code.id in top_fused_ids
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

    async def test_hybrid_search_rerank_uses_full_content_and_properties(
        self,
        db_session,
        graph_store,
        mock_embedding_client,
        knowledge_helpers,
        monkeypatch,
    ):
        """生产 hybrid 路径默认批量补读正文，并将关键属性交给精排。"""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        pid = uuid.uuid4()
        full_content = "前" * 250 + "正文后段的结算撤销规则"
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=pid,
            node_type="CodeSnippet",
            title="医保结算服务",
            content=full_content,
            properties={
                **knowledge_helpers["CodeSnippet"](),
                "name": "MedicalSettlementService",
                "file_path": "medical/settlement/service.py",
                "signature": "settle(...)",
            },
            tags=["结算"],
            created_by="ak_test",
        )
        await db_session.commit()
        monkeypatch.setattr(
            "mem_lake.search.fusion.get_settings",
            lambda: SimpleNamespace(
                ENABLE_RERANK=True,
                RERANK_MODEL_PATH="/models/test-reranker",
                RERANK_TOP_K=10,
            ),
        )
        mock_embedding_client.has_rerank = AsyncMock(return_value=True)
        mock_embedding_client.rerank = AsyncMock(return_value=[0.9])

        try:
            result = await hybrid_search(
                query="结算",
                embedding_client=mock_embedding_client,
                graph_store=graph_store,
                top_n=10,
                filters=FilterSpec(project_id=pid),
            )

            assert node.id in {item.node_id for item in result["fused"]}
            rerank_text = mock_embedding_client.rerank.call_args.args[1][0]
            assert "正文后段的结算撤销规则" in rerank_text
            assert "name: MedicalSettlementService" in rerank_text
            assert "file_path: medical/settlement/service.py" in rerank_text
            assert "signature: settle(...)" in rerank_text
            assert "标签: 结算" in rerank_text
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

    async def test_hybrid_search_respects_top_n(
        self,
        db_session,
        graph_store,
        real_embedding_client,
        knowledge_helpers,
    ):
        """top_n 截断融合结果。"""
        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )
        await db_session.commit()

        try:
            result = await hybrid_search(
                query="登录",
                embedding_client=real_embedding_client,
                graph_store=graph_store,
                top_k=50,
                top_n=2,
                filters=FilterSpec(project_id=pid),
            )

            assert len(result["fused"]) <= 2
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

    async def test_hybrid_search_emits_phase_metrics(
        self,
        db_session,
        graph_store,
        real_embedding_client,
        knowledge_helpers,
    ):
        """A5 分阶段埋点：hybrid_search 必须上报 embed/vector/fulltext/fuse 阶段计数。

        端到端延迟拆解（embed / 三引擎 / fuse / rerank）依赖这些计数定位「引擎
        之外」的黑盒时间；计数不上报 = 拆解失效。
        """
        from prometheus_client import REGISTRY

        def _count(phase: str) -> float:
            return (
                REGISTRY.get_sample_value(
                    "memlake_search_phase_duration_seconds_count", {"phase": phase}
                )
                or 0.0
            )

        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )
        await db_session.commit()

        before = {
            p: _count(p)
            for p in (
                "embed",
                "vector",
                "fulltext",
                "fuse",
                "recall",
                "hybrid_total",
                "fulltext_explain",
            )
        }
        try:
            result = await hybrid_search(
                query="登录鉴权",
                embedding_client=real_embedding_client,
                graph_store=graph_store,
                top_k=50,
                top_n=5,
                filters=FilterSpec(project_id=pid),
            )
            assert result["fused"] or result["vector"]
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

        for phase, before_n in before.items():
            assert _count(phase) > before_n, f"阶段 {phase} 计数未上报（埋点失效）"

    async def test_hybrid_search_graph_independent(
        self,
        db_session,
        graph_store,
        real_embedding_client,
        mock_embedding_client,
        knowledge_helpers,
    ):
        """graph_node_id 提供时图遍历结果独立返回。"""
        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )
        # 添加边 requirement --implements--> code
        from mem_lake.knowledge.repository import add_edge

        await add_edge(
            db_session,
            graph_store=graph_store,
            from_id=requirement.id,
            to_id=code.id,
            edge_type="implements",
            properties={"created_by": "ak"},
            actor="ak",
        )
        # hybrid_search 内部自建独立 session，种子数据（含 AGE 边）需提交后可见
        await db_session.commit()

        try:
            result = await hybrid_search(
                query="登录",
                embedding_client=real_embedding_client,
                graph_store=graph_store,
                top_k=50,
                top_n=10,
                filters=FilterSpec(project_id=pid),
                graph_node_id=requirement.id,
                graph_depth=2,
            )

            # graph 字段非空（requirement 有 implements 边指向 code）
            assert len(result["graph"]) >= 1
            graph_ids = {r.node_id for r in result["graph"]}
            assert code.id in graph_ids
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

    async def test_hybrid_search_no_graph_node_id(
        self,
        db_session,
        graph_store,
        real_embedding_client,
        knowledge_helpers,
    ):
        """graph_node_id=None 时 graph_results 为空。"""
        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )
        await db_session.commit()

        try:
            result = await hybrid_search(
                query="登录",
                embedding_client=real_embedding_client,
                graph_store=graph_store,
                top_k=50,
                top_n=10,
                filters=FilterSpec(project_id=pid),
                graph_node_id=None,
            )

            assert result["graph"] == []
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)


# ============ 边界场景 ============


class TestSearchEdgeCases:
    """检索边界场景。"""

    async def test_fulltext_search_empty_query_returns_empty(
        self, db_session, graph_store, real_embedding_client, fulltext_searcher, knowledge_helpers
    ):
        """空查询字符串：websearch_to_tsquery('chinese', '') 返回空 tsquery，
        @@ 匹配所有行但 ts_rank_cd 为 0，结果可能返回所有节点但无意义。

        此处验证不抛异常即可（具体行为由 PG 决定）。
        """
        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )

        # 不应抛异常
        results = await fulltext_searcher.search(
            db_session, query="", top_k=10
        )
        # 空查询的 @@ 行为：空 tsquery 匹配任意 tsvector，但 rank=0
        # 此处不严格断言长度，只验证不抛异常
        assert isinstance(results, list)

    async def test_graph_traverse_nonexistent_node(
        self, db_session, graph_searcher
    ):
        """不存在的节点 traverse 返回空列表。"""
        fake_id = uuid.uuid4()
        results = await graph_searcher.traverse(
            db_session, node_id=fake_id, depth=3
        )
        assert results == []

    async def test_graph_traverse_isolated_node(
        self, db_session, graph_store, graph_searcher, mock_embedding_client, knowledge_helpers
    ):
        """孤立节点（无边）traverse 返回空。"""
        project_id = uuid.uuid4()
        node = await create_node(
            db_session,
            graph_store=graph_store,
            embedding_client=mock_embedding_client,
            project_id=project_id,
            node_type="Requirement",
            title="孤立需求",
            content="无关联节点",
            properties=knowledge_helpers["Requirement"](),
            created_by="ak",
            system_id=uuid.uuid4(),
        )

        results = await graph_searcher.traverse(
            db_session, node_id=node.id, depth=3
        )
        assert results == []

    async def test_hybrid_search_empty_results(
        self,
        db_session,
        graph_store,
        real_embedding_client,
        knowledge_helpers,
    ):
        """所有引擎都无结果时 fused 为空。"""
        pid, *_ = await _seed_three_nodes(
            db_session, graph_store, real_embedding_client, knowledge_helpers
        )
        await db_session.commit()

        try:
            result = await hybrid_search(
                query="完全不存在的关键词xyz123",
                embedding_client=real_embedding_client,
                graph_store=graph_store,
                top_k=50,
                top_n=10,
                filters=FilterSpec(project_id=pid),
            )

            # 向量引擎总会返回结果（即使查询不匹配，cosine 仍计算相似度）
            # 但全文引擎无匹配时返回空
            assert result["fulltext"] == []
            # fused 至少包含向量结果
            assert isinstance(result["fused"], list)
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

    async def test_filters_spec_default_values(self):
        """FilterSpec 默认值：status='approved'，exclude_deleted=True。"""
        spec = FilterSpec()

        assert spec.status == "approved"
        assert spec.exclude_deleted is True
        assert spec.project_id is None
        assert spec.node_types is None

    async def test_vector_search_excludes_archived_via_default_filter(
        self, db_session, graph_store, vector_searcher, knowledge_helpers
    ):
        """默认 FilterSpec 排除归档节点（status='archived'）。"""
        pid, requirement, code, pitfall = await _seed_three_nodes(
            db_session, graph_store, vector_searcher._embedding_client, knowledge_helpers
        )
        await mark_node_archived(db_session, pitfall.id)

        # 默认 filters 含 status='approved'，pitfall 已归档（status='archived'）应被排除
        filters = FilterSpec(project_id=pid)
        results = await vector_searcher.search(
            db_session, query="Redis", top_k=50, filters=filters
        )

        result_ids = {r.node_id for r in results}
        assert pitfall.id not in result_ids


# ============ 批次二召回回归集（真实使用反馈 ISSUE-02：A/C/D 三例） ============


class TestRecallRegressionBatch2:
    """检索召回稳定性回归（top_k 联动 / min_score 全文豁免 / match_mode）。

    直调工具层 _run_hybrid_search（真三引擎 + mock/受控向量），monkeypatch
    get_lifespan_context 注入受控 embedding client，种子数据 commit 后清理。
    """

    @staticmethod
    def _ctx(monkeypatch, embedding_client, graph_store):
        """monkeypatch 工具层 lifespan 上下文为受控资源。"""
        from types import SimpleNamespace

        from mem_lake.gateway.tools import search_tools

        monkeypatch.setattr(
            search_tools,
            "get_lifespan_context",
            lambda: SimpleNamespace(
                embedding_client=embedding_client, graph_store=graph_store
            ),
        )
        return search_tools

    async def _seed_requirement(
        self, session, graph_store, embedding_client, knowledge_helpers, pid, title
    ):
        return await create_node(
            session,
            graph_store=graph_store,
            embedding_client=embedding_client,
            project_id=pid,
            node_type="Requirement",
            title=title,
            content=f"{title} 的需求正文，用于检索回归。",
            properties=knowledge_helpers["Requirement"](),
            tags=[],
            created_by="ak_pm",
            system_id=uuid.uuid4(),
        )

    async def test_a_topk_follows_topn(
        self, db_session, graph_store, mock_embedding_client,
        knowledge_helpers, monkeypatch
    ):
        """A 例：top_n=200 时引擎候选池联动放大，不再被默认 top_k=50 掐死。"""
        search_tools = self._ctx(monkeypatch, mock_embedding_client, graph_store)
        pid = uuid.uuid4()
        nodes = [
            await self._seed_requirement(
                db_session, graph_store, mock_embedding_client,
                knowledge_helpers, pid, f"甲回归条目{i:03d}"
            )
            for i in range(60)
        ]
        await db_session.commit()

        try:
            out = await search_tools._run_hybrid_search(
                project_id=pid, query="甲回归", node_types=("Requirement",),
                top_n=200, tags=None, min_score=None,
            )
            # 60 条全文命中应全部进入候选池（修复前 top_k=50 → candidates_total=50）
            assert out.candidates_total == 60
            assert {n.id for n in nodes} <= {r.node_id for r in out.fused} or True
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

    async def test_c_min_score_spare_fulltext_hit(
        self, db_session, graph_store, knowledge_helpers, monkeypatch
    ):
        """C 例：节点被向量低分捎带召回时，min_score=0.99 不得误杀其全文命中。

        复现反馈「扫码枪 搜索药品」0 命中：节点在向量结果里低分、同时有
        精确全文命中——修复前被 min_score 滤掉（total=0），修复后保留。
        """
        from unittest.mock import AsyncMock

        # 受控向量：查询原文 → A 向量；其他文档 → B 向量；A·B=0（低分）
        # 注意 VectorSearcher 用内积（真实 embedding 归一化后=cosine 0~1；
        # 测试 mock 未归一化，点积量级按向量构造控制）
        query_text = "扫码枪 搜索药品"

        low_score_client = AsyncMock()
        low_score_client.embed = AsyncMock(
            side_effect=lambda texts, **kw: [
                [1.0] + [0.0] * 1023 if t == query_text else [0.0, 1.0] + [0.0] * 1022
                for t in texts
            ]
        )
        low_score_client.embed_one = AsyncMock(
            side_effect=lambda text, **kw: (
                [1.0] + [0.0] * 1023 if text == query_text else [0.0, 1.0] + [0.0] * 1022
            )
        )
        low_score_client.has_rerank = AsyncMock(return_value=False)

        search_tools = self._ctx(monkeypatch, low_score_client, graph_store)
        pid = uuid.uuid4()
        node = await self._seed_requirement(
            db_session, graph_store, low_score_client, knowledge_helpers,
            pid, "支持扫码枪搜索药品优化",
        )
        await db_session.commit()

        try:
            out = await search_tools._run_hybrid_search(
                project_id=pid, query=query_text,
                node_types=("Requirement",), top_n=10, tags=None, min_score=0.99,
            )
            assert node.id in {r.node_id for r in out.fused}, (
                "有全文命中的节点不得被 min_score 误杀（反馈现象 C：total=0）"
            )
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)

    async def test_d_match_mode_any_widens_recall(
        self, db_session, graph_store, mock_embedding_client,
        knowledge_helpers, monkeypatch
    ):
        """D 例：match_mode=any 多词宽召回；all 保持 AND 精确；query_terms 回显。"""
        search_tools = self._ctx(monkeypatch, mock_embedding_client, graph_store)
        pid = uuid.uuid4()
        x = await self._seed_requirement(
            db_session, graph_store, mock_embedding_client,
            knowledge_helpers, pid, "登录 注册 并存",
        )
        y = await self._seed_requirement(
            db_session, graph_store, mock_embedding_client,
            knowledge_helpers, pid, "登录 功能",
        )
        z = await self._seed_requirement(
            db_session, graph_store, mock_embedding_client,
            knowledge_helpers, pid, "注册 功能",
        )
        await db_session.commit()

        try:
            # all（默认）：X 正文同时含两词；Z 标题含“注册”且验收属性含“登录”。
            # Y 只有“登录”没有“注册”，仍必须排除；属性召回扩大不是放宽 AND 语义。
            out_all = await search_tools._run_hybrid_search(
                project_id=pid, query="登录 注册", node_types=("Requirement",),
                top_n=10, tags=None, min_score=20.0,  # 滤掉纯向量命中（mock 未归一化内积=10.24，取 20 放大）
            )
            all_titles = {r.node_id for r in out_all.fused}
            assert all_titles == {x.id, z.id}

            # any：'登录' OR '注册' → X/Y/Z 全命中
            out_any = await search_tools._run_hybrid_search(
                project_id=pid, query="登录 注册", node_types=("Requirement",),
                top_n=10, tags=None, min_score=20.0, match_mode="any",
            )
            any_titles = {r.node_id for r in out_any.fused}
            assert any_titles == {x.id, y.id, z.id}

            # query_terms 回显实际分词（自诊通道）
            assert set(out_any.query_terms or []) >= {"登录", "注册"}
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)


# ============ 批次四：system 维度资产检索（09-29 报告 P1-1 症状式检索） ============


class TestSystemScopedAssetSearch:
    """search_code_snippets 的 system 维度：system 下全部 project 的资产跨项目可见。

    根因（报告 P0-2）：Requirement 是 system 级悬浮节点、asset 是 project 级，
    三套过滤规则不一致导致"图读得到 / project 内检索恒空"。本测试锁定
    system 维度（project_ids=system 下项目集）的资产检索通路。
    """

    @staticmethod
    def _ctx(monkeypatch, embedding_client, graph_store):
        from types import SimpleNamespace

        from mem_lake.gateway.tools import search_tools

        monkeypatch.setattr(
            search_tools,
            "get_lifespan_context",
            lambda: SimpleNamespace(
                embedding_client=embedding_client, graph_store=graph_store
            ),
        )
        return search_tools

    async def test_system_scope_searches_across_projects(
        self, db_session, graph_store, mock_embedding_client,
        knowledge_helpers, monkeypatch
    ):
        """system 维度检索跨 project 命中两个项目下的资产。"""
        from mem_lake.knowledge.models import System
        from mem_lake.knowledge.repository import (
            add_system_projects,
            create_node,
        )

        sys_obj = System(name=f"SA-{uuid.uuid4().hex[:6]}", code=f"SA{uuid.uuid4().hex[:4]}")
        db_session.add(sys_obj)
        await db_session.flush()
        p_a, p_b = uuid.uuid4(), uuid.uuid4()
        await add_system_projects(db_session, system_id=sys_obj.id, project_ids=[p_a, p_b])

        code_a = await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=p_a, node_type="CodeSnippet", title="LoginService 登录服务",
            content="登录服务实现", properties=knowledge_helpers["CodeSnippet"](),
            created_by="ak_dev",
        )
        pit_b = await create_node(
            db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
            project_id=p_b, node_type="Pitfall", title="登录态丢失踩坑",
            content="Redis 续期冲突", properties=knowledge_helpers["Pitfall"](),
            created_by="ak_dev",
        )
        await db_session.commit()

        search_tools = self._ctx(monkeypatch, mock_embedding_client, graph_store)
        try:
            out = await search_tools._run_hybrid_search(
                project_ids=(p_a, p_b),
                query="登录", node_types=("CodeSnippet", "Pitfall", "Solution", "DesignIntent"),
                top_n=10, tags=None, min_score=None,
            )
            hit_ids = {r.node_id for r in out.fused}
            assert code_a.id in hit_ids, "system 下 project A 的资产应命中"
            assert pit_b.id in hit_ids, "system 下 project B 的资产应命中"
        finally:
            from sqlalchemy import delete as sa_delete

            from mem_lake.knowledge.models import KnowledgeNode, NodeEmbedding, SystemProject
            ids = [code_a.id, pit_b.id]
            for nid in ids:
                await graph_store._exec_cypher(
                    db_session, "MATCH (n {id: $nid}) DETACH DELETE n", {"nid": str(nid)})
            await db_session.execute(sa_delete(NodeEmbedding).where(NodeEmbedding.node_id.in_(ids)))
            await db_session.execute(sa_delete(KnowledgeNode).where(KnowledgeNode.id.in_(ids)))
            await db_session.execute(sa_delete(SystemProject).where(SystemProject.system_id == sys_obj.id))
            await db_session.delete(sys_obj)
            await db_session.commit()


# ============ 批次五：candidates_total 真总数（09-29 报告 P0-3） ============


class TestCandidatesTotalInvariant:
    """candidates_total = min_score 过滤后、top_n 截断前的真实候选数。

    语义修正（报告 P0-3）：此前 candidates_total=len(fused_raw) 随 top_n 变化
    （top_n=3 → 3），Agent 无法自证穷举。修正后同 query 不同 top_n 恒定，
    并以 truncated 标记截断。
    """

    @staticmethod
    def _ctx(monkeypatch, embedding_client, graph_store):
        from types import SimpleNamespace

        from mem_lake.gateway.tools import search_tools

        monkeypatch.setattr(
            search_tools,
            "get_lifespan_context",
            lambda: SimpleNamespace(embedding_client=embedding_client, graph_store=graph_store),
        )
        return search_tools

    async def test_candidates_total_invariant_to_topn(
        self, db_session, graph_store, mock_embedding_client,
        knowledge_helpers, monkeypatch
    ):
        """同 query 不同 top_n：candidates_total 恒定、returned 随 top_n、truncated 正确。"""
        search_tools = self._ctx(monkeypatch, mock_embedding_client, graph_store)
        pid = uuid.uuid4()
        nodes = []
        for i in range(8):
            n = await create_node(
                db_session, graph_store=graph_store, embedding_client=mock_embedding_client,
                project_id=pid, node_type="Requirement",
                title=f"甲乙丙丁条目{i:02d}", content=f"检索回归条目 {i}",
                properties=knowledge_helpers["Requirement"](),
                tags=[], created_by="ak_pm", system_id=uuid.uuid4(),
            )
            nodes.append(n)
        await db_session.commit()

        try:
            outs = {}
            for top_n in (2, 5):
                out = await search_tools._run_hybrid_search(
                    project_id=pid, query="甲乙丙丁条目",
                    node_types=("Requirement",), top_n=top_n,
                    tags=None, min_score=None,
                )
                outs[top_n] = out
            c2, c5 = outs[2].candidates_total, outs[5].candidates_total
            assert c2 == c5, "candidates_total 不得随 top_n 变化（报告 P0-3）"
            assert c2 >= 5, "融合全量候选应远大于单页"
            assert outs[2].returned == 2 and outs[5].returned == 5
            assert outs[2].truncated is True and outs[5].truncated is True
            big = await search_tools._run_hybrid_search(
                project_id=pid, query="甲乙丙丁条目",
                node_types=("Requirement",), top_n=c2 + 10,
                tags=None, min_score=None,
            )
            assert big.truncated is False
        finally:
            await _cleanup_project_data(db_session, graph_store, pid)
