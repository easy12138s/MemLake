"""管理类工具：admin 对系统资源（Access Key / 项目画像）的直接管理。

工具职责：转发 auth/service 与 knowledge/repository 的管理操作，控制事务边界。
manage_project_profile 为 PDD 3.4 + 8.5 要求的审批豁免入口（admin 直接写入 ProjectProfile 节点）。

包含工具（PDD 6.1 Admin 工具表）：
- create_access_key / revoke_access_key / list_access_keys / update_access_key_scope /
  rotate_access_key / set_access_key_mode：Access Key 的创建/吊销/查看/改范围/轮换/改审核模式（指定角色与项目范围）
- manage_project_profile：直接写入/更新 ProjectProfile 节点（不走审批流，状态 approved）

设计要点：
- 角色 RBAC 由中间件层控制（admin 专属），本文件不区分角色
- create_access_key / rotate_access_key 返回明文仅一次，调用方负责安全保存
- manage_project_profile 绕过审批流直接调用 repository.create_node/update_node
"""

import json
import logging
import re
import uuid
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Literal, Sequence

from fastmcp import FastMCP
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from mem_lake.approval.validation import PayloadValidationError
from mem_lake.audit.service import write_audit_log
from mem_lake.auth.models import AccessKey
from mem_lake.auth.service import (
    create_access_key as svc_create_access_key,
)
from mem_lake.auth.service import (
    list_access_keys as svc_list_access_keys,
)
from mem_lake.auth.service import (
    remove_access_key_systems,
    update_access_key_systems,
)
from mem_lake.auth.service import (
    revoke_access_key as svc_revoke_access_key,
)
from mem_lake.auth.service import (
    rotate_access_key as svc_rotate_access_key,
)
from mem_lake.auth.service import (
    update_access_key_mode as svc_update_access_key_mode,
)
from mem_lake.auth.service import (
    update_access_key_scope as svc_update_access_key_scope,
)
from mem_lake.config import get_settings
from mem_lake.errors import UserInputError
from mem_lake.gateway.background_tasks import (
    find_running_task,
    get_task_record,
    start_reindex_task,
)
from mem_lake.gateway.dependencies import (
    get_current_key_id,
    transactional_session,
    validate_project_access,
)
from mem_lake.gateway.tools._shared import (
    DESTRUCTIVE_WRITE_TOOL_ANNOTATIONS,
    NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS,
    READ_TOOL_ANNOTATIONS,
    WRITE_TOOL_ANNOTATIONS,
    CompactOutputModel,
    StrictInputModel,
    _safe_enqueue_embed,
    ensure_utc,
    get_lifespan_context,
    to_tool_error,
)
from mem_lake.knowledge.repository import (
    NodeNotFoundError,
    add_system_projects,
    create_node,
    create_system,
    delete_node_embeddings,
    get_system,
    get_system_project_ids,
    get_system_projects_map,
    list_project_ids_with_profile,
    list_systems,
    remove_system_projects,
    set_system_projects,
    update_node,
)
from mem_lake.knowledge.schema import SchemaValidationError

logger = logging.getLogger("mem_lake.gateway.tools.manage")


# ============================================================================
# Access Key 输出模型
# ============================================================================


class AccessKeyOutput(CompactOutputModel):
    """Access Key 信息（不含 hash）。"""

    key_id: uuid.UUID = Field(description="Access Key ID")
    role: str = Field(description="角色")
    name: str | None = Field(
        default=None, description="可读名称/用途标签（NULL=未登记）"
    )
    owner: str | None = Field(default=None, description="使用人/归属人")
    project_scope: list[str] = Field(description="项目范围（项目 ID 字符串列表）")
    system_scope: list[str] = Field(
        default_factory=list, description="system 范围（system ID 字符串列表）"
    )
    status: str = Field(description="状态：active/revoked")
    lax_mode: bool = Field(
        description="审核模式：false=严格(需审批) true=宽松(免审批直接入库)"
    )
    read_only: bool = Field(
        default=False, description="只读工具面：true=仅 8 个共享读工具；旧 Key 默认 false"
    )
    created_at: datetime = Field(description="创建时间")
    revoked_at: datetime | None = Field(default=None, description="吊销时间")


class RevokeAccessKeyOutput(CompactOutputModel):
    """revoke_access_key 工具出参。"""

    key_id: uuid.UUID = Field(description="被吊销的 Access Key ID")
    status: str = Field(description="状态：revoked")


class AccessKeyListOutput(CompactOutputModel):
    """列表型 Access Key 工具的具名出参（统一出参形态，便于分页/元信息扩展）。"""

    items: list[AccessKeyOutput] = Field(description="Access Key 列表")
    total: int = Field(description="列表项总数（= len(items)）")


