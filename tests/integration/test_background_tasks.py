"""background_tasks（异步 reindex）单元测试。

覆盖：
- _reindex_worker：分页遍历全部 approved 节点、批量 embed 写回、进度/状态机、空项目
- batch_regenerate_vectors / count_nodes_by_project：批量向量化与计数
- find_running_task：仅返回 pending/running（防重入判定基础），done/failed 不返回
- reconcile_orphan_tasks：启动对账把残留 pending/running 置为 failed
- start_reindex_task：提交即返回 task_id 并调度后台 worker（任务落库、跨 worker 可用）

不依赖真实 embedding 服务：mock embedding 客户端替代。
"""

import datetime
import uuid
from unittest.mock import AsyncMock

from sqlalchemy import select

from mem_lake.db.session import AsyncSessionLocal
from mem_lake.gateway import background_tasks
from mem_lake.gateway.background_tasks import (
    TASK_STATUS_DONE,
    TASK_STATUS_FAILED,
    TASK_STATUS_PENDING,
    TASK_STATUS_RUNNING,
    _claim_task,
    _reindex_worker,
    create_task_record,
    find_running_task,
    get_task_record,
    reconcile_orphan_tasks,
    start_embed_nodes_task,
    start_reindex_task,
)
from mem_lake.gateway.models import ReindexTask
from mem_lake.knowledge.models import KnowledgeNode
from mem_lake.knowledge.repository import (
    batch_regenerate_vectors,
    count_nodes_by_project,
)


async def _seed_nodes(project_id: uuid.UUID, n: int, with_vector: bool = False) -> None:
    """向 knowledge_node 直接插入 n 个 approved 节点（绕过 AGE 图写入）。

    reindex/worker 仅读 PG 表并写回 node_embedding facet 向量（FIX-08：
    content_vector 列废弃，检索主路径走 node_embedding）。with_vector=True 时
    预置一条 content facet 向量记录（用于 batch_regenerate_vectors 覆盖写回验证）。
    """
    from mem_lake.knowledge.models import NodeEmbedding

    async with AsyncSessionLocal() as session:
        for i in range(n):
            node = KnowledgeNode(
                project_id=project_id,
                type="CodeSnippet",
                title=f"node-{i}",
                content=f"content {i}",
                status="approved",
                is_deleted=False,
                created_by="ak_seed",
                properties={"name": f"n{i}"},
                tags=[],
            )
            session.add(node)
            await session.flush()
            if with_vector:
                session.add(
                    NodeEmbedding(
                        node_id=node.id, facet="content", content_vector=[0.0] * 1024
                    )
                )
        await session.commit()


def _mock_embed(batch_client) -> None:
    """让 mock embedding 客户端按输入文本数返回等长向量列表。"""
    batch_client.embed = AsyncMock(
        side_effect=lambda texts: [[0.1] * 1024 for _ in texts]
    )


async def _projects_embedded_count(project_id: uuid.UUID) -> int:
    """统计某 project 下拥有 facet 向量记录的节点数（FIX-08：替代 content_vector 判空）。"""
    from sqlalchemy import func

    from mem_lake.knowledge.models import NodeEmbedding

    async with AsyncSessionLocal() as s:
        result = await s.execute(
            select(func.count(func.distinct(NodeEmbedding.node_id)))
            .join(KnowledgeNode, KnowledgeNode.id == NodeEmbedding.node_id)
            .where(KnowledgeNode.project_id == project_id)
        )
        return int(result.scalar() or 0)


async def test_reindex_worker_processes_all_with_pagination(init_tables, mock_embedding_client):
    """batch_size 小于节点总数时，worker 分页遍历全部节点并批量向量化。

    验证：status=done、processed==total==N、所有节点均写入 facet 向量（FIX-08）。
    """
    _mock_embed(mock_embedding_client)
    project_id = uuid.uuid4()
    await _seed_nodes(project_id, 7)

    task_id = await create_task_record(project_id, "ak_admin")
    # batch_size=3 → 7 个节点分 3 批（3/3/1）
    await _reindex_worker(project_id, task_id, "ak_admin", 3, mock_embedding_client)

    record = await get_task_record(task_id)
    assert record.status == TASK_STATUS_DONE
    assert record.total == 7
    assert record.processed == 7
    assert record.reindexed == 7
    assert record.error is None

    assert await _projects_embedded_count(project_id) == 7


