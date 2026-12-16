"""RRF 融合排序 + 并行多引擎检索入口。

对齐 PDD 3.3/5.4：向量与全文结果通过 RRF 算法融合排序，融合在应用层完成。
PDD 硬约束：多引擎检索使用自定义轻量级融合层，并行 asyncio.gather，统一 FilterSpec 编译。

RRF 算法参考 Cormack 等人 2009 年 SIGIR 论文《Reciprocal Rank Fusion outperforms Condorcet
and individual rank learning methods》。k=60 是论文在 TREC 数据集上扫描 k=1~100 后确定的
最优默认值，已成为工业界默认（Elasticsearch、Vespa、Weaviate 等均采用）。

公式：score(d) = Σ_i 1/(k + rank_i(d))，rank 从 1 开始，同节点在多列表出现分数累加。
"""

import asyncio
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from mem_lake.config import get_settings
from mem_lake.db.session import AsyncSessionLocal
from mem_lake.embedding.client import (
    QUERY_TOKEN_BUDGET_EXCEEDED,
    EmbeddingClient,
    EmbeddingInputError,
)
from mem_lake.knowledge.graph_store import GraphStore
from mem_lake.observability.metrics import (
    RERANK_FALLBACK,
    SEARCH_ENGINE_DURATION,
    SEARCH_PHASE_DURATION,
)
from mem_lake.observability.search_timing import (
    SearchTiming,
    current_search_timing,
    search_timing_scope,
)
from mem_lake.search.filters import FilterSpec
from mem_lake.search.rerank_text import build_rerank_text

logger = logging.getLogger("mem_lake.search.fusion")

RerankContentLoader = Callable[[list[uuid.UUID]], Awaitable[dict[uuid.UUID, str]]]


async def _load_full_contents(
    node_ids: list[uuid.UUID], *, session_factory: Any = AsyncSessionLocal
) -> dict[uuid.UUID, str]:
    """按精排候选批量补读正文；调用方可注入只读 session factory。"""
    if not node_ids:
        return {}
    from mem_lake.knowledge.repository import get_nodes_by_ids

    async with session_factory() as session:
        nodes = await get_nodes_by_ids(session, node_ids=node_ids, status="approved")
    return {node.id: node.content for node in nodes}


def _observe_engine(engine: str, seconds: float, timing: SearchTiming) -> None:
    """保留 engine 直方图，并由 SearchTiming 统一记录 phase，避免重复上报。"""
    SEARCH_ENGINE_DURATION.labels(engine=engine).observe(seconds)
    timing.observe(engine, seconds)


def _observe_phase(timing: SearchTiming | None, phase: str, seconds: float) -> None:
    """hybrid 内写入单次结果；直接调用时仍保留既有 Prometheus 指标。"""
    if timing is not None:
        timing.observe(phase, seconds)
    else:
        SEARCH_PHASE_DURATION.labels(phase=phase).observe(seconds)


def _unwrap_engine_result(
    value: object,
    name: str,
    degraded: dict[str, str],
) -> list["SearchResult"]:
    """解包 gather(return_exceptions=True) 的单引擎结果并记录降级。

    出参只保留异常类型名：异常消息可能包含 DSN/SQL/内部路径，不能透给 Agent。
    详细堆栈只写服务端日志。
    """
    if isinstance(value, BaseException):
        degraded[name] = type(value).__name__
        logger.warning(
            "检索引擎 %s 失败，已降级: %s",
            name,
            type(value).__name__,
            exc_info=value,
        )
        return []
    if isinstance(value, list):
        return value
    degraded[name] = f"unexpected:{type(value).__name__}"
    return []


