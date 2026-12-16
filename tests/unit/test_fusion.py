"""fusion 单元测试：fused 分数透出向量余弦（P4）。"""

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from mem_lake.search.fusion import SearchResult, _apply_vector_scores, rrf_fuse


def _make(node_id, score, source="vector"):
    return SearchResult(
        node_id=node_id,
        title="t",
        content="c",
        node_type="CodeSnippet",
        score=score,
        source=source,
        properties={},
        tags=[],
    )


def test_apply_vector_scores_overrides_fused_with_cosine():
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    vector_results = [_make(a, 0.83), _make(b, 0.55)]
    # fused 初始为 RRF 小数（模拟 rrf_fuse 输出）
    fused = [_make(a, 0.016, "fused"), _make(b, 0.0159, "fused"), _make(c, 0.0158, "fused")]

    out = _apply_vector_scores(fused, vector_results)

    by_id = {r.node_id: r for r in out}
    assert by_id[a].score == 0.83  # 透出余弦，非 RRF 小数
    assert by_id[b].score == 0.55
    # 无向量分的节点保留 RRF 分
    assert by_id[c].score == 0.0158
    # 顺序保持 RRF 排序（a 在前）
    assert out[0].node_id == a


def test_apply_vector_scores_empty_vector_map_returns_unchanged():
    a = uuid.uuid4()
    fused = [_make(a, 0.016, "fused")]
    out = _apply_vector_scores(fused, [])
    assert out[0].score == 0.016


def test_rrf_fuse_still_assigns_rrf_scores():
    # rrf_fuse 本身行为不变（分数仍为 RRF 小数），覆盖逻辑在 hybrid_search 中
    a, b = uuid.uuid4(), uuid.uuid4()
    res = rrf_fuse(
        [[_make(a, 0.9), _make(b, 0.8)]],
        k=60,
        top_n=10,
    )
    assert res[0].score == 1 / (60 + 1)
    assert res[0].source == "fused"


def test_apply_vector_scores_marks_score_kind():
    a, b = uuid.uuid4(), uuid.uuid4()
    vector_results = [_make(a, 0.83)]
    fused = [_make(a, 0.016, "fused"), _make(b, 0.0159, "fused")]

    out = _apply_vector_scores(fused, vector_results)

    by_id = {r.node_id: r for r in out}
    assert by_id[a].score_kind == "vector"
    assert by_id[b].score_kind == "fulltext"


def test_min_score_threshold_is_inclusive():
    """纯向量得分恰好等于阈值时也必须保留，防止 >= 退化为 >。"""
    from dataclasses import replace

    from mem_lake.search.fusion import _apply_min_score

    low, equal, high = (
        replace(_make(uuid.uuid4(), score), score_kind="vector")
        for score in (0.49, 0.50, 0.51)
    )

    kept = _apply_min_score([low, equal, high], [], min_score=0.5)

    assert [result.score for result in kept] == [0.50, 0.51]


async def test_hybrid_search_filters_before_rerank_and_backfills_top_n(monkeypatch):
    """低分纯向量被过滤后，后续高分候选必须补位；全文命中继续豁免。"""
    from unittest.mock import AsyncMock

    from mem_lake.search import fusion
    from mem_lake.search.fulltext import FullTextSearcher
    from mem_lake.search.vector import VectorSearcher

    a, b, c, d = (uuid.uuid4() for _ in range(4))
    vector_results = [
        _make(a, 0.2),
        _make(b, 0.1),
        _make(c, 0.9),
        _make(d, 0.8),
    ]
    fulltext_results = [_make(b, 0.1, "fulltext")]

    async def fake_vector(_self, _session, _query_vector, *, top_k, filters):
        assert top_k == 4
        return vector_results

    async def fake_fulltext(_self, _session, _query, _top_k, _filters):
        return fulltext_results

    async def fake_explain(_self, _session, _query):
        return ""

    rerank_pools = []

    async def fake_rerank(pool, _client, top_n, _query, **_kwargs):
        rerank_pools.append(pool)
        return pool[:top_n]

    class FakeSessionFactory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(VectorSearcher, "search_by_vector", fake_vector)
    monkeypatch.setattr(FullTextSearcher, "search", fake_fulltext)
    monkeypatch.setattr(FullTextSearcher, "explain", fake_explain)
    monkeypatch.setattr(fusion, "_apply_rerank", fake_rerank)
    monkeypatch.setattr(fusion, "AsyncSessionLocal", FakeSessionFactory())
    client = AsyncMock()
    client.embed_one = AsyncMock(return_value=[1.0, 0.0])

    result = await fusion.hybrid_search(
        query="q",
        embedding_client=client,
        graph_store=object(),
        top_k=4,
        top_n=2,
        min_score=0.5,
    )

    assert [r.node_id for r in result["fused"]] == [b, c]
    assert [r.node_id for r in result["fused_pool"]] == [b, c, d]
    assert [[r.node_id for r in pool] for pool in rerank_pools] == [[b, c, d]]


