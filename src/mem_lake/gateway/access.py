"""Requirement 对调用者可见性的唯一判定函数。

统一口径，供以下四处调用，避免口径漂移：
1. write_tools._validate_dev_artifacts（dev 引用悬浮/跨项目需求）
2. write_tools._validate_requirement_refs（PM related / update_requirement_relations 引用）
3. Retrieve 侧 dev 可见过滤的组成依据（业务层组合）
4. approval/executor._resolve_ref 落边前的目标可见性复核

可见规则（决策定稿）：
- admin：恒可见
- pm：需求.system_id ∈ 调用者 system_scope，或需求.project_id ∈ 调用者 project_scope
- dev：需求.project_id ∈ project_scope；或需求.system 含调用者任一 project（system_project 反查）；
  或需求.system_id ∈ system_scope
"""


from fastmcp.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from mem_lake.knowledge.models import KnowledgeNode
from mem_lake.knowledge.repository import (
    get_system_ids_by_project,
    get_system_project_ids,
)


async def is_requirement_visible(
    session: AsyncSession,
    *,
    req_node: KnowledgeNode,
    role: str,
    project_scope: list[str],
    system_scope: list[str],
) -> bool:
    """判定 Requirement 节点对调用者（角色 + 两级 scope）是否可见。"""
    if role == "admin":
        return True

    req_project = req_node.project_id
    req_system = req_node.system_id

    if req_project is not None and str(req_project) in project_scope:
        return True

    if req_system is not None and str(req_system) in system_scope:
        return True

    # dev：需求 system 含调用者任一 project → 可见
    if role == "dev" and req_system is not None and project_scope:
        sys_projects = await get_system_project_ids(session, system_id=req_system)
        sys_projects_str = {str(pid) for pid in sys_projects}
        if sys_projects_str & set(project_scope):
            return True

    return False


async def is_node_visible(
    session: AsyncSession,
    *,
    node: KnowledgeNode,
    role: str,
    project_scope: list[str],
    system_scope: list[str],
) -> bool:
    """统一节点可见性：Requirement 复用 is_requirement_visible，资产按两级 scope。

    资产类节点（CodeSnippet/Solution/DesignIntent/Decision/Pitfall/ProjectProfile）
    没有 system_id 列，因此 system scope 通过 SystemProject 反查项目归属。
    """
    if role == "admin":
        return True

    if node.type == "Requirement":
        return await is_requirement_visible(
            session,
            req_node=node,
            role=role,
            project_scope=project_scope,
            system_scope=system_scope,
        )

    project_id = node.project_id
    if project_id is None:
        # 资产必须归属项目；无归属的防御性节点仅 admin 可见（上面已处理）。
        return False
    if str(project_id) in project_scope:
        return True
    if not system_scope:
        return False

    # system scope 覆盖该资产所属项目：项目可能挂载在多个 system 下。
    node_systems = await get_system_ids_by_project(session, project_id=project_id)
    return bool({str(sid) for sid in node_systems} & set(system_scope))


async def assert_node_visible(
    session: AsyncSession,
    *,
    node: KnowledgeNode,
    role: str,
    project_scope: list[str],
    system_scope: list[str],
    action: str = "访问",
) -> None:
    """不可见时抛 ToolError；供写工具/执行器/查询工具统一调用。"""
    if not await is_node_visible(
        session,
        node=node,
        role=role,
        project_scope=project_scope,
        system_scope=system_scope,
    ):
        raise ToolError(
            f"权限拒绝：节点 {node.id}（{node.type}）不在当前 Key 的{action}范围内"
        )
