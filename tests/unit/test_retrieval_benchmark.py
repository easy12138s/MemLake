"""WP1 retrieval benchmark 的纯指标、校验、聚合与指纹测试。"""

import asyncio
import copy
import json
import math
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from scripts.retrieval_benchmark import (
    METRIC_NAMES,
    RerankTrackingClient,
    aggregate_metrics,
    aggregate_performance,
    assemble_ablation_rankings,
    build_fingerprint,
    build_mcp_arguments,
    compare_performance_reports,
    engine_top_k,
    evaluate_query,
    evaluate_ranking,
    load_dataset,
    percentile,
    read_only_database_url,
    run_mcp_queries,
)


def _row(query_id: str, query_type: str, value: float, node_metrics: dict[str, float]):
    metrics = {name: value for name in METRIC_NAMES}
    return {
        "query_id": query_id,
        "query_type": query_type,
        "metrics": metrics,
        "node_type_metrics": {
            node_type: {name: node_value for name in METRIC_NAMES}
            for node_type, node_value in node_metrics.items()
        },
    }


def _query_dict(query_id: str = "synthetic-q1") -> dict:
    return {
        "query_id": query_id,
        "query": "synthetic cache lookup",
        "tool": "search_similar_requirements",
        "scope": {"project_id": "00000000-0000-4000-8000-000000000101"},
        "query_type": "natural_language",
        "relevant": {
            "00000000-0000-4000-8000-000000000201": {
                "grade": 2,
                "title": "Synthetic cache requirement",
                "node_type": "Requirement",
            }
        },
        "top_n": 10,
        "match_mode": "all",
        "min_score": 0.5,
    }


def test_metrics_match_hand_calculated_partial_hit_and_duplicates():
    """重复 ID 只保留首次排名；相关度 0 不算正相关。"""
    relevant = {"a": 2, "b": 1, "ignored": 0}

    result = evaluate_ranking(relevant, ["x", "a", "a", "b"])

    assert result["returned"] == 4
    assert result["unique_returned"] == 3
    assert result["duplicate_returned"] == 1
    assert result["recall@5"] == 1.0
    assert result["recall@10"] == 1.0
    assert result["precision@5"] == pytest.approx(2 / 5)
    assert result["mrr@10"] == pytest.approx(1 / 2)
    # DCG = 3/log2(3) + 1/log2(4); IDCG = 3 + 1/log2(3)。
    assert result["ndcg@10"] == pytest.approx(0.659001804802413)


def test_metrics_handle_empty_results_and_zero_relevant_queries():
    empty = evaluate_ranking({"a": 2}, [])
    zero_relevant = evaluate_ranking({"a": 0}, ["a"])
    no_annotations = evaluate_ranking({}, ["a"])

    for result in (empty, zero_relevant, no_annotations):
        for name in METRIC_NAMES:
            assert result[name] == 0.0
    assert empty["returned"] == 0
    assert empty["unique_returned"] == 0


def test_metrics_cut_all_rank_based_measures_at_their_documented_k():
    ranked = [f"x{i}" for i in range(10)] + ["a"]

    result = evaluate_ranking({"a": 2}, ranked)

    assert result["recall@5"] == 0.0
    assert result["recall@10"] == 0.0
    assert result["precision@5"] == 0.0
    assert result["mrr@10"] == 0.0
    assert result["ndcg@10"] == 0.0


def test_query_evaluation_groups_node_types_without_reordering_user_results(tmp_path):
    row = _query_dict()
    row["relevant"]["00000000-0000-4000-8000-000000000202"] = {
        "grade": 1,
        "title": "Synthetic secondary cache requirement",
        "node_type": "Requirement",
    }
    query = load_dataset_from_dicts([row], tmp_path).queries[0]
    hits = [
        {
            "node_id": "00000000-0000-4000-8000-000000000201",
            "title": "Synthetic cache requirement",
            "node_type": "Requirement",
        }
    ]

    result = evaluate_query(query, hits, degraded=True, latency_ms=12.5)

    assert result["degraded"] is True
    assert result["latency_ms"] == 12.5
    assert result["metrics"]["mrr@10"] == 1.0
    assert result["node_type_metrics"]["Requirement"]["recall@5"] == 0.5
    assert result["ranking"][0]["node_id"] == "00000000-0000-4000-8000-000000000201"


def test_macro_aggregation_gives_each_query_and_type_equal_weight():
    rows = [
        _row("q1", "natural_language", 0.5, {"CodeSnippet": 0.5}),
        _row("q2", "natural_language", 1.0, {"Pitfall": 1.0}),
        _row("q3", "troubleshooting", 0.0, {"CodeSnippet": 0.0}),
    ]

    result = aggregate_metrics(rows)

    assert result["overall"]["count"] == 3
    assert result["overall"]["recall@5"] == pytest.approx(0.5)
    assert result["by_query_type"]["natural_language"]["recall@5"] == pytest.approx(0.75)
    assert result["query_type_macro"]["recall@5"] == pytest.approx(0.375)
    assert result["by_node_type"]["CodeSnippet"]["count"] == 2
    assert result["by_node_type"]["CodeSnippet"]["recall@5"] == pytest.approx(0.25)
    assert result["node_type_macro"]["recall@5"] == pytest.approx(0.625)


def load_dataset_from_dicts(rows: list[dict], tmp_path: Path):
    """测试辅助：通过真实 JSONL 解析路径构造数据集。"""
    path = tmp_path / "retrieval-benchmark-test-input.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return load_dataset(path)


