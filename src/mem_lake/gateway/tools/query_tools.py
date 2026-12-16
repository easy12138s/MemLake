"""查询类工具：读取知识图谱内容与系统元信息（只读，不产生审批批次）。

工具职责：转发 knowledge/repository 与 audit/service 的只读查询，不写业务逻辑。

包含工具：
- list_requirements（PM/Dev/Admin）：清单式枚举需求（分页+module/source_doc 过滤）
- get_project_info（PM/Dev/Admin）：枚举/查询项目画像 + scope 自证 + 项目→system 映射
- get_requirement_context（PM/Dev/Admin）：查询需求上下文（关联节点+关系链）
- query_audit_log（Admin）：查询审计日志

设计要点：
- 全部为只读工具（READ_TOOL_ANNOTATIONS）
- 角色 RBAC 由中间件层控制，本文件不区分角色
- list_requirements 直查 repository.list_requirements（JSONB 属性过滤 + 分页 total）
- get_requirement_context 调 graph.traverse 获取需求关联节点
- query_audit_log 调 audit.service.query_audit_logs 多条件过滤

skills 分发走 MCP Resource（见 manage_tools._build_user_hint 的资源指引）；
项目画像查询由 get_project_info（action=get + include_profile）覆盖。
"""

import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mem_lake.audit.service import get_last_update_times, query_audit_logs
from mem_lake.auth.models import AccessKey
from mem_lake.errors import UserInputError
from mem_lake.gateway.dependencies import (
    get_current_project_scope,
    get_current_role,
    get_current_system_scope,
    readonly_session,
    validate_project_access,
    validate_system_access,
)
from mem_lake.gateway.tools._shared import (
    READ_TOOL_ANNOTATIONS,
    CompactOutputModel,
    ensure_utc,
    get_lifespan_context,
    resolve_and_validate_scope,
    to_tool_error,
)
from mem_lake.knowledge.models import KnowledgeNode
from mem_lake.knowledge.repository import (
    NodeNotFoundError,
    get_node,
    get_project_systems_map,
    list_project_profiles,
    list_systems,
)
from mem_lake.knowledge.repository import (
    list_requirements as list_requirements_repo,
)
from mem_lake.search.graph import GraphSearcher

if TYPE_CHECKING:
    # 仅类型标注用：_to_audit_log_item_output 接收 AuditLog ORM 对象
    from mem_lake.audit.models import AuditLog

logger = logging.getLogger("mem_lake.gateway.tools.query")


# ============================================================================
# 输出模型
# ============================================================================


class ProjectInfo(CompactOutputModel):
    """项目摘要（name/description/updated_at 为 None=scope 内但尚未建画像）。"""

    project_id: uuid.UUID = Field(description="项目 ID")
    name: str | None = Field(default=None, description="项目名（None=未建画像）")
    work_dir: str | None = Field(default=None, description="工作目录")
    repo: str | None = Field(default=None, description="仓库标识")
    description: str | None = Field(default=None, description="描述")
    tags: list[str] = Field(default=[], description="标签")
    updated_at: Any = Field(default=None, description="更新时间")
    profile: dict[str, Any] | None = Field(
        default=None, description="完整画像（include_profile=true 时）"
    )
    has_profile: bool = Field(
        default=True,
        description="false=scope 内但尚未创建画像（占位条目）——admin 可用 "
        "manage_project_profile 补建以暴露 name/work_dir/repo",
    )
    system_ids: list[str] = Field(
        default_factory=list,
        description="当前调用者可见的 system ID（include_system_meta=true 时返回；空数组=未挂载/不可见）",
    )
    system_names: list[str] = Field(
        default_factory=list,
        description="对应 system 名称，与 system_ids 同序",
    )
    system_codes: list[str | None] = Field(
        default_factory=list,
        description="对应 system code（可空），与 system_ids 同序",
    )


class VisibleSystemInfo(CompactOutputModel):
    """可见 system 摘要。"""

    system_id: str = Field(description="ID")
    name: str = Field(description="名称")
    code: str | None = Field(default=None, description="code（可空）")


class RequirementListItem(CompactOutputModel):
    """list_requirements 返回单元（条目不含正文，详情走 get_requirement_context）。"""

    node_id: uuid.UUID = Field(description="节点 ID")
    title: str = Field(description="需求标题")
    module: str | None = Field(default=None, description="模块（properties.module）")
    priority: str | None = Field(default=None, description="优先级")
    requirement_key: str | None = Field(
        default=None, description="需求主键（如 SYS-0001；悬浮未分配为 None）"
    )
    source_doc: str | None = Field(
        default=None, description="来源文档路径（存量导入的原始相对路径）"
    )
    external_id: str | None = Field(
        default=None, description="外部需求号（properties.external_id，如 Jira/ADO）"
    )
    created_at: datetime = Field(
        description="创建时间（UTC ISO 8601，首次入库事务时间）"
    )
    updated_at: datetime = Field(
        description=(
            "最后修改时间（最后一条 audit_log action='update'，含 reindex；"
            "无 update 日志时等于 created_at）"
        )
    )