@dataclass
class SearchResult:
    """多引擎统一检索结果。

    向量/全文引擎的 score 是原始分数（cosine 相似度 0~1 / ts_rank_cd 0.x），
    Exact/图遍历的 score 为 None（确定性标识符命中与图遍历均无余弦分）。
    RRF 融合阶段先使用 RRF 分数，随后按命中来源映射为 score_kind 对应口径。

    数据信任字段（v1.1 新增）：
    - version：节点版本号，用于判断数据是否为最新
    - vector_generated_at：向量生成时间，用于判断向量新鲜度
    - data_age_hours：数据年龄（小时），便于调用方判断是否过期
    """

    node_id: uuid.UUID
    title: str
    content: str  # 摘要，截断前 200 字符
    node_type: str
    score: float | None
    source: str  # "vector" / "fulltext" / "exact" / "graph" / "fused"
    properties: dict[str, Any]
    tags: list[str]
    # 图遍历上下文（仅 get_requirement_context 路径填充，其他来源为 None）：
    edge_types: list[str] | None = None  # 路径边类型列表（从起点出发每一跳一个）
    graph_depth: int | None = None  # 路径跳数（1=直接关联）
    # 需求核对字段（图遍历路径填充，便于回执/跨节点核对不靠标题猜）：
    requirement_key: str | None = None  # 需求主键（非 Requirement 为 None）
    status: str | None = None  # 节点状态（approved/archived）
    source_doc: str | None = None  # 需求来源文档（properties.source_doc）
    # 数据信任字段（v1.1 新增）：
    version: int | None = None  # 节点版本号
    vector_generated_at: str | None = None  # 向量生成时间（ISO 8601）
    data_age_hours: float | None = None  # 数据年龄（小时）
    # 分数口径：vector=向量余弦；fulltext/exact=对应确定性命中保留的 RRF 分（无余弦）
    score_kind: str | None = None
    # 内部诊断：产生当前向量分数的 Facet；不进入 MCP 默认出参。
    matched_facet: str | None = None

    # fused 结果：向量命中保留余弦分；纯全文/Exact 命中保留 RRF 分。
    # 排序由 RRF 与可选 Reranker 决定，score_kind 用于区分这些分数口径。


# 摘要截断长度（PDD 3.3：返回结果含原文摘要）
SUMMARY_MAX_LENGTH = 200


def _truncate(text: str, max_length: int = SUMMARY_MAX_LENGTH) -> str:
    """截断文本为摘要长度，超出部分以省略号标记。"""
    if len(text) <= max_length:
        return text
    return text[:max_length] + "..."


def _apply_min_score(
    fused: list[SearchResult],
    fulltext_results: list[SearchResult],
    min_score: float | None,
    exact_results: list[SearchResult] | None = None,
) -> list[SearchResult]:
    """在最终截断前过滤纯向量低分候选；确定性全文/Exact 命中始终豁免。"""
    if min_score is None:
        return fused
    exempt_ids = {result.node_id for result in fulltext_results}
    exempt_ids.update(result.node_id for result in exact_results or [])
    return [
        result
        for result in fused
        if result.node_id in exempt_ids
        or result.score_kind != "vector"
        or (result.score is not None and result.score >= min_score)
    ]


def _apply_vector_scores(
    fused: list[SearchResult],
    vector_results: list[SearchResult],
    exact_results: list[SearchResult] | None = None,
) -> list[SearchResult]:
    """将融合结果的 score 替换为对应节点的向量余弦分（0~1）。

    排序仍由 RRF 决定（fused 已按 RRF 排好），此处仅替换展示/阈值用的 score。
    无向量分（仅全文命中）的节点保留原 RRF 分（不入 map）。
    """
    vector_score_map = {
        r.node_id: r.score for r in vector_results if r.score is not None
    }
    exact_ids = {result.node_id for result in exact_results or []}
    return [
        replace(r, score=vector_score_map[r.node_id], score_kind="vector")
        if r.node_id in vector_score_map
        else replace(r, score_kind="exact")
        if r.node_id in exact_ids
        else replace(r, score_kind="fulltext")
        for r in fused
    ]


