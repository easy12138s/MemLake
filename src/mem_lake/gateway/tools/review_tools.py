"""审批类工具：admin 对 pending_review 批次的查询与决策。

工具职责：转发 approval/service 的查询与审批操作，不在工具层写业务逻辑。
review_approve 是唯一触发知识图谱写入的入口（原子性写入由 service 层完成）。

包含工具（PDD 6.1 Admin 工具表）：
- review_pending_list：查询待审批批次队列（含超期标记）
- review_batch_detail：查看批次内所有审批项详情
- review_approve：审批通过批次（原子性写入图谱 + 冲突检测）
- review_reject：审批退回批次（附原因，不写入图谱）

设计要点：
- 角色 RBAC 由中间件层控制（admin 专属），本文件不区分角色
- review_approve/review_reject 控制事务边界，service 层不 commit
- conflict_hint 仅作提示不阻断审批（PDD 3.4）
"""

import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from mem_lake.approval.models import (
    ApprovalBatch,
    build_created_nodes_payload,
    collect_created_node_ids,
    count_created_edges,
)
from mem_lake.approval.repository import (
    count_batches_by_submission,
    count_pending_batches,
    list_batches_by_submission,
    list_pending_batches,
)
from mem_lake.approval.service import (
    BatchNotFoundError,
    BatchStatusError,
    PayloadValidationError,
    auto_process_batch,
    get_batch_detail,
)
from mem_lake.approval.service import (
    review_approve as approval_review_approve,
)
from mem_lake.approval.service import (
    review_reject as approval_review_reject,
)
from mem_lake.config import get_settings
from mem_lake.errors import UserInputError
from mem_lake.gateway.dependencies import (
    get_current_key_id,
    get_current_role,
    readonly_session,
    transactional_session,
)
from mem_lake.gateway.tools._shared import (
    NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS,
    READ_TOOL_ANNOTATIONS,
    ApprovalResultOutput,
    CompactOutputModel,
    _safe_enqueue_embed,
    ensure_utc,
    get_lifespan_context,
    to_tool_error,
)
from mem_lake.knowledge.repository import NodeNotFoundError, VersionConflictError
from mem_lake.knowledge.schema import SchemaValidationError

if TYPE_CHECKING:
    # 仅类型标注用：_to_pending_batch_item/_to_batch_detail_output 接收 ApprovalBatch ORM 对象
    from mem_lake.approval.models import ApprovalBatch

logger = logging.getLogger("mem_lake.gateway.tools.review")


# ============================================================================
# 输出模型
# ============================================================================


class PendingBatchItem(CompactOutputModel):
    """待审批批次列表项。"""

    batch_id: uuid.UUID = Field(description="批次 ID")
    project_id: uuid.UUID | None = Field(
        default=None, description="归属项目 ID（悬浮 system 需求批次为 None）"
    )
    batch_type: str = Field(description="批次类型")
    submission_id: uuid.UUID | None = Field(
        default=None, description="批量提交分组 ID（publish_requirements 同一批共享）"
    )
    submitted_by: str = Field(description="提交者 Access Key ID")
    submitted_at: datetime = Field(description="提交时间")
    summary: str = Field(description="批次摘要")
    is_warning: bool = Field(
        description="即将超期（>7 天，阈值可配 APPROVAL_WARNING_DAYS）"
    )
    is_timeout: bool = Field(
        description="已超期（>30 天，阈值可配 APPROVAL_TIMEOUT_DAYS）"
    )


class ReviewPendingListOutput(CompactOutputModel):
    """review_pending_list 工具出参。"""

    batches: list[PendingBatchItem] = Field(description="批次列表")
    total: int = Field(description="返回数量（非总数；兼容字段，等同 returned）")
    returned: int = Field(default=0, description="本页实际返回批次数")
    has_more: bool = Field(default=False, description="offset 后是否还有下一页")