class ListRequirementsOutput(CompactOutputModel):
    """list_requirements 工具出参。"""

    total: int = Field(description="命中总数（跨页不变，非本页条数）")
    limit: int = Field(description="页大小")
    offset: int = Field(description="分页偏移")
    items: list[RequirementListItem] = Field(description="需求条目列表")


class RequirementGraphNode(CompactOutputModel):  # type: ignore[misc]
    """需求关系图节点。"""

    node_id: uuid.UUID
    title: str
    requirement_key: str | None = None
    source_doc: str | None = None
    module: str | None = None
    status: str | None = None


class RequirementGraphEdge(CompactOutputModel):  # type: ignore[misc]
    """需求关系图有向边。"""

    source: uuid.UUID
    target: uuid.UUID
    edge_type: str


class RequirementGraphOutput(CompactOutputModel):  # type: ignore[misc]
    """需求关系图出参（仅需求-需求边，供批量录入后校验）。"""

    total: int
    nodes: list[RequirementGraphNode]
    edges: list[RequirementGraphEdge]


class ScopeMeta(CompactOutputModel):
    """key 可见范围自证信息（include_scope_meta=true 时返回）。"""

    scope_type: str = Field(description="范围类型：all（admin 不受限）/ scoped（受限）")
    visible_count: int = Field(description="可见项目数量")
    visible_uuids: list[str] = Field(
        default=[], description="可见项目 UUID 列表（scope_type=all 时为空）"
    )
    system_scope_type: str = Field(
        default="all", description="system 维度范围类型：all（admin）/ scoped"
    )
    visible_system_count: int = Field(default=0, description="可见 system 数量")
    visible_systems: list[VisibleSystemInfo] = Field(
        default=[], description="可见 system 列表（id+name+code）"
    )


class GetProjectInfoOutput(CompactOutputModel):
    """get_project_info 工具出参。"""

    hint: str | None = Field(
        default=None,
        description="输出级提示（如存在无画像的占位项目时引导补建）",
    )
    reason: str | None = Field(
        default=None,
        description=(
            "get 回 project=null 的原因码：no_profile=该项目未建画像（节点存在性"
            "与 system 归属请用 manage_system list 的 project_ids 核对）"
        ),
    )
    action: str = Field(description="list / get")
    scope: ScopeMeta | None = Field(
        default=None, description="仅 include_scope_meta=true 时返回"
    )
    projects: list[ProjectInfo] = Field(default=[], description="list 结果数组")
    project: ProjectInfo | None = Field(
        description="get 结果（无画像时为 null；action=get 时恒回）"
    )


class RelatedNodeOutput(CompactOutputModel):
    """关联节点项。

    edge_type 为从需求节点到该关联节点的路径边类型列表（每一跳一个），
    depth 为路径跳数（1=直接关联）。图遍历为无向，direction 无第一语义，故不提供。
    requirement_key/source_doc/status 供回执与跨节点核对，避免靠标题猜。
    """
    node_id: uuid.UUID = Field(description="节点 ID")
    title: str = Field(description="节点标题")
    content: str = Field(description="节点摘要（前 200 字符）")
    node_type: str = Field(description="节点类型")
    edge_type: list[str] = Field(
        description="关联路径上的边类型列表（从需求出发每一跳一个；无向图无方向概念）"
    )
    depth: int = Field(description="与起点的跳数距离（1=直接关联）")
    requirement_key: str | None = Field(
        default=None, description="需求主键（非 Requirement 节点为 null）"
    )
    source_doc: str | None = Field(
        default=None, description="需求来源文档（properties.source_doc）"
    )
    status: str | None = Field(
        default=None, description="节点状态（approved/archived）"
    )


def _to_related_node_output(r: Any) -> RelatedNodeOutput:
    """SearchResult（图遍历）→ 关联节点出参，透出需求核对字段。"""
    return RelatedNodeOutput(
        node_id=r.node_id,
        title=r.title,
        content=r.content,
        node_type=r.node_type,
        edge_type=r.edge_types or [],
        depth=r.graph_depth or 1,
        requirement_key=getattr(r, "requirement_key", None),
        source_doc=getattr(r, "source_doc", None),
        status=getattr(r, "status", None),
    )


class NodeInfoOutput(CompactOutputModel):  # type: ignore[misc]  # 与文件内其他 Output 模型同源的 follow-imports=skip 噪音
    """get_node_info 工具出参（按 node_id 反查归属，ISSUE-14）。"""

    node_id: uuid.UUID = Field(description="查询的节点 ID")
    found: bool = Field(description="节点是否存在（软删/不存在均为 False）")
    node_type: str | None = Field(default=None, description="节点类型（found=false 为 null）")
    title: str | None = Field(default=None, description="节点标题")
    status: str | None = Field(default=None, description="节点状态")
    is_deleted: bool | None = Field(
        default=None,
        description="是否软删除（已软删时 found=false + is_deleted=true；不存在为 null）",
    )
    project_id: uuid.UUID | None = Field(
        description="归属项目 ID（悬浮需求为 null；核心归属字段恒回）"
    )
    system_id: uuid.UUID | None = Field(
        description="归属 system 域 ID（资产类节点为 null；核心归属字段恒回）"
    )
    requirement_key: str | None = Field(default=None, description="需求主键（非需求为 null）")
    created_at: datetime | None = Field(
        default=None, description="创建时间（UTC ISO 8601；found=false 时不返回）"
    )
    updated_at: datetime | None = Field(
        default=None,
        description=(
            "最后修改时间（最后一条 audit_log action='update'，含 reindex；"
            "无 update 日志时等于 created_at；found=false 时不返回）"
        ),
    )
    hint: str | None = Field(
        default=None,
        description="found=false 时的排查指引（不存在或已软删的区分口径）",
    )


