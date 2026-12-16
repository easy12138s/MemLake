"""Schema、列表与图结果规模控制（无 DB）。"""

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastmcp import FastMCP
from pydantic import BaseModel, Field, TypeAdapter

from mem_lake.gateway import middleware as gateway_middleware
from mem_lake.gateway.tools import query_tools, review_tools, search_tools
from mem_lake.gateway.tools.search_tools import SearchItemOutput
from mem_lake.search.fusion import SearchResult


@pytest.mark.asyncio
async def test_schema_middleware_compacts_only_output_schema():
    class DemoOutput(BaseModel):
        note: str | None = Field(default=None, description="输出说明" * 30)

    mcp = FastMCP(name="schema-test")

    @mcp.tool
    def demo(
        value: str | None = Field(default=None, description="输入说明" * 30),
    ) -> DemoOutput:
        return DemoOutput(note=value)

    tool = await mcp.get_tool("demo")
    original_input = json.dumps(tool.parameters, ensure_ascii=False)
    middleware = gateway_middleware.ToolSchemaCompactionMiddleware(
        max_description_length=30
    )

    async def call_next(_context):
        return [tool]

    result = await middleware.on_list_tools(SimpleNamespace(), call_next)

    compacted = result[0].output_schema
    description = compacted["properties"]["note"]["description"]
    assert len(description) == 30
    assert "default" not in compacted["properties"]["note"]
    assert json.dumps(result[0].parameters, ensure_ascii=False) == original_input
    assert "default" in tool.output_schema["properties"]["note"]


def test_search_item_fields_control_final_serialized_keys():
    result = SearchResult(
        node_id=uuid.uuid4(),
        title="标题",
        content="摘要",
        node_type="Requirement",
        score=0.4,
        source="fused",
        properties={"large": "x" * 100},
        tags=["tag"],
    )

    out = search_tools._to_search_item_output(
        result, vector_score=0.4, vector_ready=True, fields=("content",)
    )
    dumped = TypeAdapter(SearchItemOutput).dump_python(out, mode="json")

    assert set(dumped) == {
        "node_id",
        "title",
        "node_type",
        "score",
        "vector_ready",
        "content",
    }


def _pending_batch():
    return SimpleNamespace(
        id=uuid.uuid4(),
        project_id=None,
        batch_type="publish_requirement",
        submission_id=None,
        submitted_by="ak_pm",
        submitted_at=datetime.now(timezone.utc),
        summary="摘要",
    )


@pytest.mark.asyncio
async def test_review_pending_list_uses_limit_plus_one_for_has_more(monkeypatch):
    seen = {}

    @asynccontextmanager
    async def fake_session():
        yield None

    async def fake_list(_session, **kwargs):
        seen.update(kwargs)
        return [_pending_batch(), _pending_batch()]

    monkeypatch.setattr(review_tools, "readonly_session", fake_session)
    monkeypatch.setattr(review_tools, "list_pending_batches", fake_list)
    mcp = FastMCP(name="pending-test")
    review_tools.register_review_tools(mcp)
    tool = await mcp.get_tool("review_pending_list")

    out = await tool.fn(project_id=None, submission_id=None, limit=1, offset=0)

    assert seen["limit"] == 2
    assert len(out.batches) == 1
    assert out.returned == 1
    assert out.has_more is True


@pytest.mark.asyncio
async def test_audit_log_uses_limit_plus_one_for_has_more(monkeypatch):
    seen = {}

    @asynccontextmanager
    async def fake_session():
        yield None

    def log():
        return SimpleNamespace(
            id=uuid.uuid4(),
            actor="ak_admin",
            actor_name=None,
            action="write",
            target_type="node",
            target_id=None,
            detail={},
            created_at=datetime.now(timezone.utc),
        )

    async def fake_query(_session, **kwargs):
        seen.update(kwargs)
        return [log(), log()]

    monkeypatch.setattr(query_tools, "readonly_session", fake_session)
    monkeypatch.setattr(query_tools, "query_audit_logs", fake_query)
    mcp = FastMCP(name="audit-test")
    query_tools.register_query_tools(mcp)
    tool = await mcp.get_tool("query_audit_log")

    out = await tool.fn(
        project_id=None,
        actor=None,
        action=None,
        target_type=None,
        target_id=None,
        start_time=None,
        end_time=None,
        limit=1,
        offset=0,
    )

    assert seen["limit"] == 2
    assert len(out.logs) == 1
    assert out.returned == 1
    assert out.has_more is True