class SubmissionItemResult(CompactOutputModel):  # type: ignore[misc]
    """review_submission 单批次处理结果。"""

    batch_id: uuid.UUID
    status: str
    decision: str | None = None
    conflict_hint: dict[str, Any] | None = None
    created: list[dict[str, Any]] | None = None
    edges_created: int | None = None
    error: str | None = None


class ReviewSubmissionOutput(CompactOutputModel):  # type: ignore[misc]
    """review_submission 批量处理出参（逐批次结果）。"""

    submission_id: uuid.UUID
    action: str
    processed: int
    items: list[SubmissionItemResult]
    has_more: bool = Field(
        default=False,
        description="当前游标页之后是否还有未处理批次；不含本页 needs_human_review，"
        "不得仅凭本字段重复 auto",
    )
    remaining: int = Field(
        default=0,
        description="当前筛选下全部 pending 数，可能包含 needs_human_review 待人工批次",
    )


class SubmissionBatchItem(CompactOutputModel):  # type: ignore[misc]
    """get_submission 时间线条目。"""

    batch_id: uuid.UUID
    batch_type: str
    status: str
    summary: str
    submitted_at: datetime
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    review_comment: str | None = None
    conflict_hint: dict[str, Any] | None = None
    item_count: int


class SubmissionDetailOutput(CompactOutputModel):  # type: ignore[misc]
    """get_submission 出参：一个 submission 下全部批次时间线。"""

    submission_id: uuid.UUID
    total: int
    returned: int = 0
    batches: list[SubmissionBatchItem]


class ApprovalItemOutput(CompactOutputModel):
    """审批项详情。"""

    seq: int = Field(description="序号")
    item_type: str = Field(description="item 类型：node/edge")
    action: str = Field(description="操作：create/update/delete")
    entity_type: str = Field(description="实体类型（节点类型或边类型）")
    payload: dict[str, Any] = Field(description="审批项 payload")
    target_id: uuid.UUID | None = Field(
        default=None, description="审批通过后回填的实际节点 ID"
    )


class ReviewBatchDetailOutput(CompactOutputModel):
    """review_batch_detail 工具出参。"""

    batch_id: uuid.UUID = Field(description="批次 ID")
    project_id: uuid.UUID | None = Field(
        default=None, description="归属项目 ID（悬浮 system 需求批次为 None）"
    )
    batch_type: str = Field(description="批次类型")
    submitted_by: str = Field(description="提交者 Access Key ID")
    submitter_role: str = Field(description="提交者角色")
    summary: str = Field(description="批次摘要")
    status: str = Field(description="批次状态")
    submitted_at: datetime = Field(description="提交时间")
    reviewed_by: str | None = Field(default=None, description="审批者")
    reviewed_at: datetime | None = Field(default=None, description="审批时间")
    review_comment: str | None = Field(default=None, description="审批意见")
    conflict_hint: dict[str, Any] | None = Field(
        default=None, description="冲突检测结果（仅 approve 后有值）"
    )
    operation_id: str | None = Field(default=None, description="幂等键")
    items: list[ApprovalItemOutput] = Field(description="审批项列表")


class AutoProcessOutput(CompactOutputModel):
    """review_auto_process 工具出参。

    为 Admin Agent 设计：无冲突时 decision=auto_approved 且批次已写入图谱，
    有冲突时 decision=needs_human_review 且批次保持 pending_review 等待人工决策。
    Agent 据 decision 决定是否需向人类 admin 描述冲突并等待决策。
    """

    batch_id: uuid.UUID = Field(description="批次 ID")
    decision: str = Field(
        description="决策结果：auto_approved（自动通过）/ needs_human_review（升级人工审查）"
    )
    created: list[dict[str, Any]] | None = Field(
        default=None,
        description=(
            "已入库节点清单（decision=auto_approved 时返回）："
            "[{ref, node_id, node_type, title}]——跨批次补建边的确定性依据（ISSUE-16）"
        ),
    )
    edges_created: int | None = Field(
        default=None, description="已建立的边数量（decision=auto_approved 时返回）"
    )
    status: str = Field(
        description="批次最终状态：approved（auto_approved）/ pending_review（needs_human_review）"
    )
    conflict_hint: dict[str, Any] = Field(
        description=(
            "冲突检测详情。auto_approved 时含 has_conflict=False/checked_nodes/candidates_examined；"
            "needs_human_review 时含 has_conflict=True/conflicting_nodes/suggestion"
        )
    )
    summary: str = Field(description="批次摘要（供 Agent 向人类 admin 描述时使用）")
    batch_type: str = Field(description="批次类型")
    submitted_by: str = Field(description="提交者 Access Key ID")
    item_count: int = Field(description="审批项数量")


