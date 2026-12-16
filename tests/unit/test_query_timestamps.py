"""查询工具时间戳出参：created_at / updated_at 与排序参数透传。

覆盖：
- list_requirements 每条返回 created_at/updated_at（UTC），updated_at 无更新时回退 created_at；
- list_requirements order_by/order 透传到 repository；
- get_requirement_context 的 requirement 字典带 created_at/updated_at；
- get_node_info 的 found=true 结果带 created_at/updated_at。
"""

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastmcp import FastMCP

from mem_lake.gateway.tools import query_tools


def _requirement_node(
    *,
    node_id: uuid.UUID,
    key: str,
    created_at: datetime,
    title: str = "需求",
):
    return SimpleNamespace(
        id=node_id,
        title=title,
        properties={"priority": "P2", "module": "收费", "source_doc": "a.md"},
        requirement_key=key,
        created_at=created_at,
    )


@asynccontextmanager
async def _fake_session():
    yield object()


@pytest.mark.asyncio
async def test_list_requirements_includes_timestamps_and_forwards_order(monkeypatch):
    """每条带 UTC created_at/updated_at；无 update 审计时 updated_at=created_at。"""
    node_updated = _requirement_node(
        node_id=uuid.uuid4(),
        key="SYS-0001",
        created_at=datetime(2026, 1, 1, 0, 0, 1),
    )
    node_untouched = _requirement_node(
        node_id=uuid.uuid4(),
        key="SYS-0002",
        created_at=datetime(2026, 1, 1, 0, 0, 2),
    )
    captured: dict = {}
    update_at = datetime(2026, 1, 2, 3, 4, 5)

    async def fake_repo(_session, **kwargs):
        captured.update(kwargs)
        return [node_updated, node_untouched], 2

    async def fake_last_updates(_session, node_ids):
        assert set(node_ids) == {node_updated.id, node_untouched.id}
        return {node_updated.id: update_at}

    monkeypatch.setattr(
        query_tools,
        "resolve_and_validate_scope",
        lambda project_id, system_id: (project_id, system_id),
    )
    monkeypatch.setattr(query_tools, "readonly_session", _fake_session)
    monkeypatch.setattr(query_tools, "list_requirements_repo", fake_repo)
    monkeypatch.setattr(query_tools, "get_last_update_times", fake_last_updates)

    mcp = FastMCP(name="timestamps-test")
    query_tools.register_query_tools(mcp)
    tool = await mcp.get_tool("list_requirements")

    out = await tool.fn(
        project_id=uuid.uuid4(),
        system_id=None,
        module=None,
        source_doc_prefix=None,
        tags=None,
        tags_op="all",
        requirement_key=None,
        external_id=None,
        fields=None,
        order_by="updated_at",
        order="desc",
        limit=2,
        offset=0,
    )

    assert captured["order_by"] == "updated_at"
    assert captured["order"] == "desc"
    assert out.items[0].created_at == datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc)
    assert out.items[0].updated_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert out.items[1].created_at == datetime(2026, 1, 1, 0, 0, 2, tzinfo=timezone.utc)
    assert out.items[1].updated_at == out.items[1].created_at


@pytest.mark.asyncio
async def test_list_requirements_keeps_timestamps_when_fields_trimmed(monkeypatch):
    """fields 裁剪可选维度时，created_at/updated_at 仍恒回。"""
    node = _requirement_node(
        node_id=uuid.uuid4(),
        key="SYS-0003",
        created_at=datetime(2026, 1, 3, 0, 0, 0),
    )

    async def fake_repo(_session, **kwargs):
        return [node], 1

    async def fake_last_updates(_session, node_ids):
        return {}

    monkeypatch.setattr(
        query_tools,
        "resolve_and_validate_scope",
        lambda project_id, system_id: (project_id, system_id),
    )
    monkeypatch.setattr(query_tools, "readonly_session", _fake_session)
    monkeypatch.setattr(query_tools, "list_requirements_repo", fake_repo)
    monkeypatch.setattr(query_tools, "get_last_update_times", fake_last_updates)

    mcp = FastMCP(name="timestamps-fields-test")
    query_tools.register_query_tools(mcp)
    tool = await mcp.get_tool("list_requirements")

    out = await tool.fn(
        project_id=uuid.uuid4(),
        system_id=None,
        module=None,
        source_doc_prefix=None,
        tags=None,
        tags_op="all",
        requirement_key=None,
        external_id=None,
        fields=["module"],
        order_by="requirement_key",
        order="asc",
        limit=1,
        offset=0,
    )

    item = out.items[0]
    assert item.module == "收费"
    assert item.created_at == datetime(2026, 1, 3, tzinfo=timezone.utc)
    assert item.updated_at == item.created_at