def test_jsonl_loader_applies_documented_defaults_and_preserves_null_min_score(tmp_path):
    defaulted = _query_dict("q-default")
    del defaulted["match_mode"]
    del defaulted["min_score"]
    disabled = _query_dict("q-disabled")
    disabled["min_score"] = None
    path = tmp_path / "dataset.jsonl"
    path.write_text(
        json.dumps(defaulted) + "\n" + json.dumps(disabled) + "\n", encoding="utf-8"
    )

    dataset = load_dataset(path)

    assert dataset.queries[0].match_mode == "all"
    assert dataset.queries[0].min_score == 0.5
    assert dataset.queries[1].min_score is None
    assert dataset.queries[0].scope == {
        "project_id": UUID("00000000-0000-4000-8000-000000000101")
    }
    assert len(dataset.sha256) == 64


@pytest.mark.parametrize(
    "field",
    ["query_id", "query", "tool", "scope", "query_type", "relevant", "top_n"],
)
def test_jsonl_loader_rejects_missing_required_fields(field, tmp_path):
    row = _query_dict()
    del row[field]
    path = tmp_path / "dataset.jsonl"
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match=field):
        load_dataset(path)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"tool": "unknown_search"}, "tool"),
        ({"scope": {}}, "scope"),
        (
            {
                "scope": {
                    "project_id": "00000000-0000-4000-8000-000000000101",
                    "system_id": "00000000-0000-4000-8000-000000000102",
                }
            },
            "scope",
        ),
        ({"query_type": "other"}, "query_type"),
        ({"top_n": 0}, "top_n"),
        ({"top_n": True}, "top_n"),
        ({"match_mode": "some"}, "match_mode"),
        ({"min_score": 1.01}, "min_score"),
        ({"min_score": math.nan}, "非法 JSON 数值"),
        ({"unexpected": True}, "未知字段"),
    ],
)
def test_jsonl_loader_rejects_invalid_values(mutation, message, tmp_path):
    row = _query_dict()
    row.update(mutation)
    path = tmp_path / "dataset.jsonl"
    path.write_text(json.dumps(row, allow_nan=True) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        load_dataset(path)


@pytest.mark.parametrize("grade", [-1, 3, 1.5, True, "2"])
def test_jsonl_loader_rejects_invalid_relevance_grades(grade, tmp_path):
    row = _query_dict()
    node_id = next(iter(row["relevant"]))
    row["relevant"][node_id]["grade"] = grade
    path = tmp_path / "dataset.jsonl"
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="grade"):
        load_dataset(path)


def test_jsonl_loader_rejects_duplicate_query_ids(tmp_path):
    path = tmp_path / "dataset.jsonl"
    path.write_text(json.dumps(_query_dict()) + "\n" + json.dumps(_query_dict()) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="重复 query_id"):
        load_dataset(path)


def test_committed_fixture_is_valid_and_covers_all_target_node_types():
    path = Path(__file__).parents[1] / "fixtures" / "retrieval_benchmark.jsonl"

    dataset = load_dataset(path)

    assert len(dataset.queries) >= 5
    assert {
        annotation.node_type
        for query in dataset.queries
        for annotation in query.relevant.values()
    } == {"Requirement", "CodeSnippet", "Pitfall", "Solution", "DesignIntent"}


def test_facet_diagnosis_is_retained_in_benchmark_ranking(tmp_path):
    from mem_lake.search.fusion import SearchResult
    from scripts.retrieval_benchmark import _search_hit

    query = load_dataset_from_dicts([_query_dict()], tmp_path).queries[0]
    node_id = UUID("00000000-0000-4000-8000-000000000201")
    result = SearchResult(
        node_id=node_id,
        title="Synthetic cache requirement",
        content="synthetic",
        node_type="Requirement",
        score=0.8,
        source="vector",
        properties={},
        tags=[],
        matched_facet="responsibility",
    )

    evaluated = evaluate_query(query, [_search_hit(result)])

    assert evaluated["ranking"][0]["matched_facet"] == "responsibility"


def test_fingerprint_records_effective_parameters_and_reranker_non_execution(tmp_path):
    row = _query_dict()
    row["top_n"] = 100
    query = load_dataset_from_dicts([row], tmp_path).queries[0]

    fingerprint = build_fingerprint(
        commit="abc123",
        schema_head="0008",
        dataset_sha256="d" * 64,
        snapshot_id="synthetic-snapshot-v1",
        corpus_fingerprint="c" * 64,
        queries=[query],
        embedding={"provider": "local", "model": "synthetic-embedding", "dimension": 1024},
        reranker={"enabled": True, "model": "synthetic-reranker", "top_k": 10},
        reranker_actual={"status": "fallback", "executed": False, "calls": 0, "fallbacks": 1},
    )

    assert fingerprint["commit"] == "abc123"
    assert fingerprint["schema_head"] == "0008"
    assert fingerprint["dataset_sha256"] == "d" * 64
    assert fingerprint["snapshot_id"] == "synthetic-snapshot-v1"
    assert fingerprint["corpus_fingerprint"] == "c" * 64
    assert fingerprint["configurations"] == [
        {"top_n": 100, "engine_top_k": 100, "match_mode": "all", "min_score": 0.5}
    ]
    assert fingerprint["reranker"]["actual"]["executed"] is False
    assert fingerprint["reranker"]["actual"]["calls"] == 0
    assert len(fingerprint["sha256"]) == 64


def test_engine_top_k_matches_production_expansion():
    assert engine_top_k(1) == 50
    assert engine_top_k(50) == 50
    assert engine_top_k(100) == 100
    assert engine_top_k(200) == 200