async def test_hybrid_search_none_min_score_preserves_existing_order(monkeypatch):
    """min_score=None 不改变其他调用方的候选池和 top_n 行为。"""
    from unittest.mock import AsyncMock

    from mem_lake.search import fusion
    from mem_lake.search.fulltext import FullTextSearcher
    from mem_lake.search.vector import VectorSearcher

    a, b, c = (uuid.uuid4() for _ in range(3))
    vector_results = [_make(a, 0.2), _make(b, 0.1), _make(c, 0.9)]

    async def fake_vector(_self, _session, _query_vector, *, top_k, filters):
        return vector_results

    async def fake_fulltext(_self, _session, _query, _top_k, _filters):
        return []

    async def fake_explain(_self, _session, _query):
        return ""

    async def fake_rerank(pool, _client, top_n, _query, **_kwargs):
        return pool[:top_n]

    class FakeSessionFactory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(VectorSearcher, "search_by_vector", fake_vector)
    monkeypatch.setattr(FullTextSearcher, "search", fake_fulltext)
    monkeypatch.setattr(FullTextSearcher, "explain", fake_explain)
    monkeypatch.setattr(fusion, "_apply_rerank", fake_rerank)
    monkeypatch.setattr(fusion, "AsyncSessionLocal", FakeSessionFactory())
    client = AsyncMock()
    client.embed_one = AsyncMock(return_value=[1.0, 0.0])

    result = await fusion.hybrid_search(
        query="q",
        embedding_client=client,
        graph_store=object(),
        top_k=3,
        top_n=2,
        min_score=None,
    )

    assert [r.node_id for r in result["fused"]] == [a, b]
    assert len(result["fused_pool"]) == 3


async def test_hybrid_search_third_list_does_not_truncate_pool(monkeypatch):
    """第三路 Exact 的唯一节点超过 2×top_k 时仍完整进入融合池。"""
    from unittest.mock import AsyncMock

    from mem_lake.search import fusion
    from mem_lake.search.exact import ExactIdentifierSearcher
    from mem_lake.search.fulltext import FullTextSearcher
    from mem_lake.search.vector import VectorSearcher

    a, b, c = (uuid.uuid4() for _ in range(3))

    async def fake_vector(_self, _session, _query_vector, *, top_k, filters):
        return [_make(b, 0.2)]

    async def fake_fulltext(_self, _session, _query, _top_k, _filters):
        return [_make(c, 0.1, "fulltext")]

    async def fake_exact(_self, _session, terms, top_k, filters):
        assert terms == ("ExactService",)
        assert top_k == 1
        return [_make(a, None, "exact")]

    async def fake_explain(_self, _session, _query):
        return ""

    async def fake_rerank(pool, _client, top_n, _query, **_kwargs):
        return pool[:top_n]

    class FakeSessionFactory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(VectorSearcher, "search_by_vector", fake_vector)
    monkeypatch.setattr(FullTextSearcher, "search", fake_fulltext)
    monkeypatch.setattr(FullTextSearcher, "explain", fake_explain)
    monkeypatch.setattr(ExactIdentifierSearcher, "search", fake_exact)
    monkeypatch.setattr(fusion, "_apply_rerank", fake_rerank)
    monkeypatch.setattr(fusion, "AsyncSessionLocal", FakeSessionFactory())
    client = AsyncMock()
    client.embed_one = AsyncMock(return_value=[1.0, 0.0])

    result = await fusion.hybrid_search(
        query="q",
        embedding_client=client,
        graph_store=object(),
        top_k=1,
        top_n=5,
        exact_terms=("ExactService",),
    )

    assert len(result["fused_pool"]) == 3
    assert {r.node_id for r in result["fused"]} == {a, b, c}
    assert result["exact"][0].source == "exact"