def _graph_result(node_id):
    return SearchResult(
        node_id=node_id,
        title="关联",
        content="摘要",
        node_type="CodeSnippet",
        score=None,
        source="graph",
        properties={},
        tags=[],
        edge_types=["implements"],
        graph_depth=1,
    )


@pytest.mark.asyncio
async def test_requirement_context_limits_related_nodes(monkeypatch):
    requirement_id = uuid.uuid4()
    node = SimpleNamespace(
        id=requirement_id,
        title="需求",
        content="正文",
        type="Requirement",
        project_id=None,
        system_id=None,
        status="approved",
        version=1,
        tags=[],
        requirement_key="SYS-1",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    @asynccontextmanager
    async def fake_session():
        yield None

    async def fake_get_node(_session, _node_id):
        return node

    async def fake_last_updates(_session, _node_ids):
        return {}

    class FakeGraphSearcher:
        def __init__(self, _store):
            pass

        async def context_traverse(self, *_args, **_kwargs):
            return [_graph_result(uuid.uuid4()), _graph_result(uuid.uuid4())]

    monkeypatch.setattr(query_tools, "readonly_session", fake_session)
    monkeypatch.setattr(query_tools, "get_node", fake_get_node)
    monkeypatch.setattr(query_tools, "get_last_update_times", fake_last_updates)
    monkeypatch.setattr(query_tools, "GraphSearcher", FakeGraphSearcher)
    monkeypatch.setattr(
        query_tools, "get_lifespan_context", lambda: SimpleNamespace(graph_store=object())
    )
    mcp = FastMCP(name="context-test")
    query_tools.register_query_tools(mcp)
    tool = await mcp.get_tool("get_requirement_context")

    out = await tool.fn(requirement_id=requirement_id, depth=2, limit=1)

    assert out.total == 2
    assert out.returned == 1
    assert out.has_more is True
    assert len(out.related_nodes) == 1


@pytest.mark.asyncio
async def test_impact_scope_limits_each_section(monkeypatch):
    @asynccontextmanager
    async def fake_session():
        yield None

    class FakeGraphSearcher:
        async def impact_analysis(self, *_args, **_kwargs):
            return {
                "requirement": None,
                "codes": [{"project_id": "p1"}, {"project_id": "p2"}],
                "dependencies": [],
                "solutions": [],
                "design_intents": [],
                "pitfalls": [],
            }

    async def fake_get_node(*_args):
        return None

    async def fake_visible(*_args, **_kwargs):
        return True

    monkeypatch.setattr(search_tools, "readonly_session", fake_session)
    monkeypatch.setattr(search_tools, "get_node", fake_get_node)
    monkeypatch.setattr(search_tools, "is_node_visible", fake_visible)
    monkeypatch.setattr(search_tools, "get_current_role", lambda: "admin")
    monkeypatch.setattr(search_tools, "get_current_project_scope", list)
    monkeypatch.setattr(search_tools, "get_current_system_scope", list)
    monkeypatch.setattr(
        search_tools, "get_lifespan_context", lambda: SimpleNamespace(graph_store=object())
    )
    monkeypatch.setattr(
        search_tools, "_get_graph_searcher", lambda _ctx: FakeGraphSearcher()
    )
    mcp = FastMCP(name="impact-test")
    search_tools.register_search_tools(mcp)
    tool = await mcp.get_tool("analyze_impact_scope")

    out = await tool.fn(
        requirement_id=uuid.uuid4(),
        project_id=None,
        max_depth=5,
        max_items_per_section=1,
    )

    assert len(out.codes) == 1
    assert out.truncated_sections == ["codes"]