# ============================================================================
# 工具注册
# ============================================================================


async def _review_submission_core(
    *,
    submission_id: uuid.UUID,
    action: str,
    review_comment: str | None,
    batch_ids: list[uuid.UUID] | None,
    reviewed_by: str,
    graph_store: Any,
    embedding_client: Any,
    vector_searcher: Any,
    after_batch_id: uuid.UUID | None = None,
    limit: int = 200,
) -> ReviewSubmissionOutput:
    """按 submission_id 批量处理待审批批次（逐批次独立事务）。

    action=auto：逐批冲突检测，无冲突自动通过；有冲突保持 pending。
    action=approve/reject：逐批人工通过/退回。
    单批失败以 error 记录，不阻断其余批次。
    """
    if action not in {"auto", "approve", "reject"}:
        raise UserInputError(f"非法 action: {action}，合法值: auto/approve/reject")
    if action == "reject" and (not review_comment or not review_comment.strip()):
        raise UserInputError("action=reject 时 review_comment 不能为空")
    limit = max(1, min(int(limit), 200))

    after_submitted_at = None
    if after_batch_id is not None:
        async with readonly_session() as session:
            ref_batch = await session.get(ApprovalBatch, after_batch_id)
        if ref_batch is None or ref_batch.submission_id != submission_id:
            raise UserInputError(
                f"after_batch_id 不存在或不属于该 submission: {after_batch_id}"
            )
        after_submitted_at = ref_batch.submitted_at

    async with readonly_session() as session:
        batches = await list_pending_batches(
            session,
            submission_id=submission_id,
            batch_ids=batch_ids,
            order_asc=True,
            after_submitted_at=after_submitted_at,
            after_batch_id=after_batch_id,
            limit=limit + 1,
        )
    page_has_more = len(batches) > limit
    batches = batches[:limit]

    results: list[SubmissionItemResult] = []
    created_by_project: dict[uuid.UUID | None, list[uuid.UUID]] = {}
    for pending in batches:
        try:
            if action == "auto":
                async with transactional_session() as session:
                    result = await auto_process_batch(
                        session,
                        batch_id=pending.id,
                        reviewed_by=reviewed_by,
                        graph_store=graph_store,
                        embedding_client=embedding_client,
                        vector_searcher=vector_searcher,
                    )
                batch = result["batch"]
                created_ids = result.get("created_node_ids") or []
                if created_ids:
                    created_by_project.setdefault(batch.project_id, []).extend(
                        created_ids
                    )
                approved = result["decision"] == "auto_approved"
                results.append(
                    SubmissionItemResult(
                        batch_id=batch.id,
                        status=batch.status,
                        decision=result["decision"],
                        conflict_hint=result.get("conflict_hint"),
                        created=build_created_nodes_payload(batch) if approved else None,
                        edges_created=count_created_edges(batch) if approved else None,
                    )
                )
            elif action == "approve":
                async with transactional_session() as session:
                    batch = await approval_review_approve(
                        session,
                        batch_id=pending.id,
                        reviewed_by=reviewed_by,
                        graph_store=graph_store,
                        embedding_client=embedding_client,
                        vector_searcher=vector_searcher,
                        review_comment=review_comment,
                    )
                created_ids = collect_created_node_ids(batch)
                if created_ids:
                    created_by_project.setdefault(batch.project_id, []).extend(
                        created_ids
                    )
                results.append(
                    SubmissionItemResult(
                        batch_id=batch.id,
                        status=batch.status,
                        conflict_hint=batch.conflict_hint,
                        created=build_created_nodes_payload(batch),
                        edges_created=count_created_edges(batch),
                    )
                )
            else:  # reject
                assert review_comment is not None
                async with transactional_session() as session:
                    batch = await approval_review_reject(
                        session,
                        batch_id=pending.id,
                        reviewed_by=reviewed_by,
                        review_comment=review_comment,
                    )
                results.append(
                    SubmissionItemResult(batch_id=batch.id, status=batch.status)
                )
        except Exception as e:  # noqa: BLE001 - 单批失败不阻断其余批次
            results.append(
                SubmissionItemResult(
                    batch_id=pending.id, status="error", error=str(to_tool_error(e))
                )
            )

    for batch_project_id, node_ids in created_by_project.items():
        await _safe_enqueue_embed(batch_project_id, node_ids)

    async with readonly_session() as session:
        remaining = await count_pending_batches(
            session, submission_id=submission_id, batch_ids=batch_ids
        )

    return ReviewSubmissionOutput(
        submission_id=submission_id,
        action=action,
        processed=len(results),
        items=results,
        has_more=page_has_more,
        remaining=remaining,
    )


