"""需求上下文遍历屏障回归测试：ProjectProfile 可返回、不可穿越。

线上结构（合成脱敏）：
    R1 -implements-> C1 <-references- P -references-> C2 <-implements- R2
其中 P 为 ProjectProfile。旧实现无中间节点类型约束，会经由 P 把同项目其他
资产（C2/R2）错误关联到当前需求。本文件覆盖 A–F 六个语义场景。

集成测试仅使用 memlake_test；模块加载时用 SQLAlchemy make_url 断言库名。
"""

import os
import uuid

import pytest
from sqlalchemy.engine import make_url

from mem_lake.knowledge.repository import add_edge, create_node
from mem_lake.search.filters import FilterSpec
from mem_lake.search.graph import GraphSearcher


@pytest.fixture(autouse=True, scope="module")
def _assert_memlake_test_db():
    """硬断言：集成测试只允许跑在 memlake_test。"""
    url = os.environ.get("DATABASE_URL")
    assert url, "DATABASE_URL 未设置"
    assert make_url(url).database == "memlake_test", (
        f"拒绝非测试库: {make_url(url).database}"
    )


async def _node(
    db_session,
    graph_store,
    project_id,
    node_type,
    title,
    knowledge_helpers,
    system_id=None,
):
    """创建一个合成知识节点（不写向量，走真实 PG + AGE）。"""
    return await create_node(
        db_session,
        graph_store=graph_store,
        embedding_client=None,
        project_id=project_id,
        node_type=node_type,
        title=title,
        content=f"{title}-content",
        properties=knowledge_helpers[node_type](),
        created_by="ak_test",
        system_id=system_id,
        generate_vector=False,
    )


async def _edge(db_session, graph_store, from_node, to_node, edge_type):
    await add_edge(
        db_session,
        graph_store=graph_store,
        from_id=from_node.id,
        to_id=to_node.id,
        edge_type=edge_type,
        actor="ak_test",
    )


async def _context(db_session, graph_store, root, depth, project_id):
    return await GraphSearcher(graph_store).context_traverse(
        db_session,
        root.id,
        depth=depth,
        filters=FilterSpec(project_id=project_id),
    )


def _by_id(results):
    return {r.node_id: r for r in results}


async def test_scenario_a_profile_in_middle_does_not_leak_assets(
    db_session, graph_store, knowledge_helpers
):
    """场景 A：R1-implements->C1<-references-P-references->C2<-implements-R2。

    depth=1 返回 C1；depth=2 返回 P；任意深度都不得经由 P 返回 C2/R2。
    """
    project_id, system_id = uuid.uuid4(), uuid.uuid4()
    r1 = await _node(db_session, graph_store, project_id, "Requirement", "R1", knowledge_helpers, system_id)
    c1 = await _node(db_session, graph_store, project_id, "CodeSnippet", "C1", knowledge_helpers)
    p = await _node(db_session, graph_store, project_id, "ProjectProfile", "P", knowledge_helpers)
    c2 = await _node(db_session, graph_store, project_id, "CodeSnippet", "C2", knowledge_helpers)
    r2 = await _node(db_session, graph_store, project_id, "Requirement", "R2", knowledge_helpers, system_id)

    await _edge(db_session, graph_store, r1, c1, "implements")
    await _edge(db_session, graph_store, p, c1, "references")
    await _edge(db_session, graph_store, p, c2, "references")
    await _edge(db_session, graph_store, r2, c2, "implements")
    await db_session.commit()

    at1 = _by_id(await _context(db_session, graph_store, r1, 1, project_id))
    assert c1.id in at1, "depth=1 应返回直接实现的 CodeSnippet C1"
    assert p.id not in at1

    at2 = _by_id(await _context(db_session, graph_store, r1, 2, project_id))
    assert p.id in at2, "depth=2 应返回 ProjectProfile P 本身"
    assert c2.id not in at2, "depth=2 不得经由 P 扩散到 C2"

    for depth in (3, 5):
        got = _by_id(await _context(db_session, graph_store, r1, depth, project_id))
        assert p.id in got, f"depth={depth} 仍应返回 P 本身"
        assert c1.id in got
        assert c2.id not in got, f"depth={depth} 不得经由 P 返回同项目资产 C2"
        assert r2.id not in got, f"depth={depth} 不得经由 P/C2 返回 R2"