class RequirementContextOutput(CompactOutputModel):
    """get_requirement_context 工具出参。"""

    requirement_id: uuid.UUID = Field(description="需求节点 ID")
    requirement: dict[str, Any] | None = Field(
        description="需求节点详情（None 表示不存在；核心字段恒回）"
    )
    related_nodes: list[RelatedNodeOutput] = Field(
        default=[], description="关联节点列表（无严格排序，depth 字段标注跳数）"
    )
    total: int = Field(description="截断前关联节点总数")
    returned: int = Field(default=0, description="本次实际返回关联节点数")
    has_more: bool = Field(default=False, description="是否还有未返回的关联节点")


def _require_utc(value: datetime | None, field_name: str) -> datetime:
    """必填时间字段转 UTC；缺失时抛 ValueError（由工具层统一转 ToolError）。"""
    utc_value = ensure_utc(value)
    if utc_value is None:
        raise ValueError(f"节点缺少 {field_name}，无法输出时间戳")
    return utc_value


class AuditLogItemOutput(CompactOutputModel):
    """审计日志项。"""

    log_id: uuid.UUID = Field(description="日志 ID")
    actor: str = Field(description="操作者")
    actor_name: str | None = Field(
        default=None,
        description="操作者可读名称（access_key.name；未登记/非 Key actor 为 None）",
    )
    action: str = Field(
        description=(
            "操作类型：write/update/approve/reject/submit/create/revoke/rotate/"
            "update_scope/update_system_scope/update_mode/"
            "set_projects/add_projects/remove_projects/bind_keys/get/list/tool_call"
        )
    )
    target_type: str = Field(
        description="目标类型：node/edge/access_key/batch/tool"
    )
    target_id: uuid.UUID | None = Field(default=None, description="目标 ID")
    detail: dict[str, Any] = Field(default={}, description="操作详情")
    created_at: Any = Field(description="操作时间（ISO 8601）")


class QueryAuditLogOutput(CompactOutputModel):
    """query_audit_log 工具出参。"""

    logs: list[AuditLogItemOutput] = Field(description="审计日志列表")
    total: int = Field(description="返回数量（非总数；兼容字段，等同 returned）")
    returned: int = Field(default=0, description="本页实际返回日志数")
    has_more: bool = Field(default=False, description="offset 后是否还有下一页")
    limit: int = Field(description="当前分页上限")
    offset: int = Field(description="当前分页偏移")


# ============================================================================
# 工具注册
# ============================================================================


async def _get_requirement_graph_core(
    *,
    project_id: uuid.UUID | None,
    system_id: uuid.UUID | None,
    source_doc_prefix: str | None,
    limit: int,
    graph_store: Any,
) -> RequirementGraphOutput:
    """需求集合 + 集合内有向边（subgraph_edges），供批量录入后校验。"""
    async with readonly_session() as session:
        rows, total = await list_requirements_repo(
            session,
            project_id=project_id,
            system_id=system_id,
            source_doc_prefix=source_doc_prefix,
            limit=limit,
        )
        edges = (
            await graph_store.subgraph_edges(session, [r.id for r in rows])
            if rows
            else []
        )
    node_ids = {str(r.id) for r in rows}
    nodes = [
        RequirementGraphNode(
            node_id=r.id,
            title=r.title,
            requirement_key=r.requirement_key,
            source_doc=(r.properties or {}).get("source_doc"),
            module=(r.properties or {}).get("module"),
            status=r.status,
        )
        for r in rows
    ]
    edge_items: list[RequirementGraphEdge] = []
    for e in edges:
        try:
            source = uuid.UUID(str(e["source"]))
            target = uuid.UUID(str(e["target"]))
        except (ValueError, TypeError, KeyError):
            continue
        if str(source) in node_ids and str(target) in node_ids:
            edge_items.append(
                RequirementGraphEdge(
                    source=source, target=target, edge_type=str(e["edge_type"])
                )
            )
    return RequirementGraphOutput(total=total, nodes=nodes, edges=edge_items)


