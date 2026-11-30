"""工具契约快照：注册工具名与数量必须与文档/角色工具集一致。"""

import pytest
from fastmcp import FastMCP

from mem_lake.gateway.tools import register_all_tools

EXPECTED_TOOL_NAMES = {
    "analyze_impact_scope",
    "bind_requirement_to_project",
    "check_requirement_conflicts",
    "create_access_key",
    "generate_rule_edges",
    "get_graph_quality_report",
    "get_graph_stats",
    "get_node_info",
    "get_project_info",
    "get_reindex_status",
    "get_requirement_context",
    "get_requirement_graph",
    "get_skill",
    "get_submission",
    "list_access_keys",
    "list_knowledge",
    "list_requirements",
    "manage_project_profile",
    "manage_system",
    "publish_requirement",
    "publish_requirements",
    "query_audit_log",
    "reindex_project_vectors",
    "review_approve",
    "review_auto_process",
    "review_batch_detail",
    "review_pending_list",
    "review_reject",
    "review_submission",
    "revoke_access_key",
    "rotate_access_key",
    "search_code_snippets",
    "search_similar_requirements",
    "set_access_key_mode",
    "submit_dev_artifacts",
    "update_access_key_scope",
    "update_node",
    "update_requirement_relations",
    "update_requirements",
    "validate_requirements",
}


@pytest.mark.asyncio
async def test_registered_tool_surface_is_stable():
    mcp = FastMCP(name="contract")
    register_all_tools(mcp)
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names == EXPECTED_TOOL_NAMES
    assert len(names) == 40