async def test_reindex_worker_all_scope_includes_floating_nodes(
    init_tables, mock_embedding_client, monkeypatch
):
    """全库范围任务复用同一 worker，同时处理项目节点和悬浮需求。"""
    from sqlalchemy import delete, func, select

    from mem_lake.knowledge.models import KnowledgeNode, NodeEmbedding

    _mock_embed(mock_embedding_client)
    project_id = uuid.uuid4()
    await _seed_nodes(project_id, 1)
    async with AsyncSessionLocal() as session:
        project_node_id = await session.scalar(
            select(KnowledgeNode.id).where(KnowledgeNode.project_id == project_id)
        )
        floating = KnowledgeNode(
            project_id=None,
            system_id=uuid.uuid4(),
            type="Requirement",
            title="全库重嵌悬浮需求",
            content="floating",
            status="approved",
            is_deleted=False,
            created_by="ak_seed",
            properties={"priority": "P1"},
            tags=[],
        )
        session.add(floating)
        await session.flush()
        floating_id = floating.id
        await session.commit()

    scoped_ids = [project_node_id, floating_id]

    async def count_scoped(session, *, project_id, status="approved"):
        if project_id is not None:
            return 0
        result = await session.execute(
            select(func.count())
            .select_from(KnowledgeNode)
            .where(KnowledgeNode.id.in_(scoped_ids))
        )
        return int(result.scalar_one())

    async def list_scoped(
        session,
        *,
        project_id,
        node_type=None,
        status="approved",
        limit=100,
        offset=0,
        order_by=None,
    ):
        if project_id is not None:
            return []
        result = await session.execute(
            select(KnowledgeNode)
            .where(KnowledgeNode.id.in_(scoped_ids))
            .order_by(KnowledgeNode.id)
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    monkeypatch.setattr(background_tasks, "count_nodes_by_project", count_scoped)
    monkeypatch.setattr(background_tasks, "list_nodes_by_project", list_scoped)

    task_id = await create_task_record(None, "ak_admin")
    try:
        await _reindex_worker(None, task_id, "ak_admin", 50, mock_embedding_client)

        record = await get_task_record(task_id)
        assert record.status == TASK_STATUS_DONE
        assert record.total == 2
        assert record.processed == 2
        assert record.reindexed == 2

        async with AsyncSessionLocal() as session:
            embedded_ids = set(
                (
                    await session.execute(
                        select(NodeEmbedding.node_id).where(
                            NodeEmbedding.node_id.in_(scoped_ids)
                        )
                    )
                ).scalars()
            )
        assert embedded_ids == set(scoped_ids)
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(NodeEmbedding).where(NodeEmbedding.node_id.in_(scoped_ids))
            )
            await session.execute(
                delete(KnowledgeNode).where(KnowledgeNode.id.in_(scoped_ids))
            )
            await session.commit()


async def test_reindex_worker_empty_project(init_tables, mock_embedding_client):
    """空项目 reindex：total=0、processed=0、status=done（不报错）。"""
    _mock_embed(mock_embedding_client)
    project_id = uuid.uuid4()

    task_id = await create_task_record(project_id, "ak_admin")
    await _reindex_worker(project_id, task_id, "ak_admin", 50, mock_embedding_client)

    record = await get_task_record(task_id)
    assert record.status == TASK_STATUS_DONE
    assert record.total == 0
    assert record.processed == 0


async def test_reindex_worker_marks_failed_on_error(init_tables, mock_embedding_client):
    """embed 抛错时 worker 将任务置为 failed 并记录 error（不崩溃）。"""
    mock_embedding_client.embed = AsyncMock(side_effect=RuntimeError("embedding down"))
    project_id = uuid.uuid4()
    await _seed_nodes(project_id, 3)

    task_id = await create_task_record(project_id, "ak_admin")
    await _reindex_worker(project_id, task_id, "ak_admin", 50, mock_embedding_client)

    record = await get_task_record(task_id)
    assert record.status == TASK_STATUS_FAILED
    assert record.error is not None and "embedding down" in record.error


async def test_reindex_worker_node_scope_fills_target_nodes(
    init_tables, mock_embedding_client
):
    """节点级嵌入：仅嵌入 target_node_ids 指定的节点（审批异步嵌入路径）。

    验证：worker 跳过整库扫描，仅对指定节点批量向量化；任务 total=1、status=done，
    指定节点写入 facet 向量，其余节点无 facet 记录（FIX-08）。
    """
    _mock_embed(mock_embedding_client)
    project_id = uuid.uuid4()
    await _seed_nodes(project_id, 3)  # 3 个节点，仅嵌入其中 1 个

    async with AsyncSessionLocal() as s:
        seeded = (
            await s.execute(
                select(KnowledgeNode).where(KnowledgeNode.project_id == project_id)
            )
        ).scalars().all()
    target = seeded[0]
    other_ids = [n.id for n in seeded[1:]]

    task_id = await create_task_record(
        project_id, "ak_admin", target_node_ids=[target.id]
    )
    await _reindex_worker(project_id, task_id, "ak_admin", 50, mock_embedding_client)

    record = await get_task_record(task_id)
    assert record.status == TASK_STATUS_DONE
    assert record.total == 1
    assert record.reindexed == 1

    # FIX-08：断言 facet 记录存在性（仅目标节点有）
    from mem_lake.knowledge.models import NodeEmbedding

    async with AsyncSessionLocal() as s:
        rows = (
            await s.execute(
                select(NodeEmbedding.node_id).where(
                    NodeEmbedding.node_id.in_([target.id] + other_ids)
                )
            )
        ).scalars().all()
    embedded_ids = set(rows)
    assert target.id in embedded_ids
    for oid in other_ids:
        assert oid not in embedded_ids