async def test_scenario_b_profile_as_direct_neighbor_is_not_traversed(
    db_session, graph_store, knowledge_helpers
):
    """场景 B：R1-references->P-references->C2 —— P 在 depth=1 返回，C2 不得经 P 返回。"""
    project_id, system_id = uuid.uuid4(), uuid.uuid4()
    r1 = await _node(db_session, graph_store, project_id, "Requirement", "R1", knowledge_helpers, system_id)
    p = await _node(db_session, graph_store, project_id, "ProjectProfile", "P", knowledge_helpers)
    c2 = await _node(db_session, graph_store, project_id, "CodeSnippet", "C2", knowledge_helpers)

    await _edge(db_session, graph_store, r1, p, "references")
    await _edge(db_session, graph_store, p, c2, "references")
    await db_session.commit()

    at1 = _by_id(await _context(db_session, graph_store, r1, 1, project_id))
    assert p.id in at1, "P 是直接邻居，depth=1 必须返回"

    at2 = _by_id(await _context(db_session, graph_store, r1, 2, project_id))
    assert p.id in at2
    assert c2.id not in at2, "C2 不能经由直接邻居画像在 depth=2 被扩散返回"


async def test_scenario_c_normal_semantic_chain_unaffected(
    db_session, graph_store, knowledge_helpers
):
    """场景 C：Requirement→CodeSnippet→Solution→DesignIntent 正常链保持原深度/边类型。"""
    project_id, system_id = uuid.uuid4(), uuid.uuid4()
    req = await _node(db_session, graph_store, project_id, "Requirement", "Req", knowledge_helpers, system_id)
    code = await _node(db_session, graph_store, project_id, "CodeSnippet", "Code", knowledge_helpers)
    sol = await _node(db_session, graph_store, project_id, "Solution", "Sol", knowledge_helpers)
    intent = await _node(db_session, graph_store, project_id, "DesignIntent", "Intent", knowledge_helpers)

    await _edge(db_session, graph_store, req, code, "implements")
    await _edge(db_session, graph_store, code, sol, "realized_by")
    await _edge(db_session, graph_store, sol, intent, "embodies")
    await db_session.commit()

    at3 = _by_id(await _context(db_session, graph_store, req, 3, project_id))
    assert at3[code.id].graph_depth == 1
    assert at3[code.id].edge_types == ["implements"]
    assert at3[sol.id].graph_depth == 2
    assert at3[sol.id].edge_types == ["implements", "realized_by"]
    assert at3[intent.id].graph_depth == 3
    assert at3[intent.id].edge_types == ["implements", "realized_by", "embodies"]

    # depth=2 时 DesignIntent 尚不可达，前两跳语义不变
    at2 = _by_id(await _context(db_session, graph_store, req, 2, project_id))
    assert at2[code.id].graph_depth == 1
    assert at2[sol.id].graph_depth == 2
    assert intent.id not in at2


async def test_scenario_d_direct_references_still_returns_asset(
    db_session, graph_store, knowledge_helpers
):
    """场景 D：R1-references->Asset —— 直接 references 不受影响，Asset 仍返回。"""
    project_id, system_id = uuid.uuid4(), uuid.uuid4()
    r1 = await _node(db_session, graph_store, project_id, "Requirement", "R1", knowledge_helpers, system_id)
    asset = await _node(db_session, graph_store, project_id, "CodeSnippet", "Asset", knowledge_helpers)

    await _edge(db_session, graph_store, r1, asset, "references")
    await db_session.commit()

    at1 = _by_id(await _context(db_session, graph_store, r1, 1, project_id))
    assert asset.id in at1, "直接 references 的资产必须返回（不得全局禁用 references）"
    assert at1[asset.id].graph_depth == 1
    assert at1[asset.id].edge_types == ["references"]