def register_review_tools(mcp: FastMCP) -> None:
    """注册审批类工具到 FastMCP 实例。"""

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)
    async def review_pending_list(
        project_id: uuid.UUID | None = Field(
            default=None, description="项目 ID 过滤，None 表示所有项目"
        ),
        submission_id: uuid.UUID | None = Field(
            default=None, description="批量提交分组 ID 过滤（publish_requirements）"
        ),
        limit: int = Field(default=50, description="返回数量上限"),
        offset: int = Field(default=0, description="分页偏移"),
    ) -> ReviewPendingListOutput:
        """查询待审批批次队列（含摘要、提交者、时间、超期标记）。

        Admin 工具。返回 pending_review 状态的批次列表，含超期预警标记。
        is_warning=true 表示提交超过 7 天即将超期（APPROVAL_WARNING_DAYS 可配），
        is_timeout=true 表示已超期（>30 天，APPROVAL_TIMEOUT_DAYS 可配）。
        """
        try:
            limit = max(1, min(int(limit), 200))
            offset = max(0, int(offset))
            async with readonly_session() as session:
                batches = await list_pending_batches(
                    session,
                    project_id=project_id,
                    submission_id=submission_id,
                    limit=limit + 1,
                    offset=offset,
                )
                items = [_to_pending_batch_item(b) for b in batches[:limit]]
                return ReviewPendingListOutput(
                    batches=items,
                    total=len(items),
                    returned=len(items),
                    has_more=len(batches) > limit,
                )
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)
    async def review_batch_detail(
        batch_id: uuid.UUID = Field(description="审批批次 ID"),
    ) -> ReviewBatchDetailOutput:
        """查看审批批次内所有审批项的完整内容（节点/边 payload 详情）。

        Admin 工具。审批前查看批次详情，了解提交内容后再决定 approve/reject。
        target_id 为审批通过后回填的实际节点 ID（pending_review 状态下为 None）。
        """
        try:
            async with readonly_session() as session:
                batch = await get_batch_detail(session, batch_id)
                return _to_batch_detail_output(batch)
        except Exception as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    async def review_approve(
        batch_id: uuid.UUID = Field(description="审批批次 ID"),
        review_comment: str | None = Field(
            default=None, description="审批意见（可选）"
        ),
    ) -> ApprovalResultOutput:
        """审批通过批次，原子性写入知识图谱（节点+边+审计日志同一事务）。

        Admin 工具。审批通过后：节点正式写入团队知识图谱（关系库 + 图 + 向量），可被其他 Agent 检索；
        边同步写入图；conflict_hint 返回冲突检测结果（不阻断审批，仅提示）。
        临时引用（from_ref/to_ref）在此时解析为实际节点 ID。
        """
        try:
            lifespan_ctx = get_lifespan_context()

            async with transactional_session() as session:
                batch = await approval_review_approve(
                    session,
                    batch_id=batch_id,
                    reviewed_by=get_current_key_id(),
                    graph_store=lifespan_ctx.graph_store,
                    embedding_client=lifespan_ctx.embedding_client,
                    vector_searcher=lifespan_ctx.vector_searcher,
                    review_comment=review_comment,
                )
                # 新建节点 id 取自审批后 batch.items 中 node+create 项的 target_id
                created_node_ids = collect_created_node_ids(batch)
            # 审批已提交（事务已 commit）：将新建节点（暂无 node_embedding 向量记录）
            # 异步入队补向量，复用 reindex worker，避免大批次审批阻塞 MCP 调用超时。
            # 入队失败不阻断审批结果——审批已生效，向量缺失由后续 reindex 兜底
            #（避免"审批成功但工具报错"的 Agent 误判重试窗口）。
            if created_node_ids:
                await _safe_enqueue_embed(batch.project_id, created_node_ids)
            assert batch.reviewed_at is not None  # 审批通过后 reviewed_at 必已回填（列类型可为空）
            return ApprovalResultOutput(
                batch_id=batch.id,
                status=batch.status,
                reviewed_at=batch.reviewed_at,
                conflict_hint=batch.conflict_hint,
                created=build_created_nodes_payload(batch),
                edges_created=count_created_edges(batch),
            )
        except (
            BatchNotFoundError,
            BatchStatusError,
            NodeNotFoundError,
            SchemaValidationError,
            PayloadValidationError,
            VersionConflictError,
        ) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    async def review_reject(
        batch_id: uuid.UUID = Field(description="审批批次 ID"),
        review_comment: str = Field(description="拒绝原因（必填）"),
    ) -> ApprovalResultOutput:
        """审批退回批次（附原因），不写入知识图谱。

        Admin 工具。批次状态转为 rejected（终态），不执行任何图谱写入。
        review_comment 为必填，需说明退回原因供提交者参考。
        """
        if not review_comment or not review_comment.strip():
            raise to_tool_error(UserInputError("review_comment 不能为空"))
        try:
            async with transactional_session() as session:
                batch = await approval_review_reject(
                    session,
                    batch_id=batch_id,
                    reviewed_by=get_current_key_id(),
                    review_comment=review_comment,
                )
            assert batch.reviewed_at is not None  # 审批退回后 reviewed_at 必已回填（列类型可为空）
            return ApprovalResultOutput(
                batch_id=batch.id,
                status=batch.status,
                reviewed_at=batch.reviewed_at,
                conflict_hint=None,
            )
        except (BatchNotFoundError, BatchStatusError) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    async def review_auto_process(
        batch_id: uuid.UUID = Field(description="审批批次 ID"),
    ) -> AutoProcessOutput:
        """自动处理审批批次：检测冲突，无冲突自动通过，有冲突返回详情供人工决策。

        Admin 工具，为 Agent 设计（非人类直接使用）。调用后：
        - decision="auto_approved"：批次已自动审批通过（无冲突），节点写入图谱，
          无需人工介入
        - decision="needs_human_review"：检测到冲突，批次保持 pending_review，
          Agent 需向人类 admin 描述冲突详情（节点标题/相似度/匹配属性）并等待决策，
          人类确认通过后调用 review_approve，拒绝则调用 review_reject

        冲突检测为 L0 精确关键字段兜底 + L1 候选域 + L2 关键属性 + L3 内容语义。
        L3 相似度 ≥ CONFLICT_SIMILARITY_THRESHOLD（默认 0.85，标题+正文向量对比，
        换 embedding 模型后需重新标定）。
        """
        try:
            lifespan_ctx = get_lifespan_context()

            async with transactional_session() as session:
                result = await auto_process_batch(
                    session,
                    batch_id=batch_id,
                    reviewed_by=get_current_key_id(),
                    graph_store=lifespan_ctx.graph_store,
                    embedding_client=lifespan_ctx.embedding_client,
                    vector_searcher=lifespan_ctx.vector_searcher,
                )
            batch = result["batch"]
            # 审批已提交：将新建节点（暂无 node_embedding 向量记录）异步入队补向量，
            # 复用 reindex worker；入队失败不阻断（见 review_approve）。
            created_node_ids = result.get("created_node_ids") or []
            if created_node_ids:
                await _safe_enqueue_embed(batch.project_id, created_node_ids)
            created = (
                build_created_nodes_payload(batch)
                if result["decision"] == "auto_approved"
                else None
            )
            return AutoProcessOutput(
                batch_id=batch.id,
                decision=result["decision"],
                status=batch.status,
                conflict_hint=result["conflict_hint"],
                summary=batch.summary,
                batch_type=batch.batch_type,
                submitted_by=batch.submitted_by,
                item_count=len(batch.items) if batch.items else 0,
                created=created,
                edges_created=(
                    count_created_edges(batch)
                    if result["decision"] == "auto_approved"
                    else None
                ),
            )
        except (
            BatchNotFoundError,
            BatchStatusError,
            NodeNotFoundError,
            SchemaValidationError,
            PayloadValidationError,
            VersionConflictError,
        ) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)  # type: ignore[untyped-decorator]
    async def review_submission(
        submission_id: uuid.UUID = Field(description="批量提交分组 ID"),
        action: Literal["auto", "approve", "reject"] = Field(
            default="auto",
            description="auto=逐批冲突检测自动处理（推荐）；approve/reject=逐批人工通过/退回",
        ),
        review_comment: str | None = Field(
            default=None, description="approve/reject 的审批意见；reject 时必填"
        ),
        batch_ids: list[uuid.UUID] | None = Field(
            default=None, description="可选：只处理指定批次（默认整个 submission）"
        ),
        after_batch_id: uuid.UUID | None = Field(
            default=None,
            description="keyset 分页游标：只处理该批次之后的待审批批次（上次返回的最后一个 batch_id）",
        ),
        limit: int = Field(default=200, description="单次最多处理批次数"),
    ) -> ReviewSubmissionOutput:
        """按 submission_id 批量处理待审批批次（逐批次独立事务）。

        Admin 工具。publish_requirements 产生的一个 submission 常含多条需求批次：
        - action=auto：逐批冲突检测，无冲突自动通过；有冲突的保持 pending
        - action=approve：逐批人工通过（review_comment 记录意见）
        - action=reject：逐批退回（review_comment 必填）
        单批失败以 error 返回，不阻断其余批次。has_more 仅表示当前游标页后还有
        未处理批次；needs_human_review 必须等待人类，不得仅凭 remaining 重复 auto。
        """
        try:
            lifespan_ctx = get_lifespan_context()
            return await _review_submission_core(
                submission_id=submission_id,
                action=action,
                review_comment=review_comment,
                batch_ids=batch_ids,
                reviewed_by=get_current_key_id(),
                graph_store=lifespan_ctx.graph_store,
                embedding_client=lifespan_ctx.embedding_client,
                vector_searcher=lifespan_ctx.vector_searcher,
                after_batch_id=after_batch_id,
                limit=limit,
            )
        except (BatchNotFoundError, BatchStatusError, ValueError) as e:
            raise to_tool_error(e) from e

    @mcp.tool(annotations=READ_TOOL_ANNOTATIONS)  # type: ignore[untyped-decorator]
    async def get_submission(
        submission_id: uuid.UUID = Field(description="批量提交分组 ID"),
        limit: int = Field(default=200, description="返回批次上限"),
        offset: int = Field(default=0, description="分页偏移"),
    ) -> SubmissionDetailOutput:
        """查询一个 submission 下全部批次的时间线（状态/审批人/时间/冲突提示）。

        PM/Admin 共享。非 admin 只能看到自己提交的批次；用于批量录入后的
        对账与审批审计，不需要逐批 review_batch_detail。
        """
        try:
            role = get_current_role()
            key_id = get_current_key_id()
            submitted_by = None if role == "admin" else key_id
            limit = max(1, min(int(limit), 200))
            offset = max(0, int(offset))
            async with readonly_session() as session:
                batches = await list_batches_by_submission(
                    session,
                    submission_id=submission_id,
                    submitted_by=submitted_by,
                    limit=limit,
                    offset=offset,
                )
                total = await count_batches_by_submission(
                    session, submission_id=submission_id, submitted_by=submitted_by
                )
            items = [
                SubmissionBatchItem(
                    batch_id=b.id,
                    batch_type=b.batch_type,
                    status=b.status,
                    summary=b.summary,
                    submitted_at=b.submitted_at,
                    reviewed_by=b.reviewed_by,
                    reviewed_at=b.reviewed_at,
                    review_comment=b.review_comment,
                    conflict_hint=b.conflict_hint,
                    item_count=len(b.items) if b.items else 0,
                )
                for b in batches
            ]
            return SubmissionDetailOutput(
                submission_id=submission_id,
                total=total,
                returned=len(items),
                batches=items,
            )
        except (BatchNotFoundError, BatchStatusError, ValueError) as e:
            raise to_tool_error(e) from e