async def _apply_rerank(
    fused: list[SearchResult],
    embedding_client: EmbeddingClient,
    top_n: int,
    query: str,
    *,
    content_loader: RerankContentLoader | None = None,
) -> list[SearchResult]:
    """对融合候选做 cross-encoder 精排（可选、可降级）。

    - 仅当配置启用（settings.ENABLE_RERANK 且 RERANK_MODEL_PATH 非空）且服务端已加载
      rerank 模型时执行。
    - 取 fused[:RERANK_TOP_K] 交精排，按精排分数降序重组；尾部（超出 RERANK_TOP_K）
      保持原 RRF 序，最终长度不超过 top_n。
    - 容错：任何 rerank 异常（服务不可用/未加载/响应异常）静默回退为原顺序（截断到
      top_n），不阻断检索。
    - query 超出 reranker pair token 预算时，回退原序并记录
      rerank_status=query_token_budget_exceeded；普通服务/网络异常仍是 fallback。
    - score 字段保持不变（保留向量余弦分），仅改变返回顺序。
    """
    timing = current_search_timing()
    if timing is not None:
        timing.skip("rerank")
    t_stage = time.perf_counter()
    try:
        settings = get_settings()
        if not settings.ENABLE_RERANK or not settings.RERANK_MODEL_PATH:
            if timing is not None:
                timing.rerank_status = "disabled"
            return fused[:top_n]
        if not fused:
            if timing is not None:
                timing.rerank_status = "no_candidates"
            return fused[:top_n]

        rerank_candidate = fused[: settings.RERANK_TOP_K]
        try:
            if not await embedding_client.has_rerank():
                if timing is not None:
                    timing.rerank_status = "not_ready"
                return fused[:top_n]
            full_contents = (
                await content_loader([r.node_id for r in rerank_candidate])
                if content_loader is not None
                else {}
            )
            texts = [
                build_rerank_text(
                    node_type=r.node_type,
                    title=r.title,
                    content=full_contents.get(r.node_id, r.content),
                    properties=r.properties,
                    tags=r.tags,
                )
                for r in rerank_candidate
            ]
            t_rerank = time.perf_counter()
            try:
                scores = await embedding_client.rerank(query, texts)
            finally:
                _observe_phase(timing, "rerank", time.perf_counter() - t_rerank)
            if timing is not None:
                timing.rerank_status = "executed"
        except Exception as exc:  # noqa: BLE001 - 可选精排失败必须回退，不阻断检索
            budget_exceeded = (
                isinstance(exc, EmbeddingInputError)
                and exc.error_code == QUERY_TOKEN_BUDGET_EXCEEDED
            )
            if timing is not None:
                timing.rerank_status = (
                    QUERY_TOKEN_BUDGET_EXCEEDED if budget_exceeded else "fallback"
                )
            RERANK_FALLBACK.inc()
            if budget_exceeded:
                # 输入预算问题：明确降级，不打印误导性的未处理异常堆栈。
                logger.warning(
                    "rerank query 超出 token 预算，明确降级为 RRF 原序: code=%s",
                    exc.error_code,
                )
            else:
                # 真实服务/网络/响应异常：保留诊断堆栈。
                logger.warning(
                    "rerank 精排不可用，回退 RRF 原序: %s: %s",
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
            return fused[:top_n]

        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        reranked = [rerank_candidate[i] for i in order]
        return (reranked + fused[settings.RERANK_TOP_K :])[:top_n]
    finally:
        _observe_phase(timing, "rerank_stage", time.perf_counter() - t_stage)


def rrf_fuse(
    result_lists: list[list[SearchResult]],
    k: int = 60,
    top_n: int = 10,
) -> list[SearchResult]:
    """RRF 倒数排名融合。

    参数：
        result_lists: 多个引擎的检索结果列表（每个列表内已按相关性降序排序）
        k: 平滑常数，默认 60（Cormack 2009 论文最优值）。k 越大排名差异影响越小，融合越"民主"
        top_n: 融合后返回前 N 个结果，默认 10（PDD 5.4）

    返回：
        融合后按 RRF 分数降序排序的 SearchResult 列表，长度 <= top_n。
        每个 SearchResult 的 score 替换为 RRF 分数，source 替换为 "fused"，
        其余字段保留首次出现时的值。

    边界：
        - 空列表输入返回空列表
        - 单列表输入等价于按原顺序取前 top_n（rank 单一来源）
        - 同一 node_id 在多列表出现分数累加（RRF 核心优势：多引擎一致认可得分更高）
    """
    if not result_lists:
        return []

    scores: dict[uuid.UUID, float] = defaultdict(float)
    meta: dict[uuid.UUID, SearchResult] = {}

    for result_list in result_lists:
        # rank 从 1 开始，rank=1 是第一名，RRF 分数 1/(k+1)
        for rank, result in enumerate(result_list, start=1):
            scores[result.node_id] += 1.0 / (k + rank)
            # 保留首次出现的 SearchResult（含原始 title/content/node_type 等）
            if result.node_id not in meta:
                meta[result.node_id] = result

    # 按累加 RRF 分数降序排序
    fused_sorted = sorted(scores.items(), key=lambda x: x[1], reverse=True)

    # 替换 score 与 source，截断 top_n
    return [
        replace(meta[nid], score=score, source="fused")
        for nid, score in fused_sorted[:top_n]
    ]


async def hybrid_search(
    query: str,
    embedding_client: EmbeddingClient,
    graph_store: GraphStore,
    top_k: int = 50,
    top_n: int = 10,
    filters: FilterSpec | None = None,
    graph_node_id: uuid.UUID | None = None,
    graph_depth: int = 3,
    fulltext_query: str | None = None,
    query_vector: list[float] | None = None,
    min_score: float | None = None,
    exact_terms: tuple[str, ...] = (),
) -> dict[str, Any]:
    """并行多引擎混合检索。

    向量、全文与可选 Exact 引擎并行执行并 RRF 融合；图遍历作为独立路径仅在提供
    graph_node_id 时执行（组合模式：先向量找起点，再图遍历展开），结果作为
    "graph" 字段独立返回不参与融合。

    每引擎独立 DB session：AsyncSession 非并发安全（SQLAlchemy 限制），
    asyncio.gather 共享单一 session 会触发锁竞争甚至报错；独立 session 使
    多引擎在各自连接上真并行，总延迟 ≈ max(多引擎延迟)。检索为只读操作，
    独立 session 不涉及事务一致性问题。

    分阶段耗时（A5）：embed / vector / fulltext / graph / fuse / rerank 经
    SEARCH_PHASE_DURATION 上报（查询向量与多引擎并行，不牺牲原有并行收益）。

    参数：
        query: 查询文本（向量引擎 embed_one 生成查询向量，全文引擎 websearch_to_tsquery）
        embedding_client: Embedding 客户端
        graph_store: GraphStore 实现（AGEGraphStore）
        top_k: 单引擎召回数，默认 50（PDD 5.4）
        top_n: 融合后返回数，默认 10（PDD 5.4）
        filters: 统一过滤条件
        graph_node_id: 图遍历起点节点 ID，None 时不执行图遍历
        graph_depth: 图遍历深度，默认 3
        fulltext_query: 全文引擎专用查询串（None 时用 query）——向量引擎仍用
            原 query 保语义完整；match_mode=any 的 OR 连接串在此传入

    返回：
        {"fused": [...], "vector": [...], "fulltext": [...], "exact": [...],
         "graph": [...], "fulltext_tsquery": str}
        fused 长度 <= top_n，vector/fulltext/exact 长度 <= top_k，graph 长度取决于图遍历结果。
        fulltext_tsquery 为 websearch_to_tsquery 的文本形态（分词自诊，供调用方
        解析 query_terms 回显）。
    """
    t_hybrid = time.perf_counter()
    timing = SearchTiming()
    timing.skip("rerank")

    # 延迟导入避免循环依赖：fusion 被 __init__ 导出，vector/fulltext/graph 也被导出
    from mem_lake.search.fulltext import FullTextSearcher
    from mem_lake.search.graph import GraphSearcher
    from mem_lake.search.vector import VectorSearcher

    vector_searcher = VectorSearcher(embedding_client)
    fulltext_searcher = FullTextSearcher()
    graph_searcher = GraphSearcher(graph_store)
    ft_query = fulltext_query if fulltext_query is not None else query

    # 查询向量作为并发任务：embed 独立计时，同时与多引擎并行（避免串行增加 e2e）；
    # 同一 Task 被向量引擎与 gather 等待（不重复执行），embed 进 gather 以传播异常。
    async def _embed_task() -> list[float]:
        t_embed = time.perf_counter()
        try:
            return await embedding_client.embed_one(query, prompt_name="query")
        finally:
            timing.observe("embed", time.perf_counter() - t_embed)

    if query_vector is None:
        query_vector_task = asyncio.ensure_future(_embed_task())
    else:
        timing.skip("embed")

        async def _resolved_vector() -> list[float]:
            return query_vector

        query_vector_task = asyncio.ensure_future(_resolved_vector())

    async def _vector_task() -> list[SearchResult]:
        query_vector = await query_vector_task
        t = time.perf_counter()
        try:
            async with AsyncSessionLocal() as s:
                return await vector_searcher.search_by_vector(
                    s, query_vector, top_k=top_k, filters=filters
                )
        finally:
            _observe_engine("vector", time.perf_counter() - t, timing)

    async def _exact_task() -> list[SearchResult]:
        if not exact_terms:
            timing.skip("exact")
            return []
        from mem_lake.search.exact import ExactIdentifierSearcher

        t = time.perf_counter()
        try:
            async with AsyncSessionLocal() as s:
                return await ExactIdentifierSearcher().search(
                    s, exact_terms, top_k=top_k, filters=filters
                )
        finally:
            _observe_engine("exact", time.perf_counter() - t, timing)

    async def _fulltext_task() -> list[SearchResult]:
        t = time.perf_counter()
        try:
            async with AsyncSessionLocal() as s:
                return await fulltext_searcher.search(s, ft_query, top_k, filters)
        finally:
            _observe_engine("fulltext", time.perf_counter() - t, timing)

    async def _fulltext_tsquery_task() -> str:
        t = time.perf_counter()
        try:
            async with AsyncSessionLocal() as s:
                return await fulltext_searcher.explain(s, ft_query)
        finally:
            timing.observe("fulltext_explain", time.perf_counter() - t)

    async def _graph_task() -> list[SearchResult]:
        if graph_node_id is None:
            timing.skip("graph")
            return []
        t = time.perf_counter()
        try:
            async with AsyncSessionLocal() as s:
                return await graph_searcher.traverse(
                    s, graph_node_id, depth=graph_depth, filters=filters
                )
        finally:
            _observe_engine("graph", time.perf_counter() - t, timing)

    # 并行执行 embed 与多引擎检索，总延迟 ≈ max(embed, 多引擎延迟)。
    # 任一引擎失败时降级为“其余引擎结果 + degraded 标记”，避免 embedding/
    # 图服务故障拖垮整个读路径。
    t_recall = time.perf_counter()
    try:
        raw_results = await asyncio.gather(
            _vector_task(),
            query_vector_task,
            _exact_task(),
            _fulltext_task(),
            _graph_task(),
            _fulltext_tsquery_task(),
            return_exceptions=True,
        )
    finally:
        timing.observe("recall", time.perf_counter() - t_recall)
    vector_raw, embed_raw, exact_raw, fulltext_raw, graph_raw, tsquery_raw = raw_results
    degraded: dict[str, str] = {}

    vector_results = _unwrap_engine_result(vector_raw, "vector", degraded)
    _unwrap_engine_result(embed_raw, "embed", degraded)
    exact_results = _unwrap_engine_result(exact_raw, "exact", degraded)
    fulltext_results = _unwrap_engine_result(fulltext_raw, "fulltext", degraded)
    graph_results = _unwrap_engine_result(graph_raw, "graph", degraded)
    fulltext_tsquery = tsquery_raw if isinstance(tsquery_raw, str) else ""
    if not isinstance(tsquery_raw, str) and isinstance(tsquery_raw, BaseException):
        degraded["fulltext_tsquery"] = type(tsquery_raw).__name__
        logger.warning(
            "全文 tsquery 解析失败，已降级: %s",
            type(tsquery_raw).__name__,
            exc_info=tsquery_raw,
        )

    # 向量与全文 RRF 融合。过滤前池取输入列表总长度（节点并集安全上界），
    # 避免第三路召回加入后按固定倍数提前丢候选；最终仍由 _apply_rerank 收口 top_n。
    t_fuse = time.perf_counter()
    try:
        result_lists = [vector_results, fulltext_results, exact_results]
        fused_pool = rrf_fuse(
            result_lists, k=60, top_n=sum(len(results) for results in result_lists)
        )

        # 融合结果 score 透出向量余弦分（0~1）：便于调用方判相关性，并修复
        # check_requirement_conflicts 用 r.score >= threshold(0.85) 过滤时 RRF 小数
        # 永远不触发的问题。排序仍由 RRF 决定（fused_sorted 已按 RRF 排好），此处仅
        # 替换展示/阈值用的 score；无向量分（仅全文命中）的节点保留原 RRF 分。
        fused_pool = _apply_vector_scores(fused_pool, vector_results, exact_results)
        # 阈值过滤在完整候选池形成后、Reranker/top_n 前执行，后续合格候选可以补位。
        fused_pool = _apply_min_score(fused_pool, fulltext_results, min_score, exact_results)
        fused = fused_pool
    finally:
        timing.observe("fuse", time.perf_counter() - t_fuse)

    # 精排（可降级）：服务启用 rerank 时，对融合候选做 cross-encoder 重排。
    # 排序改由精排分数决定，score 字段仍保留向量余弦分（与 "RRF 排序 + 向量 score" 的
    # 既有设计一致，不破坏冲突检测/阈值过滤语义）。服务不可用/未加载时静默回退 RRF 原序。
    t_rerank_stage = time.perf_counter()
    try:
        with search_timing_scope(timing):
            fused = await _apply_rerank(
                fused, embedding_client, top_n, query, content_loader=_load_full_contents
            )
    finally:
        # 保留替代实现的兼容：真实 _apply_rerank 自行上报；未上报的 fake/替代实现
        # 也不能让 hybrid 丢失完整精排阶段墙钟。
        if "rerank_stage" not in timing.phases_ms:
            timing.observe("rerank_stage", time.perf_counter() - t_rerank_stage)

    timing.observe("hybrid_total", time.perf_counter() - t_hybrid)
    return {
        "fused": fused,
        # 融合全量池（未按 top_n 截断）：供调用方统计真实候选数
        "fused_pool": fused_pool,
        "vector": vector_results,
        "fulltext": fulltext_results,
        "exact": exact_results,
        "graph": graph_results,
        "fulltext_tsquery": fulltext_tsquery,
        # 空 dict 表示全部引擎正常；非空时调用方应标记 degraded 并谨慎解释结果。
        "degraded": degraded,
        # 内部遥测：由请求审计收集，不进入 MCP 输出模型。
        "timing_ms": dict(timing.phases_ms),
        "rerank_status": timing.rerank_status,
    }