async def test_hybrid_search_exact_hit_exempt_and_score_kind(monkeypatch):
    """Exact 命中豁免阈值；融合 source 不变，score_kind 只描述当前分数。"""
    from unittest.mock import AsyncMock

    from mem_lake.search import fusion
    from mem_lake.search.exact import ExactIdentifierSearcher
    from mem_lake.search.fulltext import FullTextSearcher
    from mem_lake.search.vector import VectorSearcher

    a, b, c, d = (uuid.uuid4() for _ in range(4))

    async def fake_vector(_self, _session, _query_vector, *, top_k, filters):
        return [_make(a, 0.1), _make(b, 0.1)]

    async def fake_fulltext(_self, _session, _query, _top_k, _filters):
        return [_make(c, 0.1, "fulltext")]

    async def fake_exact(_self, _session, terms, top_k, filters):
        return [_make(a, None, "exact"), _make(d, None, "exact")]

    async def fake_explain(_self, _session, _query):
        return ""

    async def fake_rerank(pool, _client, top_n, _query, **_kwargs):
        return pool[:top_n]

    class FakeSessionFactory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(VectorSearcher, "search_by_vector", fake_vector)
    monkeypatch.setattr(FullTextSearcher, "search", fake_fulltext)
    monkeypatch.setattr(FullTextSearcher, "explain", fake_explain)
    monkeypatch.setattr(ExactIdentifierSearcher, "search", fake_exact)
    monkeypatch.setattr(fusion, "_apply_rerank", fake_rerank)
    monkeypatch.setattr(fusion, "AsyncSessionLocal", FakeSessionFactory())
    client = AsyncMock()
    client.embed_one = AsyncMock(return_value=[1.0, 0.0])

    result = await fusion.hybrid_search(
        query="q",
        embedding_client=client,
        graph_store=object(),
        top_k=2,
        top_n=10,
        min_score=0.5,
        exact_terms=("ExactService",),
    )

    by_id = {r.node_id: r for r in result["fused_pool"]}
    assert b not in by_id
    assert by_id[a].score_kind == "vector"
    assert by_id[a].score == 0.1
    assert by_id[d].score_kind == "exact"
    assert by_id[c].score_kind == "fulltext"
    assert all(r.source == "fused" for r in by_id.values())


class _TimingSessionFactory:
    def __call__(self):
        return self

    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_args):
        return None


async def _signature_stable_rerank(pool, _client, top_n, _query, *, content_loader):
    """与当前 hybrid 调用完全一致；新增 timing 参数会让本测试失败。"""
    return pool[:top_n]


def _patch_timing_engines(monkeypatch, *, vector, fulltext, explain=None, exact=None):
    from mem_lake.search import fusion
    from mem_lake.search.fulltext import FullTextSearcher
    from mem_lake.search.vector import VectorSearcher

    monkeypatch.setattr(VectorSearcher, "search_by_vector", vector)
    monkeypatch.setattr(FullTextSearcher, "search", fulltext)
    monkeypatch.setattr(
        FullTextSearcher,
        "explain",
        explain
        or (lambda _self, _session, _query: _return_async("")),
    )
    if exact is not None:
        from mem_lake.search.exact import ExactIdentifierSearcher

        monkeypatch.setattr(ExactIdentifierSearcher, "search", exact)
    monkeypatch.setattr(fusion, "_apply_rerank", _signature_stable_rerank)
    monkeypatch.setattr(fusion, "AsyncSessionLocal", _TimingSessionFactory())


async def _return_async(value):
    return value


async def test_hybrid_search_returns_internal_timing_without_changing_rerank_signature(
    monkeypatch,
):
    """内部计时齐全且未执行阶段为 null；不向现有 rerank fake 注入新参数。"""
    from unittest.mock import AsyncMock

    from mem_lake.search import fusion

    async def vector(_self, _session, _query_vector, *, top_k, filters):
        return [_make(uuid.uuid4(), 0.9)]

    async def fulltext(_self, _session, _query, _top_k, _filters):
        return []

    _patch_timing_engines(monkeypatch, vector=vector, fulltext=fulltext)
    client = AsyncMock()
    client.embed_one = AsyncMock(side_effect=AssertionError("注入向量时不得 embed"))

    result = await fusion.hybrid_search(
        query="q",
        embedding_client=client,
        graph_store=object(),
        query_vector=[0.1] * 1024,
    )

    timing = result["timing_ms"]
    assert {
        "recall",
        "hybrid_total",
        "embed",
        "vector",
        "fulltext",
        "fulltext_explain",
        "exact",
        "graph",
        "fuse",
        "rerank_stage",
        "rerank",
    } <= timing.keys()
    assert timing["embed"] is None
    assert timing["exact"] is None
    assert timing["graph"] is None
    assert timing["rerank"] is None
    for phase in (
        "recall",
        "hybrid_total",
        "vector",
        "fulltext",
        "fulltext_explain",
        "fuse",
        "rerank_stage",
    ):
        assert timing[phase] >= 0, phase
    assert result["rerank_status"] == "disabled"


