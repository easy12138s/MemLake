"""统一过滤条件：项目、节点类型、审批状态、软删除、标签、时间范围编译为 SQL/Cypher WHERE。

对齐 PDD 3.3"支持过滤条件：项目、角色权限、知识状态（仅 approved）、标签、时间范围"。
FilterSpec 作为三引擎统一的过滤契约，编译为各引擎对应的 WHERE 子句，保证过滤条件一致。
图遍历层（AGE）只过滤 project_id（图节点不存 status/is_deleted/tags/created_at 字段），
完整过滤在 PG 表关联阶段完成。
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ARRAY, Text, cast
from sqlalchemy.sql.elements import ColumnElement

from mem_lake.errors import UserInputError

# 注意：mem_lake.knowledge 的任何模块级导入（含 schema）都会触发
# knowledge.__init__ → repository → filters（部分初始化）的循环
#（test_fusion 单独收集时实触发）——KnowledgeNode 与 NODE_TYPES
# 均在函数体内延迟导入


@dataclass(frozen=True)
class FilterSpec:
    """三引擎统一过滤条件。

    默认值对齐 PDD：
    - status="approved"：未审批内容不参与检索（PDD 3.4）
    - exclude_deleted=True：软删除节点不可见
    - project_id：检索侧项目隔离（应用层 validate_project_access 之外的过滤维度）。
      None 表示该维度不过滤——悬浮需求（project_id 为空）的冲突检测依赖此语义，
      新增检索接口必须显式传入 filters 以明确隔离边界。
    """

    project_id: uuid.UUID | None = None
    project_ids: tuple[uuid.UUID, ...] | None = None
    system_id: uuid.UUID | None = None
    node_types: tuple[str, ...] | None = None
    status: str = "approved"
    exclude_deleted: bool = True
    tags: tuple[str, ...] | None = None
    tags_op: str = "all"  # tags 匹配语义：all=AND（默认，JSONB @>），any=OR（JSONB &&）
    created_after: datetime | None = None
    created_before: datetime | None = None

    def __post_init__(self) -> None:
        """校验 node_types 必须在 NODE_TYPES 白名单内，非法类型立即抛错。"""
        if self.node_types is not None:
            from mem_lake.knowledge.schema import NODE_TYPES

            invalid = set(self.node_types) - NODE_TYPES
            if invalid:
                raise UserInputError(
                    f"非法节点类型: {sorted(invalid)}，合法类型: {sorted(NODE_TYPES)}"
                )
        if self.tags_op not in ("all", "any"):
            raise UserInputError(
                f"非法 tags_op: {self.tags_op!r}，合法值: all/any"
            )


def compile_sqlalchemy(spec: FilterSpec | None) -> list[ColumnElement[bool]]:
    """编译 FilterSpec 为 SQLAlchemy WHERE 子句列表。

    供 VectorSearcher/FullTextSearcher/GraphSearcher 的 select().where(*clauses) 使用。
    spec=None 时返回空列表（不过滤），由调用方决定是否强制要求 project_id。
    图遍历（GraphSearcher）也在 PG 表关联阶段用本函数过滤项目隔离（AGE 图节点
    不存 status/is_deleted/tags/created_at，完整过滤在 PG 阶段）。
    """
    if spec is None:
        return []

    from mem_lake.knowledge.models import KnowledgeNode

    clauses: list[ColumnElement[bool]] = []

    if spec.project_id is not None:
        clauses.append(KnowledgeNode.project_id == spec.project_id)

    if spec.project_ids:
        clauses.append(KnowledgeNode.project_id.in_(spec.project_ids))

    if spec.system_id is not None:
        clauses.append(KnowledgeNode.system_id == spec.system_id)

    if spec.node_types:
        clauses.append(KnowledgeNode.type.in_(spec.node_types))

    # status 默认 "approved"，显式传入空字符串表示不过滤状态
    if spec.status:
        clauses.append(KnowledgeNode.status == spec.status)

    if spec.exclude_deleted:
        clauses.append(KnowledgeNode.is_deleted.is_(False))

    if spec.tags:
        if spec.tags_op == "any":
            # JSONB ?| 操作符（has_any）：tags 数组包含 spec.tags 中任意一项即匹配（OR）
            # ?| 右操作数必须是 text[]，需显式 cast，否则列表被按 jsonb 绑定导致
            # "operator does not exist: jsonb ?| jsonb / missing cast" 错误
            clauses.append(
                KnowledgeNode.tags.op("?|")(cast(list(spec.tags), ARRAY(Text)))
            )
        else:
            # 默认 all：JSONB @> 操作符（contains）：tags 数组包含 spec.tags 全部元素（AND）
            clauses.append(KnowledgeNode.tags.contains(list(spec.tags)))

    if spec.created_after is not None:
        clauses.append(KnowledgeNode.created_at >= spec.created_after)

    if spec.created_before is not None:
        clauses.append(KnowledgeNode.created_at <= spec.created_before)

    return clauses


def node_active_approved() -> list[ColumnElement[bool]]:
    """"approved 且未软删除"共享谓词（统一实现）。

    「内容可被检索」的含义 = status == 'approved' 且 is_deleted = False。
    统一收敛为本函数：
    - 各调用点 `.where(*node_active_approved())` 组合到既有条件
    - 语义与 compile_sqlalchemy 默认 FilterSpec（status="approved" + exclude_deleted）一致
    """
    from mem_lake.knowledge.models import KnowledgeNode

    return [
        KnowledgeNode.status == "approved",
        KnowledgeNode.is_deleted.is_(False),
    ]