class CreateAccessKeyOutput(CompactOutputModel):
    """create / rotate 操作出参（含明文，仅返回一次）。"""

    key_id: uuid.UUID = Field(description="Access Key ID")
    plaintext: str = Field(
        description="Access Key 明文（仅此一次返回，调用方负责安全保存）"
    )
    role: str = Field(description="角色")
    name: str | None = Field(
        default=None, description="可读名称/用途标签（NULL=未登记）"
    )
    owner: str | None = Field(default=None, description="使用人/归属人")
    project_scope: list[str] = Field(description="项目范围")
    system_scope: list[str] = Field(default=[], description="system 范围")
    lax_mode: bool = Field(
        default=False,
        description="审核模式：false=严格(需审批) true=宽松(免审批直接入库)",
    )
    read_only: bool = Field(
        default=False, description="只读工具面：true=仅 8 个共享读工具"
    )
    mcp_config: str | None = Field(
        default=None,
        description=(
            "拼装好的 MCP 客户端配置（JSON 字符串），交由用户粘贴到自己的 "
            "MCP 客户端（Claude Desktop / Cursor / Codex 等），目标 Agent 不自行安装 MCP"
        ),
    )
    user_hint: str | None = Field(
        default=None,
        description=(
            "给用户的接入提示（一句话，不含 Key）：MCP 配置完成后转述给其 Agent，"
            "引导 Agent 读取 MCP Resource `memlake://skills/{role}/SKILL`"
            "（或调用 get_skill），无需安装文件"
        ),
    )


# ============================================================================
# Access Key 初始化产物构造（onboarding）
# ============================================================================


def _build_mcp_config(mcp_url: str, plaintext: str) -> str:
    """拼装给用户粘贴的 MCP 客户端配置（JSON 字符串）。

    目标 Agent 通常无法自行给自己安装 MCP，因此这部分交由用户处理：
    用户把返回的 JSON 写入自己的 MCP 客户端（Claude Desktop / Cursor / Codex 等）。
    技能读取由目标 Agent 接通 MCP 后自助完成（见 _build_user_hint），无需 admin 转接。
    """
    import json

    cfg = {
        "mcpServers": {
            "mem-lake": {
                "url": mcp_url,
                "headers": {"X-MCP-Key": plaintext},
            }
        }
    }
    return json.dumps(cfg, ensure_ascii=False, indent=2)


def _build_user_hint(role: str) -> str:
    """生成给【用户】的一句话接入提示（不含 Key）。

    技能文档随镜像经 MCP Resource 分发（同一 Key 鉴权、按需读取），
    不再要求 Agent 从 GitHub 下载或落盘安装。
    """
    return (
        f"已生成 {role} 角色的 MCP 配置（见 mcp_config）。粘贴进 MCP 客户端后：\n"
        f"· 技能文档：读取资源 memlake://skills/{role}/SKILL"
        "（或调用 get_skill()），无需安装文件\n"
    )


# ============================================================================
# ProjectProfile 输入/输出模型
# ============================================================================


class ProjectProfileInput(StrictInputModel):
    """项目画像内容。"""

    title: str = Field(description="项目名称标题")
    content: str = Field(description="项目描述")
    properties: dict[str, Any] = Field(
        description=(
            "ProjectProfile 属性，必填：name（项目名）、description（描述）、"
            "tech_stack（技术栈数组）、architecture（架构）；可选：conventions、team。"
            "工作目录（work_dir）与仓库标识（repo）是独立的顶层字段，不要塞进 properties"
        )
    )
    tags: list[str] = Field(default=[], description="标签数组")
    work_dir: str = Field(
        description=(
            "项目本地工作目录绝对路径（必填）：Windows 盘符 / UNC / POSIX 均可，"
            "如 D:\\EasyFiles\\projects\\his-back-mall 或 /home/user/proj。"
            "该路径位于 agent 本机，服务端不校验其是否存在"
        )
    )
    repo: str | None = Field(
        default=None,
        description="代码仓库标识/名称（可选，强烈建议填写，便于检索与核对）",
    )


class ManageProjectProfileOutput(CompactOutputModel):
    """manage_project_profile 工具出参。"""

    project_id: uuid.UUID = Field(
        description="归属项目 ID（create 时未传则服务端自动生成并返回）"
    )
    node_id: uuid.UUID = Field(description="节点 ID")
    action: str = Field(description="操作类型：create/update")
    status: str = Field(description="节点状态：approved（直接审批豁免）")
    version: int = Field(description="版本号")
    warning: str | None = Field(
        default=None,
        description="操作提示（如 create 时项目已有画像节点，供调用方知情）",
    )


def _resolve_profile_id(project_id: uuid.UUID | None) -> uuid.UUID:
    """解析 ProjectProfile 归属项目 ID。

    未传 project_id 时服务端自动生成新的项目 ID，便于「先建项目画像、再围绕该项目
    沉淀需求/产物」的入门流程，避免调用方先自行生成 UUID。
    """
    return project_id or uuid.uuid4()


def _normalize_uuid_list(
    value: str | list[uuid.UUID] | list[str] | None,
) -> list[uuid.UUID] | None:
    """将 key_ids 入参规范为 UUID 列表（或 None）。

    兼容两种客户端传参：
    - 列表：[UUID | str, ...]
    - 字符串：逗号/空格/分号分隔（或 JSON 数组字符串），如 "id1,id2" / "[id1,id2]"
    部分客户端会将数组序列化成字符串，这里在工具层归一化，避免 pydantic 因
    "收到字符串而非列表" 直接报错。
    输入非空但全片段非法时抛 ValueError，避免 update_scope 变成无提示的空操作。
    """
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        # JSON 数组字符串（如 "[\"id1\",\"id2\"]"）
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                items = [str(x) for x in parsed]
            except (json.JSONDecodeError, TypeError):
                items = []
        else:
            items = [p for p in re.split(r"[,\s;]+", s) if p]
    else:
        items = [str(x) for x in value]
    result: list[uuid.UUID] = []
    for item in items:
        try:
            result.append(uuid.UUID(str(item).strip()))
        except (ValueError, AttributeError):
            continue
    if items and not result:
        raise UserInputError("key_id 列表全部为非法 UUID（请输入合法 UUID 列表）")
    return result


