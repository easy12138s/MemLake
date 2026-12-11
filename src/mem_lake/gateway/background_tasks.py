"""向量重嵌后台任务管理（异步任务化 reindex）。

设计背景：
- 当前部署为单进程（Dockerfile.app CMD python -m mem_lake.main）；任务状态
  落库（reindex_task 表）保证跨重启一致且天然可审计，也为未来多 worker 部署
  预留（ACTIVE_TASKS 集合仅防 GC，防重入依赖 DB 状态而非进程内集合）。
- reindex_project_vectors 工具提交即返回 task_id，真正重嵌由本模块的
  _reindex_worker 在后台协程执行，避免客户端 MCP 调用超时。
- worker 内部采用批量 embed + offset 分页遍历全部节点 + 每批独立事务，
  减少 HTTP 往返，避免长事务与分页遗漏。
- 防重入：同一项目已有 pending/running 任务时，新提交直接返回已有 task_id，
  避免客户端超时重试又触发全量重嵌。
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, cast

from sqlalchemy import CursorResult, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mem_lake.embedding.client import EmbeddingClient, get_embedding_client
from mem_lake.gateway.dependencies import (
    readonly_session,
    transactional_session,
)
from mem_lake.gateway.models import (
    TASK_STATUS_DONE,
    TASK_STATUS_FAILED,
    TASK_STATUS_PENDING,
    TASK_STATUS_RUNNING,
    ReindexTask,
)
from mem_lake.knowledge.repository import (
    batch_regenerate_vectors,
    count_nodes_by_project,
    get_nodes_by_ids,
    list_nodes_by_project,
)

logger = logging.getLogger("mem_lake.gateway.background_tasks")

# 持有进行中 asyncio.Task 引用，防止被 GC（任务在接收请求的 worker 事件循环上运行）。
# 任务完成后由 done_callback 自动移除。
ACTIVE_TASKS: set[asyncio.Task[Any]] = set()

DEFAULT_BATCH_SIZE = 50


# ============================================================================
# 任务 CRUD（落库）
# ============================================================================


async def create_task_record(
    project_id: uuid.UUID | None,
    actor: str,
    target_node_ids: list[uuid.UUID] | None = None,
) -> uuid.UUID:
    """插入一条 pending 任务记录，返回 task_id。

    target_node_ids 非空表示「仅嵌入指定节点」（审批异步嵌入场景）；
    为空表示整库重嵌（reindex）。
    """
    task_id = uuid.uuid4()
    async with transactional_session() as session:
        session.add(
            ReindexTask(
                id=task_id,
                project_id=project_id,
                status=TASK_STATUS_PENDING,
                created_by=actor,
                target_node_ids=target_node_ids,
            )
        )
    return task_id


async def get_task_record(task_id: uuid.UUID) -> ReindexTask | None:
    """按 task_id 查询任务记录（只读）。"""
    async with readonly_session() as session:
        result = await session.execute(
            select(ReindexTask).where(ReindexTask.id == task_id)
        )
        return result.scalar_one_or_none()


async def get_task_status_counts(session: AsyncSession) -> dict[str, int]:
    """重嵌任务按状态计数（可视化总览用，只读）。"""
    result = await session.execute(
        select(ReindexTask.status, func.count()).group_by(ReindexTask.status)
    )
    return {status: int(cnt) for status, cnt in result.all()}


async def find_running_task(project_id: uuid.UUID | None) -> ReindexTask | None:
    """查与请求范围冲突的 pending/running 范围任务，排除指定节点补向量任务。

    项目请求匹配同项目或能覆盖它的全库任务；全库请求返回任一项目/全库冲突，
    由调用方判断能否复用，避免把项目任务误当作全库任务。
    """
    async with readonly_session() as session:
        stmt = select(ReindexTask).where(
            ReindexTask.target_node_ids.is_(None),
            ReindexTask.status.in_([TASK_STATUS_PENDING, TASK_STATUS_RUNNING]),
        )
        if project_id is not None:
            stmt = stmt.where(
                or_(
                    ReindexTask.project_id == project_id,
                    ReindexTask.project_id.is_(None),
                )
            )
        result = await session.execute(stmt.order_by(ReindexTask.created_at.desc()))
        return result.scalars().first()


async def _patch_task(task_id: uuid.UUID, **fields: Any) -> None:
    """补丁式更新任务字段（统一带 updated_at）。独立事务。"""
    fields["updated_at"] = datetime.now(timezone.utc)
    async with transactional_session() as session:
        await session.execute(
            update(ReindexTask).where(ReindexTask.id == task_id).values(**fields)
        )


async def _claim_task(task_id: uuid.UUID) -> bool:
    """DB 抢占：将 pending 任务置为 running。影响 0 行说明已被其它 worker 抢占。

    条件更新 `WHERE id=:id AND status='pending'` 保证原子性：
    - 多 worker 部署下只允许一个 worker 将 pending → running（防重入的最终保证）。
    - 返回 True=本 worker 抢占成功；False=任务已被认领/状态非 pending。
    """
    async with transactional_session() as session:
        result = await session.execute(
            update(ReindexTask)
            .where(
                ReindexTask.id == task_id,
                ReindexTask.status == TASK_STATUS_PENDING,
            )
            .values(
                status=TASK_STATUS_RUNNING,
                started_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )
        # rowcount 是 CursorResult 的真实属性；SQLAlchemy 泛化 execute() 返回 Result，
        # 经 cast 收敛以便访问（避免 type: ignore[attr-defined] 掩盖 stub 局限）。
        return int(cast("CursorResult[Any]", result).rowcount) > 0


# ============================================================================
# 后台 worker
# ============================================================================


async def _reindex_worker(
    project_id: uuid.UUID | None,
    task_id: uuid.UUID,
    actor: str,
    batch_size: int,
    embedding_client: EmbeddingClient,
) -> None:
    """后台重嵌协程：分页遍历全部 approved 节点，批量向量化并写回。

    状态机：pending → running → done / failed。进度（processed/total）实时落库，
    供 get_reindex_status 轮询。异常时整体标记 failed 并记录 error。

    project_id 可为 None：指定节点任务表示节点可跨项目/悬浮；范围重嵌任务表示
    不添加项目过滤，由同一扫描路径覆盖项目节点与悬浮需求。
    """
    try:
        # 防重入 DB 抢占：仅当任务仍为 pending 时置 running（条件更新）。
        # 多 worker 部署下同一 pending 任务可能被多个进程认领，本语句影响 0 行
        # 即已被其它 worker 抢占，直接返回，避免重复执行。ACTIVE_TASKS 仅防 GC。
        claimed = await _claim_task(task_id)
        if not claimed:
            logger.info(
                "reindex task %s 已被其它 worker 认领（状态非 pending），跳过执行",
                task_id,
            )
            return

        # 节点级嵌入任务（审批异步嵌入）：仅嵌入指定节点，跳过整库扫描
        task = await get_task_record(task_id)
        if task is not None and task.target_node_ids:
            await _embed_specific_nodes(
                task, task_id, actor, batch_size, embedding_client
            )
            return

        # 范围扫描：project_id 非空时按项目过滤，None 时全库；指定节点任务已在上方返回。
        async with transactional_session() as session:
            total = await count_nodes_by_project(
                session, project_id=project_id, status="approved"
            )
        await _patch_task(task_id, total=total)

        processed = 0
        offset = 0
        while True:
            async with transactional_session() as session:
                nodes = await list_nodes_by_project(
                    session,
                    project_id=project_id,
                    status="approved",
                    limit=batch_size,
                    offset=offset,
                    order_by="id",
                )
                if not nodes:
                    break
                await batch_regenerate_vectors(
                    session,
                    embedding_client=embedding_client,
                    nodes=nodes,
                    actor=actor,
                )
            processed += len(nodes)
            await _patch_task(task_id, processed=processed, reindexed=processed)
            offset += batch_size

        await _patch_task(
            task_id,
            status=TASK_STATUS_DONE,
            reindexed=processed,
            finished_at=datetime.now(timezone.utc),
        )
        logger.info(
            "reindex task %s done: project=%s reindexed=%d",
            task_id,
            project_id,
            processed,
        )
    except Exception as exc:  # noqa: BLE001 - 需捕获所有异常以落库失败原因
        logger.exception("reindex task %s failed: %s", task_id, exc)
        await _patch_task(
            task_id,
            status=TASK_STATUS_FAILED,
            error=str(exc)[:2000],
            finished_at=datetime.now(timezone.utc),
        )


async def _embed_specific_nodes(
    task: ReindexTask,
    task_id: uuid.UUID,
    actor: str,
    batch_size: int,
    embedding_client: EmbeddingClient,
) -> None:
    """节点级嵌入协程：仅嵌入 task.target_node_ids 指定的节点。

    供审批异步嵌入使用。分批加载节点（避免单次 IN 过大）→ 批量向量化写回，
    进度实时落库，状态机与整库重嵌一致（pending → running → done / failed）。
    """
    node_ids = list(task.target_node_ids or [])
    total = len(node_ids)
    await _patch_task(task_id, total=total)

    processed = 0
    for i in range(0, total, batch_size):
        batch_ids = node_ids[i : i + batch_size]
        async with transactional_session() as session:
            nodes = await get_nodes_by_ids(
                session, node_ids=batch_ids, status="approved"
            )
            if nodes:
                await batch_regenerate_vectors(
                    session,
                    embedding_client=embedding_client,
                    nodes=nodes,
                    actor=actor,
                )
            processed += len(batch_ids)
        await _patch_task(task_id, processed=processed, reindexed=processed)

    await _patch_task(
        task_id,
        status=TASK_STATUS_DONE,
        reindexed=processed,
        finished_at=datetime.now(timezone.utc),
    )
    logger.info(
        "embed-nodes task %s done: project=%s embedded=%d",
        task_id,
        task.project_id,
        processed,
    )


def _spawn_worker(
    project_id: uuid.UUID | None,
    task_id: uuid.UUID,
    actor: str,
    batch_size: int,
    embedding_client: EmbeddingClient,
) -> asyncio.Task[Any]:
    """创建 _reindex_worker 后台协程并挂到 ACTIVE_TASKS。

    统一三处调用点（start_embed_nodes_task / start_reindex_task /
    reconcile_orphan_tasks）的 create_task + 防 GC + done_callback 模式。
    """
    task = asyncio.create_task(
        _reindex_worker(project_id, task_id, actor, batch_size, embedding_client)
    )
    ACTIVE_TASKS.add(task)
    task.add_done_callback(ACTIVE_TASKS.discard)
    return task


async def _start_task(
    project_id: uuid.UUID | None,
    actor: str,
    batch_size: int | None,
    *,
    target_node_ids: list[uuid.UUID] | None,
) -> tuple[uuid.UUID, int]:
    """建任务记录 + 启动后台 worker（start_embed_nodes_task / start_reindex_task 共用信封）。"""
    size = batch_size or DEFAULT_BATCH_SIZE
    task_id = await create_task_record(project_id, actor, target_node_ids=target_node_ids)
    _spawn_worker(project_id, task_id, actor, size, get_embedding_client())
    return task_id, size


async def start_embed_nodes_task(
    project_id: uuid.UUID | None,
    node_ids: list[uuid.UUID],
    actor: str,
    batch_size: int | None = None,
) -> uuid.UUID:
    """异步提交「仅嵌入指定节点」任务：建记录 + 启动后台 worker，返回 task_id。

    用于审批通过后将新建节点（暂无 node_embedding 向量记录）的向量化延迟到后台执行，
    彻底解耦审批 MCP 调用与 embedding 耗时，避免大批次审批超时。
    project_id 允许为空：悬浮 system 需求（project_id=None）节点嵌入只需按
    node_ids 定位，无需项目过滤。
    """
    if not node_ids:
        raise ValueError("start_embed_nodes_task: node_ids 不能为空")
    task_id, _ = await _start_task(
        project_id, actor, batch_size, target_node_ids=list(node_ids)
    )
    logger.info(
        "embed-nodes task %s started: project=%s node_count=%d",
        task_id,
        project_id,
        len(node_ids),
    )
    return task_id


async def start_reindex_task(
    project_id: uuid.UUID | None, actor: str, batch_size: int | None = None
) -> uuid.UUID:
    """异步提交项目/全库重嵌任务：建记录 + 启动后台 worker，返回 task_id。"""
    task_id, size = await _start_task(project_id, actor, batch_size, target_node_ids=None)
    logger.info(
        "reindex task %s started: project=%s batch_size=%d", task_id, project_id, size
    )
    return task_id


# ============================================================================
# 启动对账
# ============================================================================


async def reconcile_orphan_tasks() -> int:
    """启动期处理残留的 pending/running 任务。

    - 节点级嵌入任务（target_node_ids 非空）：重启后仍需补向量，重置为 pending
      并重新启动 worker（节点可能仍缺向量）。
    - 整库重嵌任务：原 worker 已不复存在，置为 failed 以便 admin 重新发起。

    避免任务永远停留在「进行中」误导轮询，也避免重启后节点永久缺向量。
    """
    async with transactional_session() as session:
        result = await session.execute(
            select(ReindexTask).where(
                ReindexTask.status.in_([TASK_STATUS_PENDING, TASK_STATUS_RUNNING])
            )
        )
        tasks = result.scalars().all()

    reconciled = 0
    embedding_client = get_embedding_client()
    for t in tasks:
        if t.target_node_ids:
            # 节点级嵌入：重启后重新入队补向量
            await _patch_task(
                t.id,
                status=TASK_STATUS_PENDING,
                error=None,
                finished_at=None,
            )
            _spawn_worker(
                t.project_id, t.id, t.created_by, DEFAULT_BATCH_SIZE, embedding_client
            )
        else:
            await _patch_task(
                t.id,
                status=TASK_STATUS_FAILED,
                error="服务器重启前 worker 未结束，已置为失败，请重新发起",
                finished_at=datetime.now(timezone.utc),
            )
        reconciled += 1
    logger.info("reconciled %d orphan reindex tasks", reconciled)
    return reconciled