def register_query_tools(mcp: FastMCP) -> None:
    """注册查询类工具到 FastMCP 实例。"""

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)
    async def list_requirements(
        project_id: uuid.UUID | None = Field(
            default=None, description="归属项目 ID（与 system_id 均不传时按 Key 绑定 system 兜底）"
        ),
        system_id: uuid.UUID | None = Field(
            default=None, description="归属 system 域（枚举该系统全部需求，含悬浮）"
        ),
        module: str | None = Field(
            default=None, description="module 精确过滤（properties.module）"
        ),
        source_doc_prefix: str | None = Field(
            default=None,
            description="source_doc 前缀过滤，如 '云HIS-二期-v2.15优化-' 圈定一个批次",
        ),
        tags: list[str] | None = Field(default=None, description="标签过滤"),
        tags_op: str = Field(
            default="all", description="标签语义：all=AND（默认）/any=OR"
        ),
        requirement_key: str | None = Field(
            default=None,
            description="需求主键精确直查（如 SYS-1416），已知 key 时免翻分页",
        ),
        external_id: str | None = Field(
            default=None,
            description="外部需求号精确直查（properties.external_id，如 Jira/ADO）",
        ),
        fields: list[str] | None = Field(
            default=None,
            description="出参字段白名单裁剪（可选：module/priority/requirement_key/"
            "source_doc/external_id；node_id/title/created_at/updated_at 恒回）"
            "——大结果集只回必要字段省 token",
        ),
        order_by: Literal["requirement_key", "created_at", "updated_at"] = Field(
            default="requirement_key",
            description=(
                "排序字段：requirement_key（默认）/created_at/updated_at；"
                "updated_at 为最后一条 audit_log action='update'，无更新回退 created_at"
            ),
        ),
        order: Literal["asc", "desc"] = Field(
            default="asc", description="排序方向：asc（默认）/desc"
        ),
        limit: int = Field(default=50, description="页大小，默认 50，上限 200"),
        offset: int = Field(default=0, description="分页偏移"),
    ) -> ListRequirementsOutput:
        """清单式枚举 Requirement（分页 + 属性过滤），返回命中总数 total。

        「列出某项目/系统的全部需求」「按 module 或 source_doc 前缀圈定批次」
        「按 requirement_key 直查」用本工具，不要用检索工具反复试探再人工取
        并集。requirement_key/external_id/module/source_doc_prefix 精确查询优先
        用本工具，不要靠语义检索试探。条目不含正文；详情用 get_requirement_context。
        每条恒回 created_at/updated_at（UTC ISO 8601），可按 created_at 或
        updated_at 排序（order_by/order）。
        """
        try:
            project_id, system_id = resolve_and_validate_scope(project_id, system_id)
            # fields 白名单校验（防注入：非出参字段直接拒绝）
            allowed_fields = set(RequirementListItem.model_fields)
            if fields is not None:
                unknown = set(fields) - allowed_fields
                if unknown:
                    raise UserInputError(
                        f"非法 fields: {sorted(unknown)}，可选: {sorted(allowed_fields)}"
                    )

            limit = min(max(limit, 1), 200)
            offset = max(offset, 0)
            async with readonly_session() as session:
                rows, total = await list_requirements_repo(
                    session,
                    project_id=project_id,
                    system_id=system_id,
                    module=module,
                    source_doc_prefix=source_doc_prefix,
                    requirement_key=requirement_key,
                    external_id=external_id,
                    tags=tuple(tags) if tags else None,
                    tags_op=tags_op,
                    order_by=order_by,
                    order=order,
                    limit=limit,
                    offset=offset,
                )
                last_updates = await get_last_update_times(
                    session, [r.id for r in rows]
                )
                # 必填字段恒回（node_id/title/created_at/updated_at），fields 只裁可选维度
                required_fields = {
                    name
                    for name, field in RequirementListItem.model_fields.items()
                    if field.is_required()
                }
                keep = (
                    set(fields) | required_fields
                    if fields is not None
                    else None
                )

                def _item(r: Any) -> RequirementListItem:
                    created_at = _require_utc(r.created_at, "created_at")
                    updated_at = _require_utc(
                        last_updates.get(r.id, r.created_at), "updated_at"
                    )
                    payload = {
                        "node_id": r.id,
                        "title": r.title,
                        "module": (r.properties or {}).get("module"),
                        "priority": (r.properties or {}).get("priority"),
                        "requirement_key": r.requirement_key,
                        "source_doc": (r.properties or {}).get("source_doc"),
                        "external_id": (r.properties or {}).get("external_id"),
                        "created_at": created_at,
                        "updated_at": updated_at,
                    }
                    if keep is not None:
                        payload = {k: v for k, v in payload.items() if k in keep}
                    return RequirementListItem(**payload)

                return ListRequirementsOutput(
                    total=total,
                    limit=limit,
                    offset=offset,
                    items=[_item(r) for r in rows],
                )
        except (ValueError, ToolError) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)  # type: ignore[untyped-decorator]
    async def get_requirement_graph(
        system_id: uuid.UUID | None = Field(
            default=None, description="归属 system 域（与 project_id 至少其一或走 Key 兜底）"
        ),
        project_id: uuid.UUID | None = Field(
            default=None, description="归属项目 ID"
        ),
        source_doc_prefix: str | None = Field(
            default=None, description="按 source_doc 前缀圈定一个批次"
        ),
        limit: int = Field(default=50, description="最多返回需求节点数（上限 200）"),
    ) -> RequirementGraphOutput:
        """导出需求关系图：节点 + 集合内有向边（requirement↔requirement）。

        PM/Admin 共享。批量录入后用于校验同页/跨版本关系是否齐全、
        是否有孤立节点或方向错误的边（如 supersedes 反向）。
        资产节点（代码/方案/坑）不在此图内，用 get_requirement_context 查看。
        """
        try:
            project_id, system_id = resolve_and_validate_scope(project_id, system_id)
            lifespan_ctx = get_lifespan_context()
            return await _get_requirement_graph_core(
                project_id=project_id,
                system_id=system_id,
                source_doc_prefix=source_doc_prefix,
                limit=min(max(limit, 1), 200),
                graph_store=lifespan_ctx.graph_store,
            )
        except (ValueError, ToolError) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)
    async def get_project_info(
        action: Literal["list", "get"] = Field(
            description="操作类型：list 枚举当前 key 可见项目 / get 查询单个项目"
        ),
        project_id: uuid.UUID | None = Field(
            default=None, description="get 时必填的项目 ID"
        ),
        include_profile: bool = Field(
            default=False, description="为 true 时附完整画像属性（properties）"
        ),
        include_scope_meta: bool = Field(
            default=False,
            description="为 true 时附 scope 自证（project 维度 + system 维度 visible_systems）",
        ),
        include_system_meta: bool = Field(
            default=False,
            description="为 true 时每个项目附当前调用者可见的 "
            "system_ids/system_names/system_codes（数据源 system_project；"
            "多 system 项目返回多个，未挂载/不可见返回空数组）",
        ),
    ) -> GetProjectInfoOutput:
        """枚举/查询项目画像（admin 全量；pm/dev 仅 scope 内，只读）。

        get 越权返回权限拒绝；scope 内无画像的项目返回占位条目（name=None）。
        同一项目多画像时取最新一条。
        include_system_meta=true 时返回项目→system 精确映射，供第三方展示面板
        直接分组，不需要按 system 数量推断。
        """
        try:
            role = get_current_role()
            scope = get_current_project_scope()
            system_scope = get_current_system_scope()
            async with readonly_session() as session:
                return await _get_project_info_core(
                    action=action,
                    project_id=project_id,
                    include_profile=include_profile,
                    include_scope_meta=include_scope_meta,
                    include_system_meta=include_system_meta,
                    role=role,
                    scope=scope,
                    system_scope=system_scope,
                    list_fn=lambda **kw: list_project_profiles(session, **kw),
                    validate_fn=validate_project_access,
                    list_systems_fn=lambda: list_systems(session),
                    project_systems_fn=lambda project_ids: get_project_systems_map(
                        session, project_ids=project_ids
                    ),
                )
        except (ValueError, ToolError) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)
    async def get_requirement_context(
        requirement_id: uuid.UUID = Field(description="需求节点 ID"),
        depth: int = Field(
            default=2,
            description="关系链遍历深度（1=直接关联，2=间接关联，最大 5）",
        ),
        limit: int = Field(default=50, description="最多返回关联节点数（1~200）"),
    ) -> RequirementContextOutput:
        """查询需求上下文（关联的代码/方案/意图/踩坑节点）。

        PM/Dev/Admin 共享工具。基于图遍历获取需求节点的关联节点列表（按关联距离大致排序）。
        每个关联节点返回真实的 edge_type（从需求到该节点的路径边类型列表）与 depth（跳数）；
        图遍历为无向，故不提供 direction。需求节点不存在时 requirement=None，related_nodes 为空。
        requirement 字典恒含 created_at/updated_at（UTC ISO 8601；updated_at 无 update
        审计时等于 created_at）。
        """
        try:
            if not 1 <= depth <= 5:
                raise UserInputError("depth 必须在 1~5 之间")
            limit = max(1, min(int(limit), 200))

            lifespan_ctx = get_lifespan_context()

            async with readonly_session() as session:
                requirement_dict = None
                try:
                    req_node = await get_node(session, requirement_id)
                    last_update = (
                        await get_last_update_times(session, [req_node.id])
                    ).get(req_node.id)
                    created_at = ensure_utc(
                        getattr(req_node, "created_at", None)
                    )
                    updated_at = (
                        ensure_utc(last_update) if last_update else created_at
                    )
                    requirement_dict = {
                        "node_id": str(req_node.id),
                        "title": req_node.title,
                        "content": req_node.content,
                        "type": req_node.type,
                        "project_id": str(req_node.project_id) if req_node.project_id else None,
                        "system_id": str(req_node.system_id) if req_node.system_id else None,
                        "status": req_node.status,
                        "version": req_node.version,
                        "tags": req_node.tags or [],
                        "requirement_key": req_node.requirement_key,
                        "created_at": created_at,
                        "updated_at": updated_at,
                    }
                    # 需求存在则校验权限：有项目按项目；悬浮需求按 system
                    if req_node.project_id is not None:
                        validate_project_access(req_node.project_id)
                    elif req_node.system_id is not None:
                        validate_system_access(req_node.system_id)
                except NodeNotFoundError:
                    return RequirementContextOutput(
                        requirement_id=requirement_id,
                        requirement=None,
                        related_nodes=[],
                        total=0,
                    )

                graph_searcher = GraphSearcher(lifespan_ctx.graph_store)
                from mem_lake.search.filters import FilterSpec
                filters = FilterSpec(
                    project_id=req_node.project_id,
                )
                results = await graph_searcher.context_traverse(
                    session,
                    requirement_id,
                    depth=depth,
                    filters=filters,
                )

                related = [_to_related_node_output(r) for r in results]
                total = len(related)
                returned = min(total, limit)

                return RequirementContextOutput(
                    requirement_id=requirement_id,
                    requirement=requirement_dict,
                    related_nodes=related[:limit],
                    total=total,
                    returned=returned,
                    has_more=total > limit,
                )
        except (NodeNotFoundError, ValueError) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)  # type: ignore[untyped-decorator]  # 与文件内其他工具同源噪音
    async def get_node_info(
        node_id: uuid.UUID = Field(description="节点 ID"),
    ) -> NodeInfoOutput:
        """按 node_id 反查节点归属与状态（ISSUE-14 诊断工具）。

        PM/Dev/Admin 共享。返回归属四元组（project_id / system_id / node_type /
        status）；update_node 报「节点不属于本项目」后据此定位真实归属。
        权限：有项目按项目、悬浮按 system，双空归属（防御性）对非 admin 拒绝。
        节点不存在：found=false；已软删：found=false + is_deleted=true（均不返回内容）。
        found=true 时附 created_at/updated_at（UTC ISO 8601；updated_at 无 update
        审计时等于 created_at）。
        """
        try:
            async with readonly_session() as session:
                try:
                    node = await get_node(session, node_id, include_deleted=True)
                except NodeNotFoundError:
                    return NodeInfoOutput(
                        node_id=node_id,
                        found=False,
                        project_id=None,
                        system_id=None,
                        hint=(
                            "节点不存在；若刚写入请确认审批已通过（status=approved）"
                        ),
                    )
                if node.is_deleted:
                    return NodeInfoOutput(
                        node_id=node_id,
                        found=False,
                        is_deleted=True,
                        project_id=None,
                        system_id=None,
                        hint="节点已软删（is_deleted=true），不返回内容",
                    )
                if node.project_id is not None:
                    validate_project_access(node.project_id)
                elif node.system_id is not None:
                    validate_system_access(node.system_id)
                elif get_current_role() != "admin":
                    raise ToolError("权限拒绝：节点无项目/系统归属，非 admin 不可查看")
                last_update = (
                    await get_last_update_times(session, [node.id])
                ).get(node.id)
                created_at = ensure_utc(getattr(node, "created_at", None))
                updated_at = (
                    ensure_utc(last_update) if last_update else created_at
                )
                return NodeInfoOutput(
                    node_id=node.id,
                    found=True,
                    node_type=node.type,
                    title=node.title,
                    status=node.status,
                    is_deleted=False,
                    project_id=node.project_id,
                    system_id=node.system_id,
                    requirement_key=node.requirement_key,
                    created_at=created_at,
                    updated_at=updated_at,
                )
        except ValueError as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)
    async def query_audit_log(
        project_id: uuid.UUID | None = Field(
            default=None, description="项目 ID 过滤（None 表示所有项目）"
        ),
        actor: str | None = Field(
            default=None, description="操作者 Access Key ID 过滤"
        ),
        action: str | None = Field(
            default=None,
            description=(
                "操作类型过滤：write/update/approve/reject/submit/create/revoke/rotate/"
                "update_scope/update_system_scope/update_mode/"
                "set_projects/add_projects/remove_projects/bind_keys/get/list/tool_call"
            ),
        ),
        target_type: str | None = Field(
            default=None,
            description="目标类型过滤：node/edge/access_key/batch/tool"
        ),
        target_id: uuid.UUID | None = Field(
            default=None, description="目标 ID 过滤"
        ),
        start_time: datetime | None = Field(
            default=None, description="起始时间（ISO 8601）"
        ),
        end_time: datetime | None = Field(
            default=None, description="结束时间（ISO 8601）"
        ),
        limit: int = Field(default=100, description="返回数量上限"),
        offset: int = Field(default=0, description="分页偏移"),
    ) -> QueryAuditLogOutput:
        """查询审计日志（多条件过滤 + 分页）。

        Admin 工具。审计日志为 append-only，记录知识图谱写入、Access Key 管理、
        审批决策与全部工具调用。
        支持按项目/操作者/操作类型/目标类型/目标 ID/时间范围过滤。
        """
        try:
            # 项目权限校验（admin 不受限于 project_id）
            if project_id is not None:
                validate_project_access(project_id)
            limit = max(1, min(int(limit), 200))
            offset = max(0, int(offset))

            async with readonly_session() as session:
                logs = await query_audit_logs(
                    session,
                    actor=actor,
                    action=action,
                    target_type=target_type,
                    target_id=target_id,
                    project_id=project_id,
                    start_time=start_time,
                    end_time=end_time,
                    limit=limit + 1,
                    offset=offset,
                )
                has_more = len(logs) > limit
                logs = logs[:limit]
                actor_names = await _resolve_actor_names(
                    session, {log.actor for log in logs}
                )
                return QueryAuditLogOutput(
                    logs=[
                        _to_audit_log_item_output(log, actor_names.get(log.actor))
                        for log in logs
                    ],
                    total=len(logs),
                    returned=len(logs),
                    has_more=has_more,
                    limit=limit,
                    offset=offset,
                )
        except Exception as e:
            raise to_tool_error(e) from e