class ReindexOutput(CompactOutputModel):
    """reindex_project_vectors 工具出参。"""

    project_id: uuid.UUID | None = Field(
        description="项目 ID（全库范围重嵌为 null；核心范围字段恒回）"
    )
    task_id: uuid.UUID = Field(description="异步重嵌任务 ID，用于 get_reindex_status 轮询")
    reindexed: int = Field(description="已重建向量的节点数（任务未结束时为 0）")
    status: str = Field(description="任务状态：pending/running/done/failed")


class ReindexStatusOutput(CompactOutputModel):
    """get_reindex_status 工具出参。"""

    task_id: uuid.UUID = Field(description="任务 ID")
    project_id: uuid.UUID | None = Field(
        description="项目 ID（全库重嵌或悬浮节点补向量为 null；核心范围字段恒回）"
    )
    status: str = Field(description="任务状态：pending/running/done/failed")
    total: int | None = Field(default=None, description="总量（已开始执行后为节点总数）")
    processed: int = Field(default=0, description="已处理节点数")
    reindexed: int = Field(default=0, description="已重建向量节点数")
    error: str | None = Field(default=None, description="失败原因（status=failed 时）")
    started_at: datetime | None = Field(default=None, description="开始时间")
    finished_at: datetime | None = Field(default=None, description="结束时间")
    created_at: datetime | None = Field(default=None, description="任务创建时间")


# ============================================================================
# 工具注册
# ============================================================================


class ManageSystemOutput(CompactOutputModel):
    """manage_system 工具出参。"""

    action: str = Field(
        description=(
            "操作类型：create/list/set_projects/add_projects/remove_projects/"
            "bind_keys/unbind_keys"
        )
    )
    system_id: str | None = Field(default=None, description="system 域 ID")
    name: str | None = Field(default=None, description="系统域名（create 时）")
    description: str | None = Field(default=None, description="系统域描述（create 时）")
    code: str | None = Field(default=None, description="系统前缀编码（create 时）")
    project_count: int | None = Field(
        default=None, description="归属项目数（set_projects 重置后总数 / list 时）"
    )
    added_count: int | None = Field(
        default=None, description="add_projects 实际新增条数（幂等，重复项计 0）"
    )
    removed_count: int | None = Field(
        default=None, description="remove_projects 实际移除条数"
    )
    systems: list[dict[str, Any]] | None = Field(default=None, description="系统域列表（list 时，含 project_count）")
    affected_key_ids: list[str] | None = Field(default=None, description="受影响 Key ID 列表（bind_keys 时）")


