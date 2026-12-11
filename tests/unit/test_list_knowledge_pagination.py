"""list_knowledge 分页 truncated 语义测试（无 DB）。"""

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastmcp import FastMCP

from mem_lake.gateway.tools import search_tools


def _node():
    return SimpleNamespace(
        id=uuid.uuid4(),
        type="Requirement",
        title="需求",
        status="approved",
        version=1,
        created_at=datetime.now(timezone.utc),
        created_by="ak_pm",
        tags=[],
    )


@pytest.mark.asyncio
async def test_list_knowledge_truncated_uses_limit_plus_one(monkeypatch):
    @asynccontextmanager
    async def fake_session():
        yield object()

    seen: dict = {}

    async def fake_list(_session, **kwargs):
        seen.update(kwargs)
        return [_node(), _node(), _node()]

    monkeypatch.setattr(search_tools, "readonly_session", fake_session)
    monkeypatch.setattr(search_tools, "list_nodes_by_project", fake_list)
    monkeypatch.setattr(search_tools, "validate_project_access", lambda _pid: None)

    mcp = FastMCP(name="test")
    search_tools.register_search_tools(mcp)
    tool = await mcp.get_tool("list_knowledge")
    out = await tool.fn(
        project_id=uuid.uuid4(),
        node_type=None,
        status="approved",
        limit=2,
        offset=0,
    )

    assert seen["limit"] == 3, "必须多取 1 条才能准确判断是否还有下一页"
    assert out.truncated is True
    assert len(out.nodes) == 2