# ============================================================================
# 辅助函数
# ============================================================================


def _to_audit_log_item_output(
    log: "AuditLog", actor_name: str | None = None
) -> AuditLogItemOutput:
    """从 AuditLog ORM 对象构造 AuditLogItemOutput（actor_name 由调用方解析）。"""
    return AuditLogItemOutput(
        log_id=log.id,
        actor=log.actor,
        actor_name=actor_name,
        action=log.action,
        target_type=log.target_type,
        target_id=log.target_id,
        detail=log.detail or {},
        created_at=log.created_at.isoformat() if log.created_at else None,
    )


async def _resolve_actor_names(
    session: AsyncSession, actors: set[str]
) -> dict[str, str]:
    """actor → access_key.name 映射：仅合法 UUID 且已登记 name 的 actor 入映射。"""
    ids: list[uuid.UUID] = []
    for actor in actors:
        try:
            ids.append(uuid.UUID(actor))
        except ValueError:
            continue
    if not ids:
        return {}
    result = await session.execute(
        select(AccessKey.id, AccessKey.name).where(
            AccessKey.id.in_(ids),
            AccessKey.name.is_not(None),
        )
    )
    return {str(key_id): name for key_id, name in result.all()}


def _to_project_info(node: KnowledgeNode, include_profile: bool = False) -> ProjectInfo:
    """从 ProjectProfile 节点构造 ProjectInfo。

    name 优先取 properties.name（业务项目名），缺省回退 node.title，
    避免列表中的 name 与画像内部 name 语义割裂。
    """
    props = node.properties or {}
    # ProjectProfile 节点必归属项目（画像链路 project_id 恒有值），供 out 模型非空字段
    assert node.project_id is not None
    return ProjectInfo(
        project_id=node.project_id,
        name=props.get("name", node.title),
        work_dir=props.get("work_dir"),
        repo=props.get("repo"),
        description=node.content,
        tags=node.tags or [],
        updated_at=node.created_at.isoformat() if node.created_at else None,
        profile=props if include_profile else None,
        has_profile=True,
    )