def register_manage_tools(mcp: FastMCP) -> None:
    """注册管理类工具到 FastMCP 实例。"""

    @mcp.tool(annotations=NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    async def create_access_key(
        role: str = Field(description="角色：admin/pm/dev"),
        project_scope: list[uuid.UUID] | None = Field(
            default=None,
            description="初始项目范围（admin 为空列表表示不受限）",
        ),
        system_scope: list[uuid.UUID] | None = Field(
            default=None,
            description="初始 system 范围；悬浮需求与 system 检索需显式授权",
        ),
        read_only: bool = Field(
            default=False,
            description="只读工具面：true=仅 8 个共享读工具（仅 PM/Dev，admin 不可设）",
        ),
        lax_mode: bool = Field(
            default=False,
            description="初始审核模式：false=严格(需审批) true=宽松(免审批直接入库)",
        ),
        name: str | None = Field(
            default=None,
            max_length=64,
            description="可读名称/用途标签（可选，如「示例系统-张三-dev」），便于 list/审计辨认",
        ),
        owner: str | None = Field(
            default=None,
            max_length=128,
            description="使用人/归属人（可选，如「张三」）",
        ),
    ) -> CreateAccessKeyOutput:
        """创建 Access Key，返回明文（仅此一次，调用方负责安全保存）。

        Admin 工具。role 决定工具集，project_scope 限定 pm/dev 可访问项目
        （**前置**：project_scope 中每个项目必须已建 ProjectProfile，
        否则直接拒绝——先调用 manage_project_profile create）
        （admin 为空列表表示不受限）。system_scope 用于悬浮需求与 system 检索；
        read_only=true 时 PM/Dev 仅获 8 个共享读工具（admin 不可设）。
        同时返回两部分初始化产物，请按需分发给对应接收方：
          · mcp_config：拼装好的 MCP 客户端配置 JSON，交【用户】粘贴到其
            MCP 客户端（Claude Desktop / Cursor / Codex 等），Agent 不自行安装 MCP；
          · user_hint：给【用户】的一句话接入提示（不含 Key），转述给其 Agent 后，
            Agent 读取 MCP Resource `memlake://skills/{role}/SKILL`（或调用 get_skill），
            无需从 GitHub 下载或落盘安装。
        """
        try:
            key_id_actor = get_current_key_id()
            async with transactional_session() as session:
                if project_scope is None:
                    raise UserInputError(
                        "create_access_key 必须指定 project_scope（admin 为空列表）"
                    )
                if role == "admin" and read_only:
                    raise UserInputError("admin Key 不支持 read_only，避免锁死治理入口")
                for system_id in system_scope or []:
                    if await get_system(session, system_id) is None:
                        raise UserInputError(f"system 不存在: {system_id}")
                await _assert_projects_have_profile(session, list(project_scope or []))
                new_key_id, plaintext = await svc_create_access_key(
                    session,
                    role=role,
                    project_scope={
                        "systems": [str(sid) for sid in (system_scope or [])],
                        "projects": [str(pid) for pid in (project_scope or [])],
                        "read_only": read_only,
                    },
                    created_by=key_id_actor,
                    lax_mode=bool(lax_mode),
                    name=name,
                    owner=owner,
                )
                mcp_url = get_settings().MCP_PUBLIC_URL
                return CreateAccessKeyOutput(
                    key_id=new_key_id,
                    plaintext=plaintext,
                    role=role,
                    name=name,
                    owner=owner,
                    project_scope=[str(pid) for pid in project_scope],
                    system_scope=[str(sid) for sid in (system_scope or [])],
                    lax_mode=bool(lax_mode),
                    read_only=read_only,
                    mcp_config=_build_mcp_config(mcp_url, plaintext),
                    user_hint=_build_user_hint(role),
                )
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=DESTRUCTIVE_WRITE_TOOL_ANNOTATIONS)
    async def revoke_access_key(
        key_id: uuid.UUID = Field(description="要吊销的 Access Key ID"),
    ) -> RevokeAccessKeyOutput:
        """吊销指定 key_id 的 Access Key（status=revoked）。

        Admin 工具。吊销后该 Key 立即失效，不可恢复；如需再用需重新创建。
        """
        try:
            key_id_actor = get_current_key_id()
            async with transactional_session() as session:
                await svc_revoke_access_key(
                    session, key_id=key_id, actor=key_id_actor
                )
                return RevokeAccessKeyOutput(key_id=key_id, status="revoked")
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)
    async def list_access_keys(
        role: str | None = Field(default=None, description="按角色过滤：admin/pm/dev"),
        status_filter: str | None = Field(
            default=None, description="按状态过滤：active/revoked"
        ),
        lax_mode: bool | None = Field(
            default=None, description="按审核模式过滤：true=宽松/false=严格"
        ),
    ) -> AccessKeyListOutput:
        """按角色/状态/审核模式查看 Access Key 列表。Admin 工具。"""
        try:
            async with transactional_session() as session:
                keys = await svc_list_access_keys(
                    session, role=role, status=status_filter, lax_mode=lax_mode
                )
                return _to_key_list_output(keys)
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=DESTRUCTIVE_WRITE_TOOL_ANNOTATIONS)
    async def update_access_key_scope(
        project_scope: list[uuid.UUID] | None = Field(
            default=None,
            description="新的项目范围（必填；授权不受限传 []，None 报错）",
        ),
        key_ids: str | list[uuid.UUID] | None = Field(
            default=None,
            description=(
                "显式指定一个或多个目标 Key ID。"
                "接受 UUID 列表，或逗号/空格/分号分隔的字符串（兼容客户端将数组序列化为字符串的场景）"
            ),
        ),
        role_filter: str | None = Field(
            default=None,
            description="按角色批量授权（如 'dev' → 所有 dev Key）",
        ),
        grant_all_projects: bool = Field(
            default=False,
            description="目标定位开关：将全部 Key 作为目标，范围统一更新为 project_scope 参数值"
                       "（admin 全授不受限时配合 project_scope=[]）",
        ),
    ) -> AccessKeyListOutput:
        """动态修改 Key 的项目范围，支持三种定位（优先级 key_ids > role_filter > grant_all_projects）。

        Admin 工具。三者均省略时为空操作（返回空列表，不改任何 Key）。
        **前置**：project_scope 中每个项目必须已建 ProjectProfile。
        """
        try:
            key_id_actor = get_current_key_id()
            async with transactional_session() as session:
                if project_scope is None:
                    raise UserInputError(
                        "update_access_key_scope 必须指定 project_scope（新的项目范围）"
                    )
                await _assert_projects_have_profile(session, list(project_scope))
                updated = await svc_update_access_key_scope(
                    session,
                    project_scope=project_scope,
                    key_ids=_normalize_uuid_list(key_ids),
                    role_filter=role_filter,
                    grant_all_projects=grant_all_projects,
                    actor=key_id_actor,
                )
                return _to_key_list_output(updated)
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=DESTRUCTIVE_WRITE_TOOL_ANNOTATIONS)
    async def rotate_access_key(
        key_id: uuid.UUID = Field(description="要轮换的 Access Key ID"),
    ) -> CreateAccessKeyOutput:
        """轮换指定 key_id 的 Key 密钥（保留 Key ID，旧明文立即失效），返回新明文（仅此一次）。

        Admin 工具。用于密钥疑似泄露时主动作废，无需吊销重建（Key ID 不变）。
        同样附带 mcp_config 与 user_hint。
        """
        try:
            key_id_actor = get_current_key_id()
            async with transactional_session() as session:
                ak, plaintext = await svc_rotate_access_key(
                    session, key_id=key_id, actor=key_id_actor
                )
                mcp_url = get_settings().MCP_PUBLIC_URL
                return CreateAccessKeyOutput(
                    key_id=ak.id,
                    plaintext=plaintext,
                    role=ak.role,
                    name=ak.name,
                    owner=ak.owner,
                    project_scope=_project_scope_list(ak),
                    system_scope=_system_scope_list(ak),
                    lax_mode=bool(ak.lax_mode),
                    read_only=_read_only_flag(ak),
                    mcp_config=_build_mcp_config(mcp_url, plaintext),
                    user_hint=_build_user_hint(ak.role),
                )
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=DESTRUCTIVE_WRITE_TOOL_ANNOTATIONS)
    async def set_access_key_mode(
        lax_mode: bool | None = Field(
            default=None,
            description="新的审核模式：true=宽松 false=严格；None=不修改",
        ),
        read_only: bool | None = Field(
            default=None,
            description="只读工具面开关：true=仅 8 个读工具，false=恢复角色工具面；None=不修改",
        ),
        key_ids: str | list[uuid.UUID] | None = Field(
            default=None,
            description=(
                "显式指定一个或多个目标 Key ID。"
                "接受 UUID 列表，或逗号/空格/分号分隔的字符串（兼容客户端将数组序列化为字符串的场景）"
            ),
        ),
        role_filter: str | None = Field(
            default=None, description="按角色批量设置（如 'dev' → 所有 dev Key）"
        ),
        grant_all_projects: bool = Field(
            default=False, description="一键将全部 Key 设置为指定模式"
        ),
    ) -> AccessKeyListOutput:
        """设置 Key 的审核模式或只读工具面，定位方式同 update_access_key_scope。

        lax_mode/read_only 至少传一个，未传字段保持不变；admin Key 不允许 read_only。
        全局 LAX_MODE_ENABLED=false 时即使 lax_mode=true 也强制走审批。
        """
        try:
            key_id_actor = get_current_key_id()
            async with transactional_session() as session:
                updated = await svc_update_access_key_mode(
                    session,
                    lax_mode=lax_mode,
                    read_only=read_only,
                    key_ids=_normalize_uuid_list(key_ids),
                    role_filter=role_filter,
                    grant_all_projects=grant_all_projects,
                    actor=key_id_actor,
                )
                return _to_key_list_output(updated)
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=DESTRUCTIVE_WRITE_TOOL_ANNOTATIONS)
    async def manage_system(
        action: Literal[
            "create", "list", "set_projects", "add_projects", "remove_projects",
            "bind_keys", "unbind_keys",
        ] = Field(description="操作类型"),
        name: str | None = Field(
            default=None, description="create 时指定的系统域名（唯一）"
        ),
        description: str | None = Field(
            default=None, description="create 时指定的系统域描述"
        ),
        code: str | None = Field(
            default=None,
            description="create 时指定的系统前缀编码（2-32 位大写字母/数字，唯一）",
        ),
        system_id: uuid.UUID | None = Field(
            default=None,
            description="set/add/remove_projects / bind_keys 时指定的 system 域 ID",
        ),
        project_ids: list[uuid.UUID] | None = Field(
            default=None,
            description=(
                "set_projects=全量重置清单（覆盖语义！会清掉未传入的归属）；"
                "add_projects=增量追加；remove_projects=精确移除传入项"
            ),
        ),
        key_ids: str | list[uuid.UUID] | None = Field(
            default=None,
            description=(
                "bind_keys 时显式指定一个或多个目标 Key ID"
                "（接受 UUID 列表，或逗号/空格分隔的字符串）"
            ),
        ),
        role_filter: str | None = Field(
            default=None, description="bind_keys 时按角色批量（如 'dev' → 所有 dev Key）"
        ),
        grant_all: bool = Field(
            default=False, description="bind_keys 时作用于全部 Key"
        ),
    ) -> ManageSystemOutput:
        """管理 system 域（admin 专属）：建立/枚举系统域、维护系统↔项目归属、绑定 Key 的 system 授权。

        PM 需求按 system 隔离；System 由 admin 统一建并签发。行为：
        （**前置**：add_projects / set_projects 中的项目必须已建画像）
        - create：建一个 System 域，返回 system_id
        - list：枚举所有 System（含其下项目数）
        - set_projects：**全量重置**该系统的归属清单（覆盖语义，传入完整列表；
          会清掉未传入的既有归属）——追加/移除单个项目请用 add_projects / remove_projects
        - add_projects / remove_projects：增量维护归属（幂等），不动未传入的关联
          （决定 dev 对悬浮需求的可见性与影响评估聚合）
        - bind_keys：把该系统授权给目标 Key（进入其 scope.systems；定位方式 key_ids > role_filter > grant_all）
        - unbind_keys：从目标 Key 移除该系统授权（定位方式同 bind_keys）
        """
        try:
            key_id_actor = get_current_key_id()
            async with transactional_session() as session:
                if action == "create":
                    if not name:
                        raise UserInputError("create 操作必须指定 name")
                    if code is not None and not re.fullmatch(r"[A-Z0-9]{2,32}", code):
                        raise PayloadValidationError(
                            "code 必须为 2-32 位大写字母或数字（如 HIS）"
                        )
                    sys_obj = await create_system(
                        session,
                        name=name,
                        description=description or "",
                        code=code,
                    )
                    await write_audit_log(
                        session,
                        actor=key_id_actor,
                        action="create",
                        target_type="system",
                        target_id=sys_obj.id,
                        detail={"name": name, "description": description or ""},
                    )
                    return ManageSystemOutput(
                        action="create",
                        system_id=str(sys_obj.id),
                        name=sys_obj.name,
                        description=description,
                        code=sys_obj.code,
                    )
                if action == "list":
                    rows = await list_systems(session)
                    project_map = await get_system_projects_map(
                        session, system_ids=[row.id for row in rows]
                    )
                    result = []
                    for row in rows:
                        pids = project_map.get(row.id, [])
                        result.append(
                            {
                                "system_id": str(row.id),
                                "name": row.name,
                                "code": row.code,
                                "description": row.description,
                                "project_count": len(pids),
                                "project_ids": sorted(str(p) for p in pids),
                            }
                        )
                    return ManageSystemOutput(action="list", systems=result)

                if not system_id:
                    raise UserInputError("set_projects / add_projects / remove_projects / bind_keys 必须指定 system_id")
                exists = await get_system(session, system_id)
                if exists is None:
                    raise UserInputError(f"system 不存在: {system_id}")

                if action == "set_projects" and project_ids is None:
                    # 覆盖语义的破坏性操作：缺参不能等同于“清空全部归属”。
                    raise PayloadValidationError(
                        "set_projects 必须显式提供 project_ids；"
                        "如需清空全部归属，请明确传入空列表（或后续使用 allow_empty 开关）"
                    )
                pid_uuids = [uuid.UUID(str(p)) for p in (project_ids or [])]
                if action == "set_projects":
                    await _assert_projects_have_profile(session, pid_uuids)
                    before_ids = await get_system_project_ids(
                        session, system_id=system_id
                    )
                    await set_system_projects(
                        session,
                        system_id=system_id,
                        project_ids=pid_uuids,
                    )
                    after_ids = set(pid_uuids)
                    await write_audit_log(
                        session,
                        actor=key_id_actor,
                        action="set_projects",
                        target_type="system",
                        target_id=system_id,
                        detail={
                            "added": sorted(str(p) for p in after_ids - before_ids),
                            "removed": sorted(str(p) for p in before_ids - after_ids),
                        },
                    )
                    return ManageSystemOutput(
                        action="set_projects",
                        system_id=str(system_id),
                        project_count=len(pid_uuids),
                    )

                if action == "add_projects":
                    await _assert_projects_have_profile(session, pid_uuids)
                    added = await add_system_projects(
                        session, system_id=system_id, project_ids=pid_uuids
                    )
                    await write_audit_log(
                        session,
                        actor=key_id_actor,
                        action="add_projects",
                        target_type="system",
                        target_id=system_id,
                        detail={
                            "project_ids": sorted(str(p) for p in pid_uuids),
                            "added_count": added,
                        },
                    )
                    return ManageSystemOutput(
                        action="add_projects",
                        system_id=str(system_id),
                        added_count=added,
                    )

                if action == "remove_projects":
                    removed = await remove_system_projects(
                        session, system_id=system_id, project_ids=pid_uuids
                    )
                    await write_audit_log(
                        session,
                        actor=key_id_actor,
                        action="remove_projects",
                        target_type="system",
                        target_id=system_id,
                        detail={
                            "project_ids": sorted(str(p) for p in pid_uuids),
                            "removed_count": removed,
                        },
                    )
                    return ManageSystemOutput(
                        action="remove_projects",
                        system_id=str(system_id),
                        removed_count=removed,
                    )

                if action == "bind_keys":
                    updated = await update_access_key_systems(
                        session,
                        system_ids=[system_id],
                        key_ids=_normalize_uuid_list(key_ids),
                        role_filter=role_filter,
                        grant_all=grant_all,
                        actor=key_id_actor,
                    )
                    return ManageSystemOutput(
                        action="bind_keys",
                        system_id=str(system_id),
                        affected_key_ids=[str(k.id) for k in updated],
                    )

                if action == "unbind_keys":
                    updated = await remove_access_key_systems(
                        session,
                        system_ids=[system_id],
                        key_ids=_normalize_uuid_list(key_ids),
                        role_filter=role_filter,
                        grant_all=grant_all,
                        actor=key_id_actor,
                    )
                    return ManageSystemOutput(
                        action="unbind_keys",
                        system_id=str(system_id),
                        affected_key_ids=[str(k.id) for k in updated],
                    )

                raise UserInputError(f"未知 action: {action}")
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    async def manage_project_profile(
        action: Literal["create", "update"] = Field(description="操作类型"),
        profile: ProjectProfileInput = Field(description="项目画像内容"),
        project_id: uuid.UUID | None = Field(
            default=None,
            description=(
                "归属项目 ID。create 时可省略，省略时服务端自动生成并返回"
                "（project_id 出参）；update 时必填（与既有 ProjectProfile 同项目）"
            ),
        ),
        node_id: uuid.UUID | None = Field(
            default=None, description="update 时指定现有 ProjectProfile 节点 ID"
        ),
    ) -> ManageProjectProfileOutput:
        """直接写入/更新 ProjectProfile 节点（不走审批流，状态直接 approved）。

        Admin 工具。ProjectProfile 为项目级元信息（技术栈/架构/约定/团队），
        admin 直接维护无需审批。create 新建节点，update 更新已有节点（需传 node_id）。

        入门体验优化：create 时若未传 project_id，服务端自动生成新项目 ID
        并通过出参 project_id 返回，调用方无需预先自行生成 UUID。
        """
        try:
            if not _is_absolute_any_platform(profile.work_dir):
                # PayloadValidationError：经 except 里的 to_tool_error 转成 ToolError，
                # 文案随「参数校验失败: …」透出（裸 ValueError 会被吞成泛化错误）
                raise PayloadValidationError(
                    f"work_dir 必须是绝对路径（当前: {profile.work_dir}），"
                    "用于定位项目工作目录"
                )
            profile_id = _resolve_profile_id(project_id)
            if project_id is not None:
                validate_project_access(project_id)
            lifespan_ctx = get_lifespan_context()
            key_id = get_current_key_id()

            out: ManageProjectProfileOutput | None = None
            embed_project_id: uuid.UUID | None = None
            embed_node_id: uuid.UUID | None = None

            async with transactional_session() as session:
                if action == "create":
                    props = _profile_properties(profile)
                    node = await create_node(
                        session,
                        graph_store=lifespan_ctx.graph_store,
                        embedding_client=lifespan_ctx.embedding_client,
                        project_id=profile_id,
                        node_type="ProjectProfile",
                        title=profile.title,
                        content=profile.content,
                        properties=props,
                        tags=profile.tags,
                        created_by=key_id,
                        # 画像不依赖向量即可用；向量由后台补，避免 embedding 故障
                        # 阻塞建档/建 Key。
                        generate_vector=False,
                    )
                    # create 时若项目已存在其他 approved 画像，附 warning 提示
                    # （"取最新画像"策略下重复画像会静默漂移）
                    existing = await _has_approved_profile(
                        session, profile_id, node.id
                    )
                    out = ManageProjectProfileOutput(
                        project_id=profile_id,
                        node_id=node.id,
                        action="create",
                        status=node.status,
                        version=node.version,
                        warning=(
                            "该项目已存在其他 approved 画像节点，get_project_info"
                            " 将取最新一条" if existing else None
                        ),
                    )
                    embed_project_id, embed_node_id = profile_id, node.id
                elif action == "update":
                    if not node_id:
                        raise UserInputError("update 操作必须指定 node_id")
                    # 校验目标节点确实是 ProjectProfile（防跨类型修改导致语义漂移）
                    from mem_lake.knowledge.repository import get_node

                    target = await get_node(session, node_id)
                    if target.type != "ProjectProfile":
                        raise UserInputError(
                            f"node_id 非 ProjectProfile 类型: {target.type}，"
                            "manage_project_profile 仅维护项目画像节点"
                        )
                    props = _profile_properties(profile)
                    node = await update_node(
                        session,
                        graph_store=lifespan_ctx.graph_store,
                        embedding_client=lifespan_ctx.embedding_client,
                        node_id=node_id,
                        title=profile.title,
                        content=profile.content,
                        properties=props,
                        tags=profile.tags,
                        actor=key_id,
                        regenerate_vector=False,
                    )
                    # 先清旧向量：异步补向量完成前，旧内容的语义向量不能继续参与检索。
                    await delete_node_embeddings(session, node_ids=[node.id])
                    # ProjectProfile 节点必归属项目（画像链路 project_id 恒有值）
                    assert node.project_id is not None
                    out = ManageProjectProfileOutput(
                        # 出参 project_id 取实际节点归属，而非调用方传入/生成的 profile_id
                        project_id=node.project_id,
                        node_id=node.id,
                        action="update",
                        status=node.status,
                        version=node.version,
                    )
                    embed_project_id, embed_node_id = node.project_id, node.id
                else:
                    raise UserInputError(f"未知 action: {action}")

            # commit 后再入队；入队失败仅告警，不阻断画像可用性。
            if embed_node_id is not None:
                await _safe_enqueue_embed(embed_project_id, [embed_node_id])
            assert out is not None
            return out
        except (NodeNotFoundError, SchemaValidationError, PayloadValidationError, ValueError) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=WRITE_TOOL_ANNOTATIONS)
    async def reindex_project_vectors(
        project_id: uuid.UUID | None = Field(
            default=None,
            description="归属项目 ID；缺省/null 表示全库重嵌（含悬浮需求）",
        ),
        batch_size: int = Field(
            default=50, description="后台批量向量化每批节点数（默认 50）"
        ),
    ) -> ReindexOutput:
        """异步重建项目或全库知识节点的向量（admin 运维工具）。

        本工具立即返回任务 ID（task_id），真正的向量重嵌在后台分批执行，
        避免同步执行导致的 MCP 调用超时。提交后通过 get_reindex_status 轮询进度。
        project_id 缺省时全库重嵌，项目节点与悬浮需求走同一扫描和写回流程。
        已有能覆盖请求范围的任务时直接返回该任务；全库请求与项目范围任务冲突时明确报错。
        仅重建 approved 且未软删的节点。
        """
        try:
            if project_id is not None:
                validate_project_access(project_id)
            batch_size = max(1, min(int(batch_size), 500))
            actor = get_current_key_id()

            existing = await find_running_task(project_id)
            if existing is not None:
                if project_id is None and existing.project_id is not None:
                    raise UserInputError(
                        f"已有项目范围重嵌任务（task_id={existing.id}，"
                        f"project_id={existing.project_id}），完成后再发起全库重嵌"
                    )
                return ReindexOutput(
                    project_id=existing.project_id,
                    task_id=existing.id,
                    reindexed=existing.reindexed or 0,
                    status=existing.status,
                )

            task_id = await start_reindex_task(
                project_id, actor, batch_size=batch_size
            )
            return ReindexOutput(
                project_id=project_id, task_id=task_id, reindexed=0, status="pending"
            )
        except (NodeNotFoundError, ValueError) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)
    async def get_reindex_status(
        task_id: uuid.UUID = Field(description="reindex_project_vectors 返回的任务 ID"),
    ) -> ReindexStatusOutput:
        """查询异步重嵌任务的进度与状态（admin 运维工具）。"""
        try:
            task = await get_task_record(task_id)
            if task is None:
                raise UserInputError(f"任务不存在: {task_id}")
            # 节点级补向量任务（审批异步嵌入）project_id 可为 NULL。
            return ReindexStatusOutput(
                task_id=task.id,
                project_id=task.project_id,
                status=task.status,
                total=task.total,
                processed=task.processed,
                reindexed=task.reindexed,
                error=task.error,
                started_at=task.started_at,
                finished_at=task.finished_at,
                created_at=task.created_at,
            )
        except ValueError as e:
            raise to_tool_error(e) from e