async def test_start_embed_nodes_task_schedules_node_scope_worker(
    init_tables, mock_embedding_client, monkeypatch
):
    """start_embed_nodes_task 建节点级任务记录并调度后台 worker。

    验证：返回 task_id、reindex_task.target_node_ids 正确落库，且 worker 完成
    后指定节点被向量化。
    """
    import asyncio

    _mock_embed(mock_embedding_client)
    monkeypatch.setattr(
        background_tasks, "get_embedding_client", lambda: mock_embedding_client
    )
    # 捕获调度的 asyncio.Task，便于测试内 await 完成
    scheduled: list[asyncio.Task] = []
    original_create = asyncio.create_task

    def _capture(task, *a, **k):
        t = original_create(task, *a, **k)
        scheduled.append(t)
        return t

    monkeypatch.setattr(asyncio, "create_task", _capture)

    project_id = uuid.uuid4()
    await _seed_nodes(project_id, 2)
    async with AsyncSessionLocal() as s:
        seeded = (
            await s.execute(
                select(KnowledgeNode).where(KnowledgeNode.project_id == project_id)
            )
        ).scalars().all()
    target_ids = [seeded[0].id]

    task_id = await start_embed_nodes_task(project_id, target_ids, "ak_admin")
    record = await get_task_record(task_id)
    assert record.target_node_ids == target_ids

    # 驱动后台 worker 完成
    for t in scheduled:
        await t
    record = await get_task_record(task_id)
    assert record.status == TASK_STATUS_DONE
    assert record.reindexed == 1

    # FIX-08：断言 facet 记录存在性（仅目标节点被嵌入）
    from mem_lake.knowledge.models import NodeEmbedding

    async with AsyncSessionLocal() as s:
        rows = (
            await s.execute(
                select(NodeEmbedding.node_id).where(
                    NodeEmbedding.node_id.in_([seeded[0].id, seeded[1].id])
                )
            )
        ).scalars().all()
    embedded_ids = set(rows)
    assert seeded[0].id in embedded_ids
    assert seeded[1].id not in embedded_ids


async def test_claim_task_cas_single_winner(init_tables):
    """FIX-07：DB 抢占条件更新 —— 同一 pending 任务两个 worker 认领仅一方成功。

    第一个 _claim_task 成功（True，pending→running）；第二个（此时状态已非
    pending）认领失败（False）→ 不会进入执行体，避免多 worker 重复执行。
    """
    project_id = uuid.uuid4()
    task_id = await create_task_record(project_id, "ak_admin")  # status=pending

    first = await _claim_task(task_id)
    assert first is True
    # 第二次认领：状态已 running，条件更新影响 0 行 → False
    second = await _claim_task(task_id)
    assert second is False

    record = await get_task_record(task_id)
    assert record.status == TASK_STATUS_RUNNING


async def test_find_running_task_states(init_tables):
    """find_running_task 仅返回 pending/running；done/failed 不返回。"""
    project_id = uuid.uuid4()

    pending_id = await create_task_record(project_id, "ak_admin")  # pending
    running_id = uuid.uuid4()
    async with background_tasks.transactional_session() as session:
        session.add(ReindexTask(
            id=running_id, project_id=project_id, status=TASK_STATUS_RUNNING,
            created_by="ak_admin",
            started_at=datetime.datetime.now(datetime.timezone.utc),
        ))
    done_id = uuid.uuid4()
    async with background_tasks.transactional_session() as session:
        session.add(ReindexTask(
            id=done_id, project_id=project_id, status=TASK_STATUS_DONE,
            created_by="ak_admin",
        ))

    found = await find_running_task(project_id)
    assert found is not None
    # 返回最新一条 running/pending
    assert found.id in (pending_id, running_id)
    assert found.id != done_id