@pytest.mark.asyncio
async def test_get_requirement_context_includes_timestamps(monkeypatch):
    """requirement 字典带 created_at/updated_at（UTC ISO）。"""
    requirement_id = uuid.uuid4()
    node = SimpleNamespace(
        id=requirement_id,
        title="需求",
        content="正文",
        type="Requirement",
        project_id=uuid.uuid4(),
        system_id=uuid.uuid4(),
        status="approved",
        version=1,
        tags=[],
        requirement_key="SYS-0004",
        created_at=datetime(2026, 1, 4, 0, 0, 0),
    )

    async def fake_get_node(_session, _node_id):
        return node

    async def fake_last_updates(_session, node_ids):
        assert node_ids == [requirement_id]
        return {requirement_id: datetime(2026, 1, 5, 0, 0, 0)}

    class FakeGraphSearcher:
        def __init__(self, _store):
            pass

        async def context_traverse(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(query_tools, "readonly_session", _fake_session)
    monkeypatch.setattr(query_tools, "get_node", fake_get_node)
    monkeypatch.setattr(query_tools, "get_last_update_times", fake_last_updates)
    monkeypatch.setattr(query_tools, "GraphSearcher", FakeGraphSearcher)
    monkeypatch.setattr(query_tools, "validate_project_access", lambda _pid: None)
    monkeypatch.setattr(
        query_tools,
        "get_lifespan_context",
        lambda: SimpleNamespace(graph_store=object()),
    )

    mcp = FastMCP(name="context-timestamps-test")
    query_tools.register_query_tools(mcp)
    tool = await mcp.get_tool("get_requirement_context")

    out = await tool.fn(requirement_id=requirement_id, depth=1, limit=10)

    assert out.requirement is not None
    assert out.requirement["created_at"] == datetime(
        2026, 1, 4, tzinfo=timezone.utc
    )
    assert out.requirement["updated_at"] == datetime(
        2026, 1, 5, tzinfo=timezone.utc
    )
    # MCP wire 输出统一为带 Z 的 UTC ISO 8601
    dumped = out.model_dump(mode="json")
    assert dumped["requirement"]["created_at"] == "2026-01-04T00:00:00Z"
    assert dumped["requirement"]["updated_at"] == "2026-01-05T00:00:00Z"


@pytest.mark.asyncio
async def test_get_node_info_includes_timestamps(monkeypatch):
    """found=true 时返回 created_at/updated_at（UTC）。"""
    node_id = uuid.uuid4()
    node = SimpleNamespace(
        id=node_id,
        type="Requirement",
        title="需求",
        status="approved",
        is_deleted=False,
        project_id=None,
        system_id=uuid.uuid4(),
        requirement_key="SYS-0005",
        created_at=datetime(2026, 1, 6, 0, 0, 0),
    )

    async def fake_get_node(_session, _node_id, **_kwargs):
        return node

    async def fake_last_updates(_session, node_ids):
        assert node_ids == [node_id]
        return {node_id: datetime(2026, 1, 7, 0, 0, 0)}

    monkeypatch.setattr(query_tools, "readonly_session", _fake_session)
    monkeypatch.setattr(query_tools, "get_node", fake_get_node)
    monkeypatch.setattr(query_tools, "get_last_update_times", fake_last_updates)
    monkeypatch.setattr(query_tools, "validate_system_access", lambda _sid: None)

    mcp = FastMCP(name="node-info-timestamps-test")
    query_tools.register_query_tools(mcp)
    tool = await mcp.get_tool("get_node_info")

    out = await tool.fn(node_id=node_id)

    assert out.found is True
    assert out.created_at == datetime(2026, 1, 6, tzinfo=timezone.utc)
    assert out.updated_at == datetime(2026, 1, 7, tzinfo=timezone.utc)