def test_ablation_url_forces_database_level_read_only_transactions():
    url = read_only_database_url(
        "postgresql+psycopg_async://user:secret@db.example/memlake", statement_timeout_ms=1234
    )

    assert "default_transaction_read_only=on" in url.query["options"]
    assert "statement_timeout=1234" in url.query["options"]
    assert "secret" not in str(fingerprint_safe_url(url))


def fingerprint_safe_url(url) -> str:
    """仅用于断言脱敏行为的本地辅助，不属于被测实现。"""
    return url.render_as_string(hide_password=True)


@pytest.mark.asyncio
async def test_mcp_runner_uses_explicit_http_url_key_and_scope(tmp_path):
    row = _query_dict()
    row["scope"] = {"system_id": "00000000-0000-4000-8000-000000000102"}
    query = load_dataset_from_dicts([row], tmp_path).queries[0]
    calls = []

    class FakeClient:
        def __init__(self, url, *, headers):
            assert url == "http://memlake-test.example/mcp"
            assert headers == {"X-MCP-Key": "caller-provided-key"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call_tool(self, tool, arguments):
            calls.append((tool, arguments))
            return SimpleNamespace(
                structured_content={
                    "fused": [],
                    "returned": 0,
                    "candidates_total": 0,
                    "degraded": False,
                }
            )

    results = await run_mcp_queries(
        [query],
        mcp_url="http://memlake-test.example/mcp",
        mcp_key="caller-provided-key",
        client_factory=FakeClient,
    )

    assert results[0]["metrics"]["recall@5"] == 0.0
    assert calls == [
        (
            "search_similar_requirements",
            {
                "query": "synthetic cache lookup",
                "system_id": "00000000-0000-4000-8000-000000000102",
                "top_n": 10,
                "min_score": 0.5,
                "match_mode": "all",
                "semantic_tags": False,
            },
        )
    ]
    assert results[0]["reranker"]["executed"] is None


def test_default_mcp_client_uses_http_transport_headers_without_opening_a_connection():
    from scripts.retrieval_benchmark import create_http_mcp_client

    client = create_http_mcp_client("http://memlake-test.example/mcp", "caller-provided-key")

    assert client.transport.url == "http://memlake-test.example/mcp"
    assert client.transport.headers == {"X-MCP-Key": "caller-provided-key"}


def test_ablation_preserves_pool_candidate_and_final_top_n_distinctions(tmp_path):
    from mem_lake.search.fusion import SearchResult

    row = _query_dict()
    row["top_n"] = 1
    query = load_dataset_from_dicts([row], tmp_path).queries[0]
    a = UUID("00000000-0000-4000-8000-000000000201")
    b = UUID("00000000-0000-4000-8000-000000000202")

    def hit(node_id, score, source):
        return SearchResult(
            node_id=node_id,
            title=str(node_id),
            content="synthetic",
            node_type="Requirement",
            score=score,
            source=source,
            properties={},
            tags=[],
        )

    vector = [hit(a, 0.4, "vector"), hit(b, 0.9, "vector")]
    fulltext = [hit(a, 0.2, "fulltext")]

    variants = assemble_ablation_rankings(
        query,
        vector,
        fulltext,
        reranked=[hit(b, 0.9, "fused"), hit(a, 0.4, "fused")],
    )

    # 当前生产路径先 top_n 再 min_score：a 被滤掉后不补 b（WP3 的既有问题口径）。
    assert variants["vector"]["hits"] == []
    assert variants["vector"]["fused_pool"] == 2
    assert variants["vector"]["candidates"] == 1
    assert [str(item.node_id) for item in variants["fulltext"]["hits"]] == [str(a)]
    assert variants["rrf"]["fused_pool"] == 2
    assert variants["rrf"]["candidates"] == 2
    assert len(variants["rrf"]["hits"]) == 1
    assert [str(item.node_id) for item in variants["rrf_rerank"]["hits"]] == [str(b)]
    assert variants["rrf_rerank"]["candidates"] == 2


def test_ablation_filters_before_rerank_and_backfills(tmp_path):
    from mem_lake.search.fusion import SearchResult

    row = _query_dict()
    row["top_n"] = 2
    query = load_dataset_from_dicts([row], tmp_path).queries[0]
    ids = [UUID(f"00000000-0000-4000-8000-00000000020{i}") for i in range(1, 5)]

    def hit(node_id, score, source):
        return SearchResult(
            node_id=node_id,
            title=str(node_id),
            content="synthetic",
            node_type="Requirement",
            score=score,
            source=source,
            properties={},
            tags=[],
        )

    a, b, c, d = ids
    vector = [hit(a, 0.2, "vector"), hit(b, 0.1, "vector"), hit(c, 0.9, "vector"), hit(d, 0.8, "vector")]
    fulltext = [hit(b, 0.1, "fulltext")]

    variants = assemble_ablation_rankings(
        query,
        vector,
        fulltext,
        reranked=[hit(b, 0.1, "fused"), hit(c, 0.9, "fused"), hit(d, 0.8, "fused")],
    )

    assert [str(item.node_id) for item in variants["rrf"]["hits"]] == [str(b), str(c)]
    assert [str(item.node_id) for item in variants["rrf_rerank"]["hits"]] == [str(b), str(c)]
    assert variants["rrf"]["fused_pool"] == 3
    assert variants["rrf"]["candidates"] == 3


def test_ablation_exact_hit_exempts_min_score(tmp_path):
    from mem_lake.search.fusion import SearchResult

    row = _query_dict()
    row["top_n"] = 2
    query = load_dataset_from_dicts([row], tmp_path).queries[0]
    exact_id = UUID("00000000-0000-4000-8000-000000000201")
    low_id = UUID("00000000-0000-4000-8000-000000000202")

    def hit(node_id, score, source):
        return SearchResult(
            node_id=node_id,
            title=str(node_id),
            content="synthetic",
            node_type="CodeSnippet",
            score=score,
            source=source,
            properties={},
            tags=[],
        )

    exact = [hit(exact_id, None, "exact")]
    variants = assemble_ablation_rankings(
        query,
        [hit(low_id, 0.1, "vector")],
        [],
        exact_results=exact,
        reranked=[hit(exact_id, None, "fused")],
    )

    assert [str(item.node_id) for item in variants["exact"]["hits"]] == [str(exact_id)]
    assert [str(item.node_id) for item in variants["rrf"]["hits"]] == [str(exact_id)]
    assert variants["rrf"]["candidates"] == 1
    assert variants["rrf"]["hits"][0].score_kind == "exact"


@pytest.mark.asyncio
async def test_rerank_tracker_counts_real_calls_successes_and_fallbacks():
    class UnavailableClient:
        async def has_rerank(self):
            return False

        async def rerank(self, query, texts):
            raise AssertionError("不可用客户端不得调用 rerank")

    unavailable = RerankTrackingClient(UnavailableClient())
    assert await unavailable.has_rerank() is False
    assert unavailable.actual == {
        "status": "fallback",
        "executed": False,
        "calls": 0,
        "successful_calls": 0,
        "fallbacks": 1,
    }

    class BrokenHealthClient:
        async def has_rerank(self):
            raise RuntimeError("synthetic health failure")

    broken_health = RerankTrackingClient(BrokenHealthClient())
    with pytest.raises(RuntimeError, match="synthetic health failure"):
        await broken_health.has_rerank()
    assert broken_health.actual["executed"] is False
    assert broken_health.actual["calls"] == 0
    assert broken_health.actual["fallbacks"] == 1

    class WorkingClient:
        async def has_rerank(self):
            return True

        async def rerank(self, query, texts):
            return [0.25 for _ in texts]

    working = RerankTrackingClient(WorkingClient())
    assert await working.has_rerank() is True
    assert await working.rerank("synthetic", ["doc"]) == [0.25]
    assert working.actual["status"] == "executed"
    assert working.actual["executed"] is True
    assert working.actual["calls"] == 1
    assert working.actual["fallbacks"] == 0


def _latency_row(
    query_id="q1",
    *,
    tool="search_code_snippets",
    query_type="natural_language",
    latency_ms=100.0,
    degraded=False,
    latency_basis="client_e2e",
    result_status="success",
):
    return {
        "query_id": query_id,
        "tool": tool,
        "query_type": query_type,
        "latency_ms": latency_ms,
        "degraded": degraded,
        "latency_basis": latency_basis,
        "result_status": result_status,
    }


def test_performance_percentiles_and_degraded_exclusion():
    """主分位数只用正常客户端样本；异常/降级/非客户端样本分类保留。"""
    rows = [
        _latency_row("q1", latency_ms=100),
        _latency_row("q2", latency_ms=200),
        _latency_row("q3", latency_ms=300),
        _latency_row("q4", latency_ms=400),
        _latency_row("degraded", latency_ms=1, degraded=True),
        _latency_row("error", latency_ms=2, result_status="error"),
        _latency_row(
            "ablation",
            latency_ms=3,
            latency_basis="shared_sequential_ablation_not_variant_comparable",
        ),
    ]

    result = aggregate_performance(rows)

    assert result["overall"] == {
        "sample_count": 4,
        "mean_ms": 250.0,
        "p50_ms": 250.0,
        "p95_ms": 385.0,
        "p99_ms": 397.0,
        "max_ms": 400.0,
    }
    assert result["by_tool"]["search_code_snippets"]["p50_ms"] == 250.0
    assert result["by_query_type"]["natural_language"]["p95_ms"] == 385.0
    assert result["excluded"] == {
        "total": 3,
        "error": 1,
        "degraded": 1,
        "non_client_e2e": 1,
    }
    assert percentile([], 0.5) is None
    assert percentile([100, 200, 300, 400], 0.5) == 250.0
    assert aggregate_performance([])["overall"]["p50_ms"] is None


def test_performance_groups_are_independent():
    """不同工具和查询类型分别聚合，不能混入同一总体后冒充分组指标。"""
    rows = [
        _latency_row("q1", latency_ms=100),
        _latency_row("q2", latency_ms=200),
        _latency_row(
            "q3",
            tool="search_similar_requirements",
            query_type="troubleshooting",
            latency_ms=50,
        ),
    ]

    result = aggregate_performance(rows)

    assert result["by_tool"]["search_code_snippets"]["p50_ms"] == 150.0
    assert result["by_tool"]["search_similar_requirements"]["p50_ms"] == 50.0
    assert result["by_query_type"]["natural_language"]["p50_ms"] == 150.0
    assert result["by_query_type"]["troubleshooting"]["p50_ms"] == 50.0


def test_ablation_shared_latency_is_not_variant_performance():
    """消融共享耗时不能进入性能排名，但原质量聚合保持不变。"""
    quality = _row("ablation", "natural_language", 0.5, {"CodeSnippet": 0.5})
    rows = [
        {
            **quality,
            "latency_ms": 100,
            "latency_basis": "shared_sequential_ablation_not_variant_comparable",
            "degraded": False,
            "result_status": "success",
        }
    ]

    performance = aggregate_performance(rows)
    metrics = aggregate_metrics(rows)

    assert performance["overall"]["sample_count"] == 0
    assert performance["overall"]["p50_ms"] is None
    assert performance["excluded"]["non_client_e2e"] == 1
    assert metrics["overall"]["recall@5"] == 0.5


async def test_mcp_runner_repeats_measured_rows_and_excludes_warmup(tmp_path):
    """每题 2 次预热 + 3 次测量只产出 3 行，run_index 连续且默认参数不变。"""
    query = load_dataset_from_dicts([_query_dict()], tmp_path).queries[0]
    calls = []

    class FakeClient:
        def __init__(self, url, *, headers):
            assert url == "http://memlake-test.example/mcp"
            assert headers == {"X-MCP-Key": "caller-provided-key"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call_tool(self, tool, arguments):
            calls.append((tool, arguments))
            return SimpleNamespace(
                structured_content={
                    "fused": [],
                    "returned": 0,
                    "candidates_total": 0,
                    "degraded": False,
                }
            )

    results = await run_mcp_queries(
        [query],
        mcp_url="http://memlake-test.example/mcp",
        mcp_key="caller-provided-key",
        client_factory=FakeClient,
        repeat=3,
        warmup=2,
    )

    assert len(calls) == 5
    assert len(results) == 3
    assert [row["run_index"] for row in results] == [1, 2, 3]
    assert {row["latency_basis"] for row in results} == {"client_e2e"}
    assert {row["result_status"] for row in results} == {"success"}
    assert calls[0][1] == build_mcp_arguments(query)


@pytest.mark.parametrize("failure_mode", ["raise", "malformed"])
async def test_mcp_runner_records_errors_and_continues(failure_mode, tmp_path):
    """测量异常只记录异常类名并继续后续题目，不再抹掉整份报告。"""
    queries = load_dataset_from_dicts(
        [_query_dict("q-success-1"), _query_dict("q-error"), _query_dict("q-success-2")],
        tmp_path,
    ).queries

    class FakeClient:
        def __init__(self):
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call_tool(self, tool, arguments):
            self.calls += 1
            if self.calls == 2:
                if failure_mode == "raise":
                    raise RuntimeError("sensitive synthetic failure")
                return SimpleNamespace(
                    structured_content={"fused": "sensitive synthetic failure"}
                )
            return SimpleNamespace(
                structured_content={
                    "fused": [],
                    "returned": 0,
                    "candidates_total": 0,
                    "degraded": False,
                }
            )

    client = FakeClient()
    results = await run_mcp_queries(
        queries,
        mcp_url="http://memlake-test.example/mcp",
        mcp_key="caller-provided-key",
        client_factory=lambda *_args, **_kwargs: client,
    )

    assert client.calls == 3
    assert [row["result_status"] for row in results] == ["success", "error", "success"]
    error = results[1]
    assert error["query_id"] == "q-error"
    assert error["error_type"] == (
        "RuntimeError" if failure_mode == "raise" else "ValueError"
    )
    assert error["returned"] == 0
    assert error["latency_basis"] == "client_e2e"
    assert error["latency_ms"] >= 0
    assert "sensitive synthetic failure" not in json.dumps(error)
    assert aggregate_performance(results)["excluded"]["error"] == 1


async def test_mcp_runner_warmup_failure_remains_fail_fast(tmp_path):
    """预热失败仍直接中止，不能伪装成已完成测量协议。"""
    query = load_dataset_from_dicts([_query_dict()], tmp_path).queries[0]

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call_tool(self, tool, arguments):
            raise RuntimeError("synthetic warmup failure")

    with pytest.raises(RuntimeError, match="warmup failure"):
        await run_mcp_queries(
            [query],
            mcp_url="http://memlake-test.example/mcp",
            mcp_key="caller-provided-key",
            client_factory=lambda *_args, **_kwargs: FakeClient(),
            warmup=1,
        )


@pytest.mark.parametrize("overrides", [{"repeat": 0}, {"repeat": -1}, {"warmup": -1}])
async def test_mcp_runner_rejects_invalid_rounds(overrides, tmp_path):
    query = load_dataset_from_dicts([_query_dict()], tmp_path).queries[0]
    with pytest.raises(ValueError, match="repeat|warmup"):
        await run_mcp_queries(
            [query],
            mcp_url="http://memlake-test.example/mcp",
            mcp_key="caller-provided-key",
            client_factory=object(),
            **overrides,
        )


async def test_report_contains_performance_protocol_and_aggregates(tmp_path, monkeypatch):
    """CLI 参数进入报告协议，user_path 同时保留质量与性能结果。"""
    from scripts.retrieval_benchmark import _async_main, build_parser

    dataset_path = tmp_path / "dataset.jsonl"
    dataset_path.write_text(json.dumps(_query_dict()) + "\n", encoding="utf-8")
    query = load_dataset(dataset_path).queries[0]
    measured = evaluate_query(
        query,
        [],
        latency_ms=12.5,
        latency_basis="client_e2e",
        result_status="success",
    )

    async def fake_runner(_queries, **kwargs):
        assert kwargs["repeat"] == 3
        assert kwargs["warmup"] == 2
        return [measured]

    monkeypatch.setattr("scripts.retrieval_benchmark.run_mcp_queries", fake_runner)
    args = build_parser().parse_args(
        [
            "--mode", "mcp",
            "--dataset", str(dataset_path),
            "--output", str(tmp_path / "report.json"),
            "--snapshot-id", "synthetic-snapshot",
            "--schema-head", "0010_code_id_idx",
            "--mcp-url", "http://memlake-test.example/mcp",
            "--mcp-key", "caller-provided-key",
            "--mcp-test-environment",
            "--embedding-model", "synthetic-embedding",
            "--reranker-model", "synthetic-reranker",
            "--repeat", "3",
            "--warmup", "2",
        ]
    )

    report = await _async_main(args)

    assert report["performance_protocol"] == {"repeat": 3, "warmup": 2, "concurrency": 1}
    assert report["user_path"]["performance"]["overall"]["p50_ms"] == 12.5
    assert len(report["user_path"]["queries"]) == 1
    assert report["user_path"]["metrics"]["overall"]["count"] == 1


def _compare_report(rows, *, commit="old-commit", quality=0.4):
    return {
        "fingerprint": {
            "commit": commit,
            "schema_head": "0010_code_id_idx",
            "dataset_sha256": "d" * 64,
            "snapshot_id": "synthetic-snapshot",
            "corpus_fingerprint": "c" * 64,
            "configurations": [
                {"top_n": 10, "engine_top_k": 50, "match_mode": "all", "min_score": 0.5}
            ],
            "embedding": {"model": "synthetic-embedding", "dimension": 1024},
            "reranker": {"enabled": True, "model": "synthetic-reranker", "top_k": 10},
        },
        "performance_protocol": {"repeat": 2, "warmup": 1, "concurrency": 1},
        "user_path": {
            "metrics": {
                "overall": {"count": 1, **{name: quality for name in METRIC_NAMES}}
            },
            "performance": aggregate_performance(rows),
            "queries": rows,
        },
    }


def test_performance_baseline_compatibility_checks_fields_but_allows_commit_change():
    """任何性能条件漂移都拒绝比较，只有代码 commit 允许不同。"""
    baseline = _compare_report([_latency_row(latency_ms=100)])
    mutations = [
        ("schema_head", "other"),
        ("dataset_sha256", "x" * 64),
        ("snapshot_id", "other"),
        ("corpus_fingerprint", "x" * 64),
        ("configurations", []),
    ]
    for field, value in mutations:
        current = copy.deepcopy(baseline)
        current["fingerprint"][field] = value
        with pytest.raises(ValueError, match=field):
            compare_performance_reports(baseline, current)

    for parent, field in (("embedding", "model"), ("embedding", "dimension"), ("reranker", "model")):
        current = copy.deepcopy(baseline)
        current["fingerprint"][parent][field] = "other"
        with pytest.raises(ValueError, match=field):
            compare_performance_reports(baseline, current)

    current = copy.deepcopy(baseline)
    current["performance_protocol"]["repeat"] = 3
    with pytest.raises(ValueError, match="performance_protocol"):
        compare_performance_reports(baseline, current)

    current = copy.deepcopy(baseline)
    current["fingerprint"]["commit"] = "new-commit"
    assert compare_performance_reports(baseline, current)["status"] == "report"


def test_performance_baseline_pairs_query_medians_and_reports_deltas():
    """逐题先取中位数再配对，同时输出总体、质量和排除样本差值。"""
    baseline_rows = [
        _latency_row("q1", latency_ms=100),
        _latency_row("q1", latency_ms=120),
        _latency_row("degraded", latency_ms=1, degraded=True),
    ]
    current_rows = [
        _latency_row("q1", latency_ms=150),
        _latency_row("q1", latency_ms=170),
        _latency_row("degraded", latency_ms=1, degraded=True),
    ]
    baseline = _compare_report(baseline_rows)
    current = _compare_report(current_rows, commit="new", quality=0.6)

    result = compare_performance_reports(baseline, current)

    assert result["overall"]["delta"] == {
        "mean_ms": 50.0,
        "p50_ms": 50.0,
        "p95_ms": 50.0,
        "p99_ms": 50.0,
        "max_ms": 50.0,
    }
    assert result["overall"]["ratio"]["p95_ms"] == pytest.approx(50 / 119)
    assert len(result["per_query"]) == 1
    paired = result["per_query"][0]
    assert paired["query_id"] == "q1"
    assert paired["baseline_ms"] == 110.0
    assert paired["current_ms"] == 160.0
    assert paired["delta_ms"] == 50.0
    assert paired["delta_ratio"] == round(50 / 110, 6) == 0.454545
    assert result["quality_deltas"]["recall@5"] == pytest.approx(0.2)
    assert result["excluded"]["baseline"]["degraded"] == 1
    assert result["excluded"]["current"]["degraded"] == 1


def test_performance_baseline_rejects_query_set_or_eligibility_mismatch():
    """题目集合或某题全部降级时不得生成看似可比的总体提升。"""
    baseline = _compare_report([_latency_row("q1", latency_ms=100)])
    different = _compare_report([_latency_row("q2", latency_ms=100)])
    with pytest.raises(ValueError, match="query_id"):
        compare_performance_reports(baseline, different)

    degraded = _compare_report([_latency_row("q1", latency_ms=100, degraded=True)])
    with pytest.raises(ValueError, match="query_id|eligible"):
        compare_performance_reports(baseline, degraded)


def test_performance_baseline_zero_latency_has_no_infinite_ratio():
    """零基线仅保留绝对差值，比例阈值的不可比较必须显式报错。"""
    baseline = _compare_report([_latency_row("q1", latency_ms=0)])
    current = _compare_report([_latency_row("q1", latency_ms=100)])

    result = compare_performance_reports(baseline, current)

    assert result["overall"]["ratio"]["p95_ms"] is None
    assert result["per_query"][0]["delta_ratio"] is None
    with pytest.raises(ValueError, match="ratio|p95"):
        compare_performance_reports(baseline, current, max_p95_regression_ratio=0.1)


def test_performance_regression_thresholds_report_pass_fail():
    """双阈值必须同时超限才失败；无阈值仅报告，负阈值拒绝。"""
    baseline = _compare_report([_latency_row("q1", latency_ms=100)])
    current = _compare_report([_latency_row("q1", latency_ms=200)])

    assert compare_performance_reports(baseline, current)["status"] == "report"
    assert compare_performance_reports(baseline, current, max_p95_regression_ms=150)["status"] == "pass"
    assert compare_performance_reports(baseline, current, max_p95_regression_ms=50)["status"] == "fail"
    assert compare_performance_reports(baseline, current, max_p95_regression_ratio=1.5)["status"] == "pass"
    assert compare_performance_reports(baseline, current, max_p95_regression_ratio=0.5)["status"] == "fail"
    # 只有一个条件超限时不失败，避免小绝对值或小比例单独触发误报。
    assert compare_performance_reports(
        baseline, current, max_p95_regression_ms=150, max_p95_regression_ratio=0.5
    )["status"] == "pass"
    assert compare_performance_reports(
        baseline, current, max_p95_regression_ms=50, max_p95_regression_ratio=1.5
    )["status"] == "pass"
    assert compare_performance_reports(
        baseline, current, max_p95_regression_ms=50, max_p95_regression_ratio=0.5
    )["status"] == "fail"
    with pytest.raises(ValueError, match="max_p95_regression_ms"):
        compare_performance_reports(baseline, current, max_p95_regression_ms=-1)
    with pytest.raises(ValueError, match="max_p95_regression_ratio"):
        compare_performance_reports(baseline, current, max_p95_regression_ratio=-0.1)


def test_performance_baseline_requires_performance_and_protocol():
    baseline = _compare_report([_latency_row(latency_ms=100)])
    missing_performance = copy.deepcopy(baseline)
    del missing_performance["user_path"]["performance"]
    with pytest.raises(ValueError, match="performance"):
        compare_performance_reports(baseline, missing_performance)

    missing_protocol = copy.deepcopy(baseline)
    del missing_protocol["performance_protocol"]
    with pytest.raises(ValueError, match="performance_protocol"):
        compare_performance_reports(baseline, missing_protocol)


def _cli_args(parser, dataset, output, **overrides):
    values = {
        "mode": "mcp",
        "dataset": str(dataset),
        "output": str(output),
        "snapshot_id": "synthetic-snapshot",
        "schema_head": "0010_code_id_idx",
        "mcp_url": "http://memlake-test.example/mcp",
        "mcp_key": "caller-provided-key",
        "mcp_test_environment": True,
        "embedding_model": "synthetic-embedding",
        "reranker_model": "synthetic-reranker",
        "repeat": 1,
        "warmup": 0,
        **overrides,
    }
    args = parser.parse_args(
        [
            "--mode", values["mode"],
            "--dataset", values["dataset"],
            "--output", values["output"],
            "--snapshot-id", values["snapshot_id"],
            "--schema-head", values["schema_head"],
            "--mcp-url", values["mcp_url"],
            "--mcp-key", values["mcp_key"],
            "--mcp-test-environment",
            "--embedding-model", values["embedding_model"],
            "--reranker-model", values["reranker_model"],
            "--repeat", str(values["repeat"]),
            "--warmup", str(values["warmup"]),
        ]
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def test_cli_baseline_report_path_must_stay_local(tmp_path, monkeypatch):
    """基线输入也必须位于 ignored docs/plan，防止读取/泄露任意业务文件。"""
    from scripts.retrieval_benchmark import REPO_ROOT, build_parser, main

    parser = build_parser()
    (REPO_ROOT / "docs" / "plan").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=REPO_ROOT / "docs" / "plan") as directory:
        args = _cli_args(
            parser,
            Path(directory) / "dataset.jsonl",
            Path(directory) / "report.json",
            baseline_report=str(tmp_path / "outside.json"),
        )
        monkeypatch.setattr("sys.argv", ["retrieval_benchmark.py"] + _argv_from_args(args))
        monkeypatch.setattr(
            "scripts.retrieval_benchmark._async_main",
            lambda _args: pytest.fail("路径校验前不得执行 Benchmark"),
        )
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 2


def test_cli_performance_exit_codes_and_report_persistence(monkeypatch):
    """report/pass 为 0，fail 为 3 且报告落盘；consistency fail 仍为 2。"""
    from scripts.retrieval_benchmark import (
        REPO_ROOT,
        _async_main,
        build_parser,
        main,
    )

    parser = build_parser()
    (REPO_ROOT / "docs" / "plan").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=REPO_ROOT / "docs" / "plan") as directory:
        root = Path(directory)
        dataset = root / "dataset.jsonl"
        dataset.write_text(json.dumps(_query_dict()) + "\n", encoding="utf-8")
        query = load_dataset(dataset).queries[0]
        rows = [
            evaluate_query(query, [], latency_ms=100, latency_basis="client_e2e"),
        ]

        async def fake_runner(_queries, **_kwargs):
            return rows

        monkeypatch.setattr("scripts.retrieval_benchmark.run_mcp_queries", fake_runner)
        baseline_args = _cli_args(parser, dataset, root / "baseline.json")
        baseline_report = asyncio.run(_async_main(baseline_args))
        baseline_path = root / "baseline.json"
        baseline_path.write_text(json.dumps(baseline_report), encoding="utf-8")
        rows[:] = [evaluate_query(query, [], latency_ms=200, latency_basis="client_e2e")]

        for threshold, expected_status, expected_code in (
            (None, "report", 0),
            (250.0, "pass", 0),
            (50.0, "fail", 3),
        ):
            output = root / f"current-{expected_status}.json"
            overrides = {"baseline_report": str(baseline_path)}
            if threshold is not None:
                overrides["max_p95_regression_ms"] = threshold
            args = _cli_args(parser, dataset, output, **overrides)
            monkeypatch.setattr("sys.argv", ["retrieval_benchmark.py"] + _argv_from_args(args))
            if expected_code:
                with pytest.raises(SystemExit) as exc_info:
                    main()
                assert exc_info.value.code == expected_code
            else:
                main()
            saved = json.loads(output.read_text(encoding="utf-8"))
            assert saved["performance_comparison"]["status"] == expected_status

        # 既有 consistency 退出码不被新性能门禁覆盖。
        async def fake_consistency(_args):
            return {"consistency": {"status": "fail"}}

        monkeypatch.setattr("scripts.retrieval_benchmark._async_main", fake_consistency)
        output = root / "consistency.json"
        args = _cli_args(parser, dataset, output)
        monkeypatch.setattr("sys.argv", ["retrieval_benchmark.py"] + _argv_from_args(args))
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 2
        assert output.exists()


def _argv_from_args(args):
    """将 Namespace 转成 CLI 参数；仅测试辅助，避免 shell/真实服务。"""
    argv = []
    flags = {
        "mode": "--mode",
        "dataset": "--dataset",
        "output": "--output",
        "snapshot_id": "--snapshot-id",
        "schema_head": "--schema-head",
        "mcp_url": "--mcp-url",
        "mcp_key": "--mcp-key",
        "embedding_model": "--embedding-model",
        "reranker_model": "--reranker-model",
        "baseline_report": "--baseline-report",
        "max_p95_regression_ms": "--max-p95-regression-ms",
        "max_p95_regression_ratio": "--max-p95-regression-ratio",
        "repeat": "--repeat",
        "warmup": "--warmup",
    }
    for key, flag in flags.items():
        value = getattr(args, key, None)
        if value is not None:
            argv.extend([flag, str(value)])
    if args.mcp_test_environment:
        argv.append("--mcp-test-environment")
    return argv


def test_cli_rejects_negative_regression_threshold(monkeypatch):
    from scripts.retrieval_benchmark import REPO_ROOT, build_parser, main

    parser = build_parser()
    (REPO_ROOT / "docs" / "plan").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=REPO_ROOT / "docs" / "plan") as directory:
        root = Path(directory)
        dataset = root / "dataset.jsonl"
        dataset.write_text(json.dumps(_query_dict()) + "\n", encoding="utf-8")
        args = _cli_args(
            parser, dataset, root / "negative.json", max_p95_regression_ms=-1.0
        )
        monkeypatch.setattr("sys.argv", ["retrieval_benchmark.py"] + _argv_from_args(args))
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1