async def test_find_running_task_uses_range_scope_and_ignores_node_tasks(init_tables):
    """范围防重入排除节点级任务，并把全库视为项目请求的覆盖范围。"""
    from sqlalchemy import delete

    project_id = uuid.uuid4()
    task_ids: list[uuid.UUID] = []
    try:
        node_task_id = await create_task_record(
            project_id, "ak_admin", target_node_ids=[uuid.uuid4()]
        )
        task_ids.append(node_task_id)
        assert await find_running_task(project_id) is None

        project_task_id = await create_task_record(project_id, "ak_admin")
        task_ids.append(project_task_id)
        project_task = await find_running_task(project_id)
        assert project_task is not None
        assert project_task.id == project_task_id

        all_task_id = await create_task_record(None, "ak_admin")
        task_ids.append(all_task_id)
        covering_task = await find_running_task(project_id)
        assert covering_task is not None
        assert covering_task.id == all_task_id

        floating_node_task_id = await create_task_record(
            None, "ak_admin", target_node_ids=[uuid.uuid4()]
        )
        task_ids.append(floating_node_task_id)
        all_task = await find_running_task(None)
        assert all_task is not None
        assert all_task.id == all_task_id
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(delete(ReindexTask).where(ReindexTask.id.in_(task_ids)))
            await session.commit()


async def test_find_running_task_all_scope_detects_project_conflict(init_tables):
    """全库请求必须发现项目范围冲突，不能误建第二个重嵌任务。"""
    from sqlalchemy import delete

    project_task_id = await create_task_record(uuid.uuid4(), "ak_admin")
    try:
        conflict = await find_running_task(None)
        assert conflict is not None
        assert conflict.id == project_task_id
    finally:
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(ReindexTask).where(ReindexTask.id == project_task_id)
            )
            await session.commit()


async def test_reconcile_orphan_tasks(init_tables):
    """启动对账：pending/running 置为 failed，done 保持不变。"""
    project_id = uuid.uuid4()
    orphan_pending = uuid.uuid4()
    orphan_running = uuid.uuid4()
    finished = uuid.uuid4()
    async with background_tasks.transactional_session() as session:
        session.add(ReindexTask(id=orphan_pending, project_id=project_id, status=TASK_STATUS_PENDING, created_by="ak"))
        session.add(ReindexTask(id=orphan_running, project_id=project_id, status=TASK_STATUS_RUNNING, created_by="ak"))
        session.add(ReindexTask(id=finished, project_id=project_id, status=TASK_STATUS_DONE, created_by="ak"))

    orphan_count = await reconcile_orphan_tasks()
    # 至少覆盖本测试插入的 2 个残留任务（共享 DB 可能含其他测试的残留，故用 >=）
    assert orphan_count >= 2

    async with AsyncSessionLocal() as s:
        recs = (await s.execute(
            select(ReindexTask).where(ReindexTask.project_id == project_id)
        )).scalars().all()
    by_id = {r.id: r for r in recs}
    assert by_id[orphan_pending].status == TASK_STATUS_FAILED
    assert by_id[orphan_running].status == TASK_STATUS_FAILED
    assert by_id[finished].status == TASK_STATUS_DONE


async def test_start_reindex_task_schedules_worker(init_tables, mock_embedding_client, monkeypatch):
    """start_reindex_task 立即返回 task_id，并调度后台 worker 完成重嵌（落库跨进程可用）。"""
    _mock_embed(mock_embedding_client)
    monkeypatch.setattr(
        background_tasks, "get_embedding_client", lambda: mock_embedding_client
    )
    project_id = uuid.uuid4()
    await _seed_nodes(project_id, 5)

    task_id = await start_reindex_task(project_id, "ak_admin", batch_size=2)

    # 等待调度出的后台 worker 完成
    scheduled = next(iter(background_tasks.ACTIVE_TASKS))
    await scheduled

    record = await get_task_record(task_id)
    assert record.status == TASK_STATUS_DONE
    assert record.processed == 5
    assert record.total == 5


async def test_batch_regenerate_vectors_and_count(init_tables, mock_embedding_client):
    """batch_regenerate_vectors 批量写回 facet 向量；count_nodes_by_project 计数准确。"""
    _mock_embed(mock_embedding_client)
    project_id = uuid.uuid4()
    await _seed_nodes(project_id, 4, with_vector=True)  # 预置向量，验证被覆盖

    async with background_tasks.transactional_session() as session:
        nodes = await background_tasks.list_nodes_by_project(
            session, project_id=project_id, status="approved"
        )
        assert len(nodes) == 4
        count = await count_nodes_by_project(session, project_id=project_id, status="approved")
        assert count == 4

        updated = await batch_regenerate_vectors(
            session, embedding_client=mock_embedding_client, nodes=nodes, actor="ak_admin"
        )
        assert updated == 4

    # FIX-08：验证 facet 向量被覆盖为 0.1（来自 mock）
    from mem_lake.knowledge.models import NodeEmbedding

    async with AsyncSessionLocal() as s:
        recs = (
            await s.execute(
                select(NodeEmbedding.content_vector).where(
                    NodeEmbedding.node_id.in_([n.id for n in nodes])
                )
            )
        ).scalars().all()
    assert len(recs) >= 4
    assert all(vec == [0.1] * 1024 for vec in recs)