# ============================================================================
# 转换辅助函数
# ============================================================================


def _to_pending_batch_item(batch: "ApprovalBatch") -> PendingBatchItem:
    """从 ApprovalBatch ORM 对象构造 PendingBatchItem。"""
    from datetime import timezone

    settings = get_settings()
    now = datetime.now(timezone.utc)
    # submitted_at 恒有值（非空列），补时区后计算批次年龄
    submitted_at = ensure_utc(batch.submitted_at)
    assert submitted_at is not None
    age_days = (now - submitted_at).days

    warning_days = settings.APPROVAL_WARNING_DAYS
    timeout_days = settings.APPROVAL_TIMEOUT_DAYS

    return PendingBatchItem(
        batch_id=batch.id,
        project_id=batch.project_id,
        batch_type=batch.batch_type,
        submission_id=getattr(batch, "submission_id", None),
        submitted_by=batch.submitted_by,
        submitted_at=submitted_at,
        summary=batch.summary,
        is_warning=warning_days <= age_days < timeout_days,
        is_timeout=age_days >= timeout_days,
    )


def _to_batch_detail_output(batch: "ApprovalBatch") -> ReviewBatchDetailOutput:
    """从 ApprovalBatch ORM 对象构造 ReviewBatchDetailOutput。"""
    return ReviewBatchDetailOutput(
        batch_id=batch.id,
        project_id=batch.project_id,
        batch_type=batch.batch_type,
        submitted_by=batch.submitted_by,
        submitter_role=batch.submitter_role,
        summary=batch.summary,
        status=batch.status,
        submitted_at=batch.submitted_at,
        reviewed_by=batch.reviewed_by,
        reviewed_at=batch.reviewed_at,
        review_comment=batch.review_comment,
        conflict_hint=batch.conflict_hint,
        operation_id=batch.operation_id,
        items=[
            ApprovalItemOutput(
                seq=item.seq,
                item_type=item.item_type,
                action=item.action,
                entity_type=item.entity_type,
                payload=item.payload,
                target_id=item.target_id,
            )
            for item in batch.items
        ],
    )