@pytest.mark.parametrize(
    "expected_status",
    [
        "disabled",
        "no_candidates",
        "not_ready",
        "executed",
        "fallback",
        "query_token_budget_exceeded",
    ],
)
async def test_rerank_status_and_stage_cover_all_execution_states(
    monkeypatch, expected_status
):
    """精排状态完整；RPC 未执行与执行失败均不会伪造成数值零或成功。"""
    from mem_lake.embedding.client import (
        QUERY_TOKEN_BUDGET_EXCEEDED,
        EmbeddingInputError,
    )
    from mem_lake.observability.search_timing import SearchTiming, search_timing_scope
    from mem_lake.search.fusion import _apply_rerank

    settings = SimpleNamespace(
        ENABLE_RERANK=expected_status != "disabled",
        RERANK_MODEL_PATH="/models/rerank",
        RERANK_TOP_K=10,
    )
    monkeypatch.setattr("mem_lake.search.fusion.get_settings", lambda: settings)

    class Client:
        async def has_rerank(self):
            return expected_status != "not_ready"

        async def rerank(self, _query, texts):
            if expected_status == "fallback":
                raise RuntimeError("synthetic rerank failure")
            if expected_status == QUERY_TOKEN_BUDGET_EXCEEDED:
                raise EmbeddingInputError(
                    "query 超出预算", error_code=QUERY_TOKEN_BUDGET_EXCEEDED
                )
            return [0.9] * len(texts)

    results = [] if expected_status == "no_candidates" else [_make(uuid.uuid4(), 0.9)]
    timing = SearchTiming()
    with search_timing_scope(timing):
        await _apply_rerank(results, Client(), top_n=10, query="q")

    assert timing.rerank_status == expected_status
    assert timing.phases_ms["rerank_stage"] >= 0
    if expected_status in {"executed", "fallback", QUERY_TOKEN_BUDGET_EXCEEDED}:
        assert timing.phases_ms["rerank"] >= 0
    else:
        assert timing.phases_ms["rerank"] is None


async def test_parallel_recall_wall_time_is_not_sum_of_phases(monkeypatch):
    """三路并行各 50ms 时 recall 为 50ms，而非阶段求和 150ms。"""
    from mem_lake.search import fusion

    fake_now = 0.0
    max_end = 0.0
    sleeping = 0
    original_sleep = asyncio.sleep

    async def fake_sleep(delay):
        nonlocal fake_now, max_end, sleeping
        sleeping += 1
        max_end = max(max_end, fake_now + delay)
        if sleeping == 3:
            fake_now = max_end
        await original_sleep(0)

    async def vector(_self, _session, _query_vector, *, top_k, filters):
        await asyncio.sleep(0.05)
        return []

    async def fulltext(_self, _session, _query, _top_k, _filters):
        await asyncio.sleep(0.05)
        return []

    async def explain(_self, _session, _query):
        await asyncio.sleep(0.05)
        return ""

    _patch_timing_engines(
        monkeypatch, vector=vector, fulltext=fulltext, explain=explain
    )
    monkeypatch.setattr(fusion.time, "perf_counter", lambda: fake_now)
    monkeypatch.setattr(fusion.asyncio, "sleep", fake_sleep)

    result = await fusion.hybrid_search(
        query="q",
        embedding_client=SimpleNamespace(),
        graph_store=object(),
        query_vector=[0.1] * 1024,
    )

    timing = result["timing_ms"]
    assert timing["recall"] == pytest.approx(50.0)
    assert timing["vector"] == pytest.approx(50.0)
    assert timing["fulltext"] == pytest.approx(50.0)
    assert timing["fulltext_explain"] == pytest.approx(50.0)
    assert timing["vector"] + timing["fulltext"] + timing["fulltext_explain"] == 150.0


async def test_failed_engine_still_has_actual_elapsed_time(monkeypatch):
    """单引擎失败也留下实际耗时，降级与其余引擎结果保持原契约。"""
    from mem_lake.search import fusion

    node_id = uuid.uuid4()

    async def vector(_self, _session, _query_vector, *, top_k, filters):
        raise RuntimeError("synthetic vector failure")

    async def fulltext(_self, _session, _query, _top_k, _filters):
        return [_make(node_id, 0.2, "fulltext")]

    _patch_timing_engines(monkeypatch, vector=vector, fulltext=fulltext)

    result = await fusion.hybrid_search(
        query="q",
        embedding_client=SimpleNamespace(),
        graph_store=object(),
        query_vector=[0.1] * 1024,
    )

    assert result["degraded"]["vector"] == "RuntimeError"
    assert [item.node_id for item in result["fused"]] == [node_id]
    assert result["timing_ms"]["vector"] >= 0
    assert result["timing_ms"]["fulltext"] >= 0