# ============================================================================
# 转换辅助函数
# ============================================================================


async def _has_approved_profile(
    session: AsyncSession,
    project_id: uuid.UUID,
    exclude_node_id: uuid.UUID,
) -> bool:
    """判断项目下是否存在其他 approved 画像节点（供 create 提示）。

    exclude_node_id 排除本次新建的画像（避免自检）。
    """
    from sqlalchemy import select

    from mem_lake.knowledge.models import KnowledgeNode
    from mem_lake.search.filters import node_active_approved

    stmt = (
        select(KnowledgeNode.id)
        .where(KnowledgeNode.project_id == project_id)
        .where(KnowledgeNode.type == "ProjectProfile")
        .where(*node_active_approved())
        .where(KnowledgeNode.id != exclude_node_id)
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none() is not None


def _is_absolute_any_platform(value: str) -> bool:
    """work_dir 是 agent 本机路径：Windows 盘符 / UNC / POSIX 皆算绝对路径。

    不校验存在性——MemLake 跑在 Docker 内、未挂载 agent 工作树。
    """
    if not value:
        return False
    return PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()


async def _assert_projects_have_profile(
    session: AsyncSession, project_ids: list[uuid.UUID]
) -> None:
    """项目 UUID 必须已有 approved 的 ProjectProfile 画像，否则拒绝。

    项目名在全系统只存于 ProjectProfile 节点（system_project 表只有 UUID 对），
    无画像的项目会让 PM/Dev 只看到 UUID、无法判断是哪个项目 —— 属「幽灵项目」。
    """
    if not project_ids:
        return
    uniq = list(dict.fromkeys(project_ids))
    # 用「按 project_id 去重」的存在性查询：list_project_profiles 的 LIMIT 是全局的
    # （created_at 倒序取前 N 行），某项目画像过多时会把其他项目的画像挤出结果集，
    # 导致「已建档项目」被误判为「尚未建档」。
    ok = await list_project_ids_with_profile(session, project_ids=uniq)
    missing = [str(p) for p in uniq if p not in ok]
    if missing:
        # 用 PayloadValidationError（而非裸 ValueError）：to_tool_error 会保留其文案，
        # 裸 ValueError 会被吞成「工具调用失败: ValueError」，运维拿不到修复指引。
        raise PayloadValidationError(
            f"以下项目尚未创建画像（无项目名称/工作目录），无法挂载：{', '.join(missing)}。"
            "请先用 manage_project_profile action=create 并指定 project_id 建画像后再试。"
        )


def _profile_properties(profile: "ProjectProfileInput") -> dict[str, Any]:
    """合并 work_dir/repo 到 properties 副本，避免修改入参。

    work_dir 无条件写入（工具层已强制必填）；repo 仍按非空写入。
    """
    props: dict[str, Any] = dict(profile.properties or {})
    props["work_dir"] = profile.work_dir
    if profile.repo is not None:
        props["repo"] = profile.repo
    return props


def _project_scope_list(access_key: AccessKey) -> list[str]:
    """AccessKey.project_scope（dict/list 两形态）→ 项目 ID 字符串列表。"""
    scope = access_key.project_scope
    if isinstance(scope, dict):
        return [str(p) for p in scope.get("projects", [])]
    return [str(x) for x in (scope or [])]


def _system_scope_list(access_key: AccessKey) -> list[str]:
    """AccessKey.project_scope.systems → system ID 字符串列表。"""
    scope = access_key.project_scope
    if isinstance(scope, dict):
        return [str(s) for s in scope.get("systems", [])]
    return []


def _read_only_flag(access_key: AccessKey) -> bool:
    """旧 Key 未声明 read_only 时保持原有完整角色工具面。"""
    scope = access_key.project_scope
    return bool(scope.get("read_only", False)) if isinstance(scope, dict) else False


def _to_key_list_output(keys: Sequence[AccessKey]) -> AccessKeyListOutput:
    """AccessKey 列表 → AccessKeyListOutput 装配。"""
    items = [_to_access_key_output(k) for k in keys]
    return AccessKeyListOutput(items=items, total=len(items))


def _to_access_key_output(access_key: AccessKey) -> AccessKeyOutput:
    """从 AccessKey ORM 对象构造 AccessKeyOutput。

    access_key.created_at/revoked_at 在 ORM 中为 naive datetime（列类型未带时区），
    序列化为 ISO 串时缺少偏移，不满足 MCP 输出 schema 的 date-time（RFC 3339）校验。
    此处统一补 UTC 时区，使其输出带偏移，通过 schema 校验。
    """
    # created_at 恒有值（server_default now），仅需补时区；断言其非空以便类型收敛
    created_at = ensure_utc(access_key.created_at)
    assert created_at is not None
    return AccessKeyOutput(
        key_id=access_key.id,
        role=access_key.role,
        name=access_key.name,
        owner=access_key.owner,
        project_scope=_project_scope_list(access_key),
        system_scope=_system_scope_list(access_key),
        status=access_key.status,
        lax_mode=bool(access_key.lax_mode),
        read_only=_read_only_flag(access_key),
        created_at=created_at,
        revoked_at=ensure_utc(access_key.revoked_at),
    )