async def test_tool_errors_skip_baseline_comparison(tmp_path, monkeypatch):
    """当前测量有错误时保留报告并跳过性能比较，不能由比较器抹掉报告。"""
    from scripts.retrieval_benchmark import _async_main, build_parser

    parser = build_parser()
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(json.dumps(_query_dict()) + "\n", encoding="utf-8")
    query = load_dataset(dataset).queries[0]
    success_row = evaluate_query(
        query, [], latency_ms=100, latency_basis="client_e2e"
    )

    async def success_runner(_queries, **_kwargs):
        return [success_row]

    monkeypatch.setattr("scripts.retrieval_benchmark.run_mcp_queries", success_runner)
    baseline_args = _cli_args(parser, dataset, tmp_path / "baseline.json")
    baseline = await _async_main(baseline_args)
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")

    error_row = evaluate_query(
        query,
        [],
        latency_ms=120,
        latency_basis="client_e2e",
        result_status="error",
    )
    error_row["error_type"] = "RuntimeError"

    async def error_runner(_queries, **_kwargs):
        return [error_row]

    monkeypatch.setattr("scripts.retrieval_benchmark.run_mcp_queries", error_runner)
    args = _cli_args(
        parser,
        dataset,
        tmp_path / "current.json",
        baseline_report=str(baseline_path),
    )

    report = await _async_main(args)

    assert report["performance_comparison"]["status"] == "skipped_tool_errors"
    assert report["user_path"]["queries"] == [error_row]