def _build_scope_meta(
    is_admin: bool,
    scope: list[str],
    projects: list[ProjectInfo],
    *,
    system_scope: list[str],
    systems: list[Any],
) -> ScopeMeta:
    """构造 scope 自证信息（含 project 与 system 双维度）。

    - admin（不受限）：scope_type="all"，visible_uuids 置空，visible_count 取项目数；
      system 维度 system_scope_type="all"，可见 system = 全量 systems（不按 claims 过滤）
    - 非 admin：scope_type="scoped"，project 维度回显 claims；system 维度按 claims
      的 system_scope 过滤出对应 System（dev/pm 可查可见 system 自证边界）
    """
    visible_systems = (
        systems
        if is_admin
        else [s for s in systems if str(s.id) in set(system_scope)]
    )
    base_fields: dict[str, Any] = {
        "system_scope_type": "all" if is_admin else "scoped",
        "visible_system_count": len(visible_systems),
        "visible_systems": [
            VisibleSystemInfo(
                system_id=str(s.id), name=s.name, code=s.code
            )
            for s in visible_systems
        ],
    }
    if is_admin:
        return ScopeMeta(
            scope_type="all", visible_count=len(projects), visible_uuids=[],
            **base_fields,
        )
    return ScopeMeta(
        scope_type="scoped", visible_count=len(scope), visible_uuids=list(scope),
        **base_fields,
    )


