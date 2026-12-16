"""MCP 出参紧凑序列化契约（无 DB）。"""

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from pydantic import TypeAdapter

from mem_lake.gateway.tools._shared import WriteToolOutput
from mem_lake.gateway.tools.manage_tools import ReindexOutput, ReindexStatusOutput
from mem_lake.gateway.tools.query_tools import (
    GetProjectInfoOutput,
    NodeInfoOutput,
    RequirementContextOutput,
    RequirementListItem,
    _to_project_info,
)
from mem_lake.gateway.tools.review_tools import ReviewBatchDetailOutput
from mem_lake.gateway.tools.search_tools import HybridSearchOutput, SearchItemOutput


def _dump(model):
    return TypeAdapter(type(model)).dump_python(model, mode="json")


def test_requirement_list_item_serializes_only_explicit_fields():
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    item = RequirementListItem(
        node_id=uuid.uuid4(),
        title="仅保留标识",
        created_at=ts,
        updated_at=ts,
    )

    # node_id/title/created_at/updated_at 为恒回字段；未显式传入的可选字段不出现
    assert set(_dump(item)) == {
        "node_id",
        "title",
        "created_at",
        "updated_at",
    }


def test_strict_write_omits_inapplicable_null_fields():
    out = WriteToolOutput(
        batch_id=uuid.uuid4(),
        status="pending_review",
        submitted_at=datetime.now(timezone.utc),
        item_count=1,
        mode="strict",
    )

    dumped = _dump(out)

    assert dumped["status"] == "pending_review"
    assert dumped["mode"] == "strict"
    assert dumped["item_count"] == 1
    assert "decision" not in dumped
    assert "conflict_hint" not in dumped
    assert "created" not in dumped
    assert "affected" not in dumped


def test_search_output_preserves_computed_required_and_explicit_false_values():
    item = SearchItemOutput(
        node_id=uuid.uuid4(),
        title="纯全文命中",
        content="摘要",
        node_type="Requirement",
        score=None,
        vector_ready=False,
        source="fulltext",
    )
    out = HybridSearchOutput(
        query="查询",
        fused=[item],
        candidates_total=0,
        truncated=False,
        degraded=False,
    )

    dumped = _dump(out)

    assert dumped["returned"] == 1
    assert dumped["fused"][0]["score"] is None
    assert dumped["fused"][0]["vector_ready"] is False
    assert dumped["candidates_total"] == 0
    assert dumped["truncated"] is False
    assert dumped["degraded"] is False
    assert "degraded_reason" not in dumped
    assert "vector_score" not in dumped["fused"][0]


def test_project_info_keeps_assigned_system_meta_and_has_profile():
    project_id = uuid.uuid4()
    node = SimpleNamespace(
        project_id=project_id,
        properties={"name": "项目"},
        title="项目",
        content="描述",
        tags=[],
        created_at=datetime.now(timezone.utc),
    )
    project = _to_project_info(node)
    project.system_ids = ["sys-1"]
    project.system_names = ["系统"]
    project.system_codes = [None]
    out = GetProjectInfoOutput(action="get", project=project)

    dumped = _dump(out)

    assert dumped["project"]["has_profile"] is True
    assert dumped["project"]["system_ids"] == ["sys-1"]
    assert dumped["project"]["system_names"] == ["系统"]
    assert dumped["project"]["system_codes"] == [None]
    assert "profile" not in dumped["project"]
    assert "projects" not in dumped
    assert "scope" not in dumped


def test_core_nullable_fields_remain_explicitly_present():
    node_id = uuid.uuid4()
    node = NodeInfoOutput(
        node_id=node_id,
        found=False,
        project_id=None,
        system_id=None,
        hint="不存在",
    )
    project = GetProjectInfoOutput(
        action="get", project=None, reason="no_profile"
    )
    context = RequirementContextOutput(
        requirement_id=node_id, requirement=None, related_nodes=[], total=0
    )
    review = ReviewBatchDetailOutput(
        batch_id=node_id,
        project_id=None,
        batch_type="update_node",
        submitted_by="ak_pm",
        submitter_role="pm",
        summary="悬浮更新",
        status="pending_review",
        submitted_at=datetime.now(timezone.utc),
        items=[],
    )
    reindex = ReindexOutput(
        project_id=None, task_id=node_id, reindexed=0, status="pending"
    )
    reindex_status = ReindexStatusOutput(
        task_id=node_id, project_id=None, status="pending"
    )

    assert _dump(node)["project_id"] is None
    assert _dump(node)["system_id"] is None
    assert _dump(project)["project"] is None
    assert _dump(context)["requirement"] is None
    assert _dump(review)["project_id"] is None
    assert _dump(reindex)["project_id"] is None
    assert _dump(reindex_status)["project_id"] is None


@pytest.mark.asyncio
async def test_fastmcp_structured_and_text_results_are_both_compact():
    mcp = FastMCP(name="compact-test")

    @mcp.tool
    def compact_item() -> RequirementListItem:
        ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        return RequirementListItem(
            node_id=uuid.UUID(int=1),
            title="仅保留标识",
            created_at=ts,
            updated_at=ts,
        )

    async with Client(mcp) as client:
        result = await client.call_tool("compact_item", {})

    assert result.structured_content is not None
    expected = {"node_id", "title", "created_at", "updated_at"}
    assert set(result.structured_content) == expected
    text = "".join(getattr(block, "text", "") for block in result.content)
    assert set(json.loads(text)) == expected


@pytest.mark.asyncio
async def test_search_mcp_contract_has_no_timing_fields():
    """内部观测不得改变检索工具的 structured/text 出参契约。"""
    mcp = FastMCP(name="search-timing-contract-test")

    @mcp.tool
    def search_contract() -> HybridSearchOutput:
        return HybridSearchOutput(
            query="synthetic query",
            fused=[],
            candidates_total=0,
            truncated=False,
            degraded=False,
        )

    async with Client(mcp) as client:
        result = await client.call_tool("search_contract", {})

    assert result.structured_content is not None
    text = "".join(getattr(block, "text", "") for block in result.content)
    for payload in (result.structured_content, json.loads(text)):
        assert "duration_ms" not in payload
        assert "timing_ms" not in payload
        assert "search_timing_ms" not in payload