async def test_scenario_e_illegal_short_path_does_not_shadow_legal_long_path(
    db_session, graph_store, knowledge_helpers
):
    """场景 E：X 经 P 2 跳可达（非法），同时存在不经过 P 的 3 跳合法路径。

    必须通过合法长路径返回 X（depth=3，合法 edge_types），不得因非法短路径
    先到达就把 X 永久标记已访问而丢弃。
    """
    project_id, system_id = uuid.uuid4(), uuid.uuid4()
    r = await _node(db_session, graph_store, project_id, "Requirement", "R", knowledge_helpers, system_id)
    p = await _node(db_session, graph_store, project_id, "ProjectProfile", "P", knowledge_helpers)
    x = await _node(db_session, graph_store, project_id, "CodeSnippet", "X", knowledge_helpers)
    c1 = await _node(db_session, graph_store, project_id, "CodeSnippet", "C1", knowledge_helpers)
    c2 = await _node(db_session, graph_store, project_id, "CodeSnippet", "C2", knowledge_helpers)

    # 非法短路径：R -references-> P -references-> X（2 跳）
    await _edge(db_session, graph_store, r, p, "references")
    await _edge(db_session, graph_store, p, x, "references")
    # 合法长路径：R -implements-> C1 -depends_on-> C2 -references-> X（3 跳）
    await _edge(db_session, graph_store, r, c1, "implements")
    await _edge(db_session, graph_store, c1, c2, "depends_on")
    await _edge(db_session, graph_store, c2, x, "references")
    await db_session.commit()

    at2 = _by_id(await _context(db_session, graph_store, r, 2, project_id))
    assert x.id not in at2, "depth=2 时 X 只能经画像到达，必须不可见"

    at3 = _by_id(await _context(db_session, graph_store, r, 3, project_id))
    assert x.id in at3, "depth=3 时 X 必须经合法长路径返回"
    assert at3[x.id].graph_depth == 3
    assert at3[x.id].edge_types == ["implements", "depends_on", "references"]


async def test_scenario_f_independent_legal_path_wins_shortest(
    db_session, graph_store, knowledge_helpers
):
    """场景 F：Y 既经 P 可达，也有不经过 P 的合法路径 —— 用最短合法路径返回。"""
    project_id, system_id = uuid.uuid4(), uuid.uuid4()
    r = await _node(db_session, graph_store, project_id, "Requirement", "R", knowledge_helpers, system_id)
    p = await _node(db_session, graph_store, project_id, "ProjectProfile", "P", knowledge_helpers)
    y = await _node(db_session, graph_store, project_id, "CodeSnippet", "Y", knowledge_helpers)
    c1 = await _node(db_session, graph_store, project_id, "CodeSnippet", "C1", knowledge_helpers)

    # 画像路径：R -references-> P -references-> Y（2 跳，非法）
    await _edge(db_session, graph_store, r, p, "references")
    await _edge(db_session, graph_store, p, y, "references")
    # 合法路径：R -implements-> C1 -realized_by-> Y（2 跳）
    await _edge(db_session, graph_store, r, c1, "implements")
    await _edge(db_session, graph_store, c1, y, "realized_by")
    await db_session.commit()

    at2 = _by_id(await _context(db_session, graph_store, r, 2, project_id))
    assert p.id in at2
    assert y.id in at2, "Y 有合法路径，必须返回"
    assert at2[y.id].graph_depth == 2
    assert at2[y.id].edge_types == ["implements", "realized_by"], (
        "必须走合法路径的 edge_types，而不是经过画像的 references/references"
    )