def test_cli_tool_error_exit_code_precedes_other_failures(tmp_path, monkeypatch):
    """测量错误报告仍落盘，退出码 4 优先于 consistency=2 和 performance=3。"""
    from scripts.retrieval_benchmark import (
        REPO_ROOT,
        build_parser,
        main,
    )

    parser = build_parser()
    (REPO_ROOT / "docs" / "plan").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=REPO_ROOT / "docs" / "plan") as directory:
        root = Path(directory)
        dataset = root / "dataset.jsonl"
        dataset.write_text(json.dumps(_query_dict()) + "\n", encoding="utf-8")
        query = load_dataset(dataset).queries[0]
        error_row = evaluate_query(
            query,
            [],
            latency_ms=12.5,
            latency_basis="client_e2e",
            result_status="error",
        )
        error_row["error_type"] = "RuntimeError"

        async def fake_async_main(_args):
            return {
                "user_path": {"queries": [error_row]},
                "consistency": {"status": "fail"},
                "performance_comparison": {"status": "fail"},
            }

        monkeypatch.setattr("scripts.retrieval_benchmark._async_main", fake_async_main)
        output = root / "tool-error.json"
        args = _cli_args(parser, dataset, output)
        monkeypatch.setattr("sys.argv", ["retrieval_benchmark.py"] + _argv_from_args(args))

        with pytest.raises(SystemExit) as exc_info:
            main()

        assert exc_info.value.code == 4
        saved = json.loads(output.read_text(encoding="utf-8"))
        assert saved["user_path"]["queries"][0]["result_status"] == "error"
        assert saved["user_path"]["queries"][0]["error_type"] == "RuntimeError"
