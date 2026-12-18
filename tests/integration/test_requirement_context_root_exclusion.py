"""需求上下文根节点排除回归：回环终点不得把根需求放入关联节点。

图遍历允许非零长度回环，因此根节点可能成为 AGE 路径终点。需求上下文的
related_nodes 只应包含其他节点；其他 Requirement 的合法关联不受影响。
集成测试仅使用 memlake_test 和合成数据。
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
):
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
        system_id=uuid.uuid4(),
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
    results = await GraphSearcher(graph_store).context_traverse(
        db_session,
        root.id,
        depth=depth,
        filters=FilterSpec(project_id=project_id),
    )
    return {result.node_id: result for result in results}


async def test_three_hop_cycle_does_not_return_root(
    db_session, graph_store, knowledge_helpers
):
    """R→C1→C2→R：根在修复前于 depth=3 出现，修复后始终排除。"""
    project_id = uuid.uuid4()
    root = await _node(
        db_session, graph_store, project_id, "Requirement", "Root", knowledge_helpers
    )
    c1 = await _node(
        db_session, graph_store, project_id, "CodeSnippet", "C1", knowledge_helpers
    )
    c2 = await _node(
        db_session, graph_store, project_id, "CodeSnippet", "C2", knowledge_helpers
    )
    await _edge(db_session, graph_store, root, c1, "implements")
    await _edge(db_session, graph_store, c1, c2, "depends_on")
    await _edge(db_session, graph_store, c2, root, "references")
    await db_session.commit()

    for depth in (3, 5):
        results = await _context(db_session, graph_store, root, depth, project_id)
        assert root.id not in results, f"depth={depth} 不得把回环根节点放入关联节点"
        assert results[c1.id].graph_depth == 1
        assert results[c1.id].edge_types == ["implements"]
        # references 为无向边，C2 也是根的直接邻居，最短深度为 1。
        assert results[c2.id].graph_depth == 1
        assert results[c2.id].edge_types == ["references"]


async def test_four_hop_cycle_does_not_return_root(
    db_session, graph_store, knowledge_helpers
):
    """R→Code→Solution→Intent→R：四跳回环同样不得返回根节点。"""
    project_id = uuid.uuid4()
    root = await _node(
        db_session, graph_store, project_id, "Requirement", "Root", knowledge_helpers
    )
    code = await _node(
        db_session, graph_store, project_id, "CodeSnippet", "Code", knowledge_helpers
    )
    solution = await _node(
        db_session, graph_store, project_id, "Solution", "Solution", knowledge_helpers
    )
    intent = await _node(
        db_session, graph_store, project_id, "DesignIntent", "Intent", knowledge_helpers
    )
    await _edge(db_session, graph_store, root, code, "implements")
    await _edge(db_session, graph_store, code, solution, "realized_by")
    await _edge(db_session, graph_store, solution, intent, "embodies")
    await _edge(db_session, graph_store, intent, root, "references")
    await db_session.commit()

    results = await _context(db_session, graph_store, root, 4, project_id)
    assert root.id not in results, "depth=4 不得把四跳回环根节点放入关联节点"
    assert results[code.id].graph_depth == 1
    assert results[solution.id].graph_depth == 2
    # Intent 经 references 直接连接根，不能按四环位置误算为 depth=3。
    assert results[intent.id].graph_depth == 1
    assert results[intent.id].edge_types == ["references"]

    at5 = await _context(db_session, graph_store, root, 5, project_id)
    assert root.id not in at5


async def test_related_requirement_remains_when_root_is_excluded(
    db_session, graph_store, knowledge_helpers
):
    """只排除根 UUID，不得误删经真实关系到达的其他 Requirement。"""
    project_id = uuid.uuid4()
    root = await _node(
        db_session, graph_store, project_id, "Requirement", "Root", knowledge_helpers
    )
    related = await _node(
        db_session, graph_store, project_id, "Requirement", "Related", knowledge_helpers
    )
    code = await _node(
        db_session, graph_store, project_id, "CodeSnippet", "Code", knowledge_helpers
    )
    await _edge(db_session, graph_store, root, related, "relates_to")
    await _edge(db_session, graph_store, related, code, "implements")
    await _edge(db_session, graph_store, code, root, "references")
    await db_session.commit()

    results = await _context(db_session, graph_store, root, 3, project_id)
    assert root.id not in results
    assert related.id in results, "其他 Requirement 的真实关联必须保留"
    assert results[related.id].graph_depth == 1
    assert results[related.id].edge_types == ["relates_to"]
    # Code 同时经 references 直接连接根，最短路径为 depth=1。
    assert results[code.id].graph_depth == 1
    assert results[code.id].edge_types == ["references"]