async def _apply_project_systems(
    projects: list[ProjectInfo],
    project_systems_fn: Callable[
        [list[uuid.UUID]],
        Awaitable[dict[uuid.UUID, list[tuple[uuid.UUID, str, str | None]]]],
    ]
    | None,
    *,
    allowed_system_ids: set[str] | None = None,
) -> None:
    """批量填充项目 → system 映射；非 admin 仅保留可见 system，未挂载保持空数组。"""
    if not projects or project_systems_fn is None:
        return
    mapping = await project_systems_fn([p.project_id for p in projects])
    for project in projects:
        systems = mapping.get(project.project_id, [])
        if allowed_system_ids is not None:
            systems = [
                item for item in systems if str(item[0]) in allowed_system_ids
            ]
        project.system_ids = [str(system_id) for system_id, _name, _code in systems]
        project.system_names = [name for _id, name, _code in systems]
        project.system_codes = [code for _id, _name, code in systems]


async def _get_project_info_core(
    *,
    action: str,
    project_id: uuid.UUID | None,
    include_profile: bool,
    include_scope_meta: bool,
    role: str,
    scope: list[str],
    list_fn: Callable[..., Awaitable[list[KnowledgeNode]]],
    validate_fn: Callable[[uuid.UUID], None],
    system_scope: list[str] | None = None,
    list_systems_fn: Callable[[], Awaitable[list[Any]]] | None = None,
    include_system_meta: bool = False,
    project_systems_fn: Callable[
        [list[uuid.UUID]],
        Awaitable[dict[uuid.UUID, list[tuple[uuid.UUID, str, str | None]]]],
    ]
    | None = None,
) -> GetProjectInfoOutput:
    """get_project_info 的核心逻辑（与 FastMCP 上下文解耦，便于单测）。

    list_fn(session 无关)：list_project_profiles 的封装（接收 project_ids/limit/offset）。
    validate_fn：validate_project_access 的封装（越权抛 ToolError）。
    include_scope_meta 且 list_systems_fn 提供时，scope_meta 还会回显 system 维度
    （可见 system id+name+code 列表），供 dev/pm 自查能否检索哪些 system。
    include_system_meta 且 project_systems_fn 提供时，每个项目附带
    system_ids/system_names/system_codes（数据源 system_project）。
    """
    is_admin = role == "admin"
    system_scope = system_scope or []
    allowed_system_ids = None if is_admin else set(system_scope)

    if action == "list":
        visible_ids = None if is_admin else [uuid.UUID(s) for s in scope]
        nodes = await list_fn(project_ids=visible_ids)
        # 同 project_id 去重（created_at desc 已排序，取首条）
        seen: dict[uuid.UUID, ProjectInfo] = {}
        for n in nodes:
            pid = n.project_id
            if pid is None or pid in seen:
                continue  # ProjectProfile 必归属项目，None 仅防御性跳过
            seen[pid] = _to_project_info(n, include_profile)
        projects = list(seen.values())
        # scope 内尚未建画像的项目补占位条目（name=None、has_profile=False）
        # + 输出级 hint 引导补建——Agent 无需区分「无数据」与「未建画像」
        hint = None
        placeholder_count = 0
        if not is_admin:
            for pid in visible_ids or []:
                if pid not in seen:
                    seen[pid] = ProjectInfo(project_id=pid, has_profile=False)
                    projects.append(seen[pid])
                    placeholder_count += 1
            if placeholder_count:
                hint = (
                    f"{placeholder_count} 个可见项目尚未创建画像（has_profile=false，"
                    "name/工作目录等暂不可见）：请 admin 用 manage_project_profile 补建，"
                    "补建后所有 Agent 可自证项目与代码仓库的对应关系"
                )
        elif not projects:
            # admin 空清单 = 尚无画像项目（≠ 无项目），指向归属对账路径
            hint = (
                "admin 的 projects 仅列出已建画像（manage_project_profile）的项目；"
                "空清单表示尚未创建任何项目画像，不代表无项目或无归属。项目身份与"
                "system 归属请用 manage_system action=list 的 project_ids 对账。"
            )
        if include_system_meta:
            await _apply_project_systems(
                projects,
                project_systems_fn,
                allowed_system_ids=allowed_system_ids,
            )
        scope_meta = (
            _build_scope_meta(
                is_admin,
                scope,
                projects,
                system_scope=system_scope,
                systems=await list_systems_fn() if list_systems_fn else [],
            )
            if include_scope_meta
            else None
        )
        return GetProjectInfoOutput(
            action="list", scope=scope_meta, projects=projects, hint=hint, project=None
        )

    elif action == "get":
        if project_id is None:
            raise UserInputError("get 操作必须指定 project_id")
        validate_fn(project_id)
        nodes = await list_fn(project_ids=[project_id], limit=1)
        project = _to_project_info(nodes[0], include_profile) if nodes else None
        if include_system_meta and project is not None:
            await _apply_project_systems(
                [project],
                project_systems_fn,
                allowed_system_ids=allowed_system_ids,
            )
        scope_meta = (
            _build_scope_meta(
                is_admin,
                scope,
                [project] if project else [],
                system_scope=system_scope,
                systems=await list_systems_fn() if list_systems_fn else [],
            )
            if include_scope_meta
            else None
        )
        if project:
            return GetProjectInfoOutput(
                action="get", scope=scope_meta, project=project
            )
        return GetProjectInfoOutput(
            action="get",
            scope=scope_meta,
            project=None,
            reason="no_profile",
            hint=(
                "该项目未建画像（no_profile）。无画像 ≠ 项目不存在或不在 system 归属——"
                "归属请用 manage_system action=list 的 project_ids 对账，缺失则 "
                "add_projects 挂载。"
            ),
        )

    raise UserInputError(f"未知 action: {action}")
