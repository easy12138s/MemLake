"""多资产检索 Benchmark：显式 HTTP MCP 用户路径与强制只读 SELECT 消融。

安全边界：
- 不创建 FastMCP app、不进入 lifespan、不写审计或业务表；用户路径只连接调用方
  显式给出的、由快照恢复的独立 ``*_test`` HTTP MCP 环境。
- 消融只使用显式数据库 URL 建立 ``default_transaction_read_only=on`` 连接，复用
  VectorSearcher、FullTextSearcher、rrf_fuse、_apply_rerank；不调用 hybrid_search，
  因而不会触碰进程全局 session factory。生产库也只能执行该只读消融。
- Key、数据库密码和 .env 均不进入报告。真实题库/报告只能写 docs/plan（该目录不入库）。

JSONL 的 relevant 形如 ``{node_id: {grade: 0|1|2, title, node_type}}``。省略
match_mode/min_score 分别采用生产默认 all/0.5；显式 min_score=null 表示关闭阈值。

示例（仅独立测试 MCP）：
    python scripts/retrieval_benchmark.py --mode mcp --dataset tests/fixtures/retrieval_benchmark.jsonl \
      --mcp-url http://localhost:8000/mcp --mcp-key "$MEMLAKE_TEST_KEY" \
      --mcp-test-environment --snapshot-id synthetic-snapshot-v1 --schema-head 0008 \
      --embedding-model synthetic-embedding --reranker-model synthetic-reranker \
      --output docs/plan/retrieval-benchmark-2026-12-08.json

示例（显式 SELECT 消融）：
    python scripts/retrieval_benchmark.py --mode ablation --dataset tests/fixtures/retrieval_benchmark.jsonl \
      --database-url postgresql+psycopg_async://user:pass@host/memlake_test \
      --embedding-url http://localhost:8001 --embedding-model synthetic-embedding \
      --reranker-model synthetic-reranker --reranker --snapshot-id synthetic-snapshot-v1 \
      --output docs/plan/retrieval-benchmark-2026-12-08.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy.engine import URL, make_url

TOOLS = frozenset({"search_similar_requirements", "search_code_snippets"})
QUERY_TYPES = frozenset(
    {"natural_language", "identifier", "troubleshooting", "design", "implementation"}
)
TOOL_NODE_TYPES = {
    "search_similar_requirements": ("Requirement",),
    "search_code_snippets": ("CodeSnippet", "Pitfall", "Solution", "DesignIntent"),
}
METRIC_NAMES = ("recall@5", "recall@10", "precision@5", "mrr@10", "ndcg@10")
DEFAULT_MATCH_MODE = "all"
DEFAULT_MIN_SCORE = 0.5
DEFAULT_RERANK_TOP_K = 10
REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class RelevantNode:
    node_id: str
    grade: int
    title: str
    node_type: str


@dataclass(frozen=True)
class BenchmarkQuery:
    query_id: str
    query: str
    tool: str
    scope: dict[str, uuid.UUID]
    query_type: str
    relevant: dict[str, RelevantNode]
    top_n: int
    match_mode: str
    min_score: float | None

    @property
    def scope_kind(self) -> str:
        return next(iter(self.scope))


@dataclass(frozen=True)
class Dataset:
    queries: tuple[BenchmarkQuery, ...]
    sha256: str


@dataclass(frozen=True)
class AblationRunResult:
    rows: tuple[dict[str, Any], ...]
    schema_head: str
    corpus_fingerprint: str
    embedding_health: dict[str, Any]
    reranker_actual: dict[str, Any]


def _json_object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复 JSON 键: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"非法 JSON 数值: {value}")


def _uuid(value: Any, field: str) -> uuid.UUID:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是 UUID 字符串")
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"{field} 必须是合法 UUID") from exc


def _parse_query(raw: Any, line_number: int) -> BenchmarkQuery:
    if not isinstance(raw, dict):
        raise ValueError(f"第 {line_number} 行必须是 JSON 对象")
    required = {"query_id", "query", "tool", "scope", "query_type", "relevant", "top_n"}
    allowed = required | {"match_mode", "min_score"}
    missing = sorted(required - raw.keys())
    unknown = sorted(raw.keys() - allowed)
    if missing:
        raise ValueError(f"第 {line_number} 行缺少字段: {', '.join(missing)}")
    if unknown:
        raise ValueError(f"第 {line_number} 行含未知字段: {', '.join(unknown)}")

    query_id = raw["query_id"]
    query = raw["query"]
    if not isinstance(query_id, str) or not query_id.strip() or query_id != query_id.strip():
        raise ValueError(f"第 {line_number} 行 query_id 必须是无首尾空白的非空字符串")
    if not isinstance(query, str) or not query.strip():
        raise ValueError(f"第 {line_number} 行 query 必须是非空字符串")
    tool = raw["tool"]
    if tool not in TOOLS:
        raise ValueError(f"第 {line_number} 行未知 tool: {tool!r}")
    if raw["query_type"] not in QUERY_TYPES:
        raise ValueError(f"第 {line_number} 行非法 query_type: {raw['query_type']!r}")

    scope_raw = raw["scope"]
    if not isinstance(scope_raw, dict) or set(scope_raw) not in ({"project_id"}, {"system_id"}):
        raise ValueError(f"第 {line_number} 行 scope 必须且只能包含 project_id/system_id 之一")
    scope_kind = next(iter(scope_raw))
    scope = {scope_kind: _uuid(scope_raw[scope_kind], f"第 {line_number} 行 scope.{scope_kind}")}

    top_n = raw["top_n"]
    if type(top_n) is not int or not 1 <= top_n <= 200:
        raise ValueError(f"第 {line_number} 行 top_n 必须是 1..200 的整数")
    match_mode = raw.get("match_mode", DEFAULT_MATCH_MODE)
    if match_mode is None:
        match_mode = DEFAULT_MATCH_MODE
    if match_mode not in {"all", "any"}:
        raise ValueError(f"第 {line_number} 行非法 match_mode: {match_mode!r}")
    min_score = raw.get("min_score", DEFAULT_MIN_SCORE)
    if min_score is not None and (
        type(min_score) not in {int, float}
        or not math.isfinite(min_score)
        or not 0 <= min_score <= 1
    ):
        raise ValueError(f"第 {line_number} 行 min_score 必须是 0..1 的有限数值或 null")
    if min_score is not None:
        min_score = float(min_score)

    relevant_raw = raw["relevant"]
    if not isinstance(relevant_raw, dict):
        raise ValueError(f"第 {line_number} 行 relevant 必须是 node_id 映射")
    relevant: dict[str, RelevantNode] = {}
    allowed_node_types = set(TOOL_NODE_TYPES[tool])
    for raw_node_id, annotation in relevant_raw.items():
        node_id = str(_uuid(raw_node_id, f"第 {line_number} 行 relevant.node_id"))
        if not isinstance(annotation, dict) or set(annotation) != {"grade", "title", "node_type"}:
            raise ValueError(
                f"第 {line_number} 行 relevant[{node_id}] 必须仅含 grade/title/node_type"
            )
        grade = annotation["grade"]
        if type(grade) is not int or grade not in {0, 1, 2}:
            raise ValueError(f"第 {line_number} 行 relevant[{node_id}].grade 必须为 0/1/2")
        title = annotation["title"]
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"第 {line_number} 行 relevant[{node_id}].title 必须非空")
        node_type = annotation["node_type"]
        if node_type not in allowed_node_types:
            raise ValueError(
                f"第 {line_number} 行 relevant[{node_id}].node_type 与 tool 不匹配: {node_type!r}"
            )
        relevant[node_id] = RelevantNode(node_id, grade, title, node_type)

    return BenchmarkQuery(
        query_id=query_id,
        query=query,
        tool=tool,
        scope=scope,
        query_type=raw["query_type"],
        relevant=relevant,
        top_n=top_n,
        match_mode=match_mode,
        min_score=min_score,
    )


def load_dataset(path: str | Path) -> Dataset:
    """严格读取 JSONL；空行、重复键/ID、非法枚举和分数均直接失败。"""
    dataset_path = Path(path)
    raw_bytes = dataset_path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("数据集必须是 UTF-8 JSONL") from exc
    if not text.strip():
        raise ValueError("数据集不能为空")

    queries: list[BenchmarkQuery] = []
    seen_ids: set[str] = set()
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            raise ValueError(f"第 {line_number} 行为空；JSONL 不允许空行")
        try:
            raw = json.loads(
                line,
                object_pairs_hook=_json_object_without_duplicates,
                parse_constant=_reject_json_constant,
            )
            query = _parse_query(raw, line_number)
        except (json.JSONDecodeError, ValueError) as exc:
            if str(exc).startswith(f"第 {line_number} 行"):
                raise
            raise ValueError(f"第 {line_number} 行: {exc}") from exc
        if query.query_id in seen_ids:
            raise ValueError(f"第 {line_number} 行重复 query_id: {query.query_id}")
        seen_ids.add(query.query_id)
        queries.append(query)
    return Dataset(tuple(queries), digest)


def evaluate_ranking(
    relevant: Mapping[str, int], ranked_ids: Sequence[str]
) -> dict[str, float | int]:
    """按首次出现去重后计算指标；P@5 固定除以 5，零正相关的 NDCG/Recall 为 0。"""
    positive = {str(node_id): grade for node_id, grade in relevant.items() if grade > 0}
    deduped = list(dict.fromkeys(str(node_id) for node_id in ranked_ids))

    def hits_at(k: int) -> set[str]:
        return set(deduped[:k]) & positive.keys()

    relevant_count = len(positive)
    recall_5 = len(hits_at(5)) / relevant_count if relevant_count else 0.0
    recall_10 = len(hits_at(10)) / relevant_count if relevant_count else 0.0
    precision_5 = len(hits_at(5)) / 5

    reciprocal_rank = 0.0
    for rank, node_id in enumerate(deduped[:10], start=1):
        if node_id in positive:
            reciprocal_rank = 1.0 / rank
            break

    dcg = sum(
        (2 ** positive[node_id] - 1) / math.log2(rank + 1)
        for rank, node_id in enumerate(deduped[:10], start=1)
        if node_id in positive
    )
    ideal_grades = sorted(positive.values(), reverse=True)[:10]
    idcg = sum(
        (2**grade - 1) / math.log2(rank + 1)
        for rank, grade in enumerate(ideal_grades, start=1)
    )
    ndcg = dcg / idcg if idcg else 0.0

    return {
        "recall@5": recall_5,
        "recall@10": recall_10,
        "precision@5": precision_5,
        "mrr@10": reciprocal_rank,
        "ndcg@10": ndcg,
        "returned": len(ranked_ids),
        "unique_returned": len(deduped),
        "duplicate_returned": len(ranked_ids) - len(deduped),
    }


def evaluate_query(
    query: BenchmarkQuery,
    hits: Sequence[Mapping[str, Any]],
    *,
    degraded: bool = False,
    degraded_reason: str | None = None,
    latency_ms: float = 0.0,
    reranker: Mapping[str, Any] | None = None,
    fused_pool: int | None = None,
    candidates: int | None = None,
    candidate_basis: str = "final_ranking_only",
    latency_basis: str = "unspecified",
    run_index: int = 1,
    result_status: str = "success",
    error_type: str | None = None,
) -> dict[str, Any]:
    """生成单题排名与指标；node_type 指标保留完整用户排名，仅缩小正相关集合。"""
    ranked_ids = [str(hit["node_id"]) for hit in hits]
    relevance = {node_id: annotation.grade for node_id, annotation in query.relevant.items()}
    raw_metrics = evaluate_ranking(relevance, ranked_ids)
    metrics = {name: raw_metrics[name] for name in METRIC_NAMES}

    node_type_metrics: dict[str, dict[str, float | int]] = {}
    for node_type in TOOL_NODE_TYPES[query.tool]:
        typed_relevance = {
            node_id: annotation.grade
            for node_id, annotation in query.relevant.items()
            if annotation.node_type == node_type and annotation.grade > 0
        }
        if not typed_relevance:
            continue
        typed = evaluate_ranking(typed_relevance, ranked_ids)
        node_type_metrics[node_type] = {name: typed[name] for name in METRIC_NAMES}

    ranking = [
        {
            "node_id": str(hit["node_id"]),
            "title": str(hit.get("title", "")),
            "node_type": str(hit.get("node_type", "")),
            "score": hit.get("score"),
            "source": hit.get("source"),
            "matched_facet": hit.get("matched_facet"),
        }
        for hit in hits
    ]
    return {
        "query_id": query.query_id,
        "query": query.query,
        "tool": query.tool,
        "scope": {key: str(value) for key, value in query.scope.items()},
        "scope_kind": query.scope_kind,
        "query_type": query.query_type,
        "top_n": query.top_n,
        "engine_top_k": engine_top_k(query.top_n),
        "match_mode": query.match_mode,
        "min_score": query.min_score,
        "ranking": ranking,
        "metrics": metrics,
        "node_type_metrics": node_type_metrics,
        "returned": raw_metrics["returned"],
        "unique_returned": raw_metrics["unique_returned"],
        "duplicate_returned": raw_metrics["duplicate_returned"],
        "fused_pool": fused_pool,
        "candidates": candidates,
        "candidate_basis": candidate_basis,
        "degraded": degraded,
        "degraded_reason": degraded_reason,
        "latency_ms": round(float(latency_ms), 3),
        "latency_basis": latency_basis,
        "run_index": run_index,
        "result_status": result_status,
        "error_type": error_type,
        "reranker": dict(
            reranker
            or {"status": "not_executed", "executed": False, "calls": 0, "fallbacks": 0}
        ),
    }


def _mean_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {"count": len(rows)}
    for name in METRIC_NAMES:
        result[name] = sum(float(row["metrics"][name]) for row in rows) / len(rows) if rows else 0.0
    return result


def _mean_group_summaries(groups: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {"count": len(groups)}
    for name in METRIC_NAMES:
        result[name] = (
            sum(float(summary[name]) for summary in groups.values()) / len(groups) if groups else 0.0
        )
    return result


def aggregate_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """查询宏平均 + query_type/node_type 组内宏平均 + 类型间等权宏平均。"""
    by_query_type: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_query_type.setdefault(str(row["query_type"]), []).append(row)
    query_type_summaries = {
        query_type: _mean_metrics(group) for query_type, group in sorted(by_query_type.items())
    }

    typed_rows: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        for node_type, metrics in row.get("node_type_metrics", {}).items():
            typed_rows.setdefault(node_type, []).append({"metrics": metrics})
    node_type_summaries = {
        node_type: _mean_metrics(group) for node_type, group in sorted(typed_rows.items())
    }
    return {
        "overall": _mean_metrics(rows),
        "by_query_type": query_type_summaries,
        "query_type_macro": _mean_group_summaries(query_type_summaries),
        "by_node_type": node_type_summaries,
        "node_type_macro": _mean_group_summaries(node_type_summaries),
    }


def percentile(values: Sequence[float], q: float) -> float | None:
    """与 PostgreSQL percentile_cont 一致的线性插值；空样本为 None。"""
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    rank = q * (len(ordered) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    fraction = rank - lower
    result = ordered[lower] + (ordered[upper] - ordered[lower]) * fraction
    return round(result, 3)


def _performance_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    latencies = [float(row["latency_ms"]) for row in rows]
    return {
        "sample_count": len(rows),
        "mean_ms": (
            round(sum(latencies) / len(latencies), 3) if latencies else None
        ),
        "p50_ms": percentile(latencies, 0.5),
        "p95_ms": percentile(latencies, 0.95),
        "p99_ms": percentile(latencies, 0.99),
        "max_ms": round(max(latencies), 3) if latencies else None,
    }


def aggregate_performance(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """聚合正常客户端延迟，并显式保留被排除样本的分类计数。"""
    eligible: list[Mapping[str, Any]] = []
    excluded = {"error": 0, "degraded": 0, "non_client_e2e": 0}
    for row in rows:
        if row.get("result_status", "success") != "success":
            excluded["error"] += 1
        elif row.get("degraded", False):
            excluded["degraded"] += 1
        elif row.get("latency_basis") != "client_e2e":
            excluded["non_client_e2e"] += 1
        else:
            eligible.append(row)

    by_tool: dict[str, list[Mapping[str, Any]]] = {}
    by_query_type: dict[str, list[Mapping[str, Any]]] = {}
    for row in eligible:
        by_tool.setdefault(str(row.get("tool", "unknown")), []).append(row)
        by_query_type.setdefault(str(row.get("query_type", "unknown")), []).append(row)
    return {
        "overall": _performance_summary(eligible),
        "by_tool": {
            name: _performance_summary(group) for name, group in sorted(by_tool.items())
        },
        "by_query_type": {
            name: _performance_summary(group)
            for name, group in sorted(by_query_type.items())
        },
        "excluded": {**excluded, "total": sum(excluded.values())},
    }


def _report_rows(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if not isinstance(report.get("performance_protocol"), Mapping):
        raise ValueError("报告缺少 performance_protocol，无法比较")
    user_path = report.get("user_path")
    if not isinstance(user_path, Mapping) or "performance" not in user_path:
        raise ValueError("报告缺少 user_path.performance，无法比较")
    rows = user_path.get("queries")
    if not isinstance(rows, list):
        raise ValueError("报告缺少 user_path.queries 原始行")
    return rows


def _eligible_rows(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        row
        for row in rows
        if row.get("result_status", "success") == "success"
        and not row.get("degraded", False)
        and row.get("latency_basis") == "client_e2e"
    ]


def _validate_performance_compatibility(
    baseline: Mapping[str, Any], current: Mapping[str, Any]
) -> None:
    baseline_fp = baseline.get("fingerprint")
    current_fp = current.get("fingerprint")
    if not isinstance(baseline_fp, Mapping) or not isinstance(current_fp, Mapping):
        raise ValueError("报告缺少 fingerprint")
    # commit 是预期变化项，整体 fingerprint.sha256 因而不适合直接比较。
    for field in (
        "schema_head",
        "dataset_sha256",
        "snapshot_id",
        "corpus_fingerprint",
        "configurations",
    ):
        if baseline_fp.get(field) != current_fp.get(field):
            raise ValueError(f"基线与当前 {field} 不一致")
    for parent, fields in (
        ("embedding", ("model", "dimension")),
        ("reranker", ("enabled", "model", "top_k")),
    ):
        baseline_config = baseline_fp.get(parent) or {}
        current_config = current_fp.get(parent) or {}
        for field in fields:
            if baseline_config.get(field) != current_config.get(field):
                raise ValueError(f"基线与当前 {parent}.{field} 不一致")
    baseline_protocol = baseline["performance_protocol"]
    current_protocol = current["performance_protocol"]
    for field in ("repeat", "warmup", "concurrency"):
        if baseline_protocol.get(field) != current_protocol.get(field):
            raise ValueError(f"基线与当前 performance_protocol.{field} 不一致")


def _query_latency_medians(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, float]:
    grouped: dict[str, list[float]] = {}
    for row in rows:
        grouped.setdefault(str(row["query_id"]), []).append(float(row["latency_ms"]))
    return {
        query_id: percentile(latencies, 0.5) or 0.0
        for query_id, latencies in grouped.items()
    }


def _performance_deltas(
    baseline: Mapping[str, Any], current: Mapping[str, Any]
) -> tuple[dict[str, float | None], dict[str, float | None]]:
    delta: dict[str, float | None] = {}
    ratio: dict[str, float | None] = {}
    for field in ("mean_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms"):
        before = baseline.get(field)
        after = current.get(field)
        if before is None or after is None:
            delta[field] = None
            ratio[field] = None
            continue
        delta[field] = round(float(after) - float(before), 3)
        ratio[field] = (
            round(delta[field] / float(before), 6) if float(before) != 0 else None
        )
    return delta, ratio


def _quality_deltas(
    baseline: Mapping[str, Any], current: Mapping[str, Any]
) -> dict[str, float]:
    try:
        before = baseline["user_path"]["metrics"]["overall"]
        after = current["user_path"]["metrics"]["overall"]
    except (KeyError, TypeError) as exc:
        raise ValueError("报告缺少 user_path.metrics.overall") from exc
    return {
        name: round(float(after[name]) - float(before[name]), 6)
        for name in METRIC_NAMES
    }


def compare_performance_reports(
    baseline: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    max_p95_regression_ms: float | None = None,
    max_p95_regression_ratio: float | None = None,
) -> dict[str, Any]:
    """比较同条件报告；无阈值只报告，双阈值同时超限才判定回归。"""
    for name, value in (
        ("max_p95_regression_ms", max_p95_regression_ms),
        ("max_p95_regression_ratio", max_p95_regression_ratio),
    ):
        if value is not None and (
            not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ValueError(f"{name} 必须是非负有限数值")

    baseline_all_rows = _report_rows(baseline)
    current_all_rows = _report_rows(current)
    baseline_rows = _eligible_rows(baseline_all_rows)
    current_rows = _eligible_rows(current_all_rows)
    _validate_performance_compatibility(baseline, current)
    baseline_queries = _query_latency_medians(baseline_rows)
    current_queries = _query_latency_medians(current_rows)
    if set(baseline_queries) != set(current_queries) or not baseline_queries:
        raise ValueError("基线与当前 eligible query_id 集合不一致")

    baseline_performance = aggregate_performance(baseline_all_rows)
    current_performance = aggregate_performance(current_all_rows)
    delta, ratio = _performance_deltas(
        baseline_performance["overall"], current_performance["overall"]
    )
    per_query = []
    for query_id in sorted(baseline_queries):
        before = baseline_queries[query_id]
        after = current_queries[query_id]
        difference = round(after - before, 3)
        per_query.append(
            {
                "query_id": query_id,
                "baseline_ms": before,
                "current_ms": after,
                "delta_ms": difference,
                "delta_ratio": (
                    round(difference / before, 6) if before != 0 else None
                ),
            }
        )

    baseline_p95 = baseline_performance["overall"]["p95_ms"]
    delta_p95 = delta["p95_ms"]
    ratio_p95 = ratio["p95_ms"]
    if max_p95_regression_ratio is not None and not baseline_p95:
        raise ValueError("baseline p95 为 0/None，不能应用 ratio 阈值")
    absolute_exceeded = (
        max_p95_regression_ms is not None
        and delta_p95 is not None
        and delta_p95 > max_p95_regression_ms
    )
    relative_exceeded = (
        max_p95_regression_ratio is not None
        and ratio_p95 is not None
        and ratio_p95 > max_p95_regression_ratio
    )
    if max_p95_regression_ms is None and max_p95_regression_ratio is None:
        status = "report"
    elif max_p95_regression_ms is not None and max_p95_regression_ratio is not None:
        status = "fail" if absolute_exceeded and relative_exceeded else "pass"
    else:
        status = "fail" if absolute_exceeded or relative_exceeded else "pass"
    return {
        "status": status,
        "overall": {
            "baseline": baseline_performance["overall"],
            "current": current_performance["overall"],
            "delta": delta,
            "ratio": ratio,
        },
        "per_query": per_query,
        "quality_deltas": _quality_deltas(baseline, current),
        "excluded": {
            "baseline": baseline_performance["excluded"],
            "current": current_performance["excluded"],
        },
    }


def engine_top_k(top_n: int) -> int:
    """复现 _run_hybrid_search 的候选池联动；数据集 top_n 已限制在 1..200。"""
    return min(max(top_n, 50), 500)


def build_fingerprint(
    *,
    commit: str,
    schema_head: str,
    dataset_sha256: str,
    snapshot_id: str,
    corpus_fingerprint: str | None,
    queries: Sequence[BenchmarkQuery],
    embedding: Mapping[str, Any],
    reranker: Mapping[str, Any],
    reranker_actual: Mapping[str, Any],
) -> dict[str, Any]:
    """构造含实际配置与 Reranker 事实计数的报告指纹，并生成稳定 SHA-256。"""
    configurations = sorted(
        {
            json.dumps(
                {
                    "top_n": query.top_n,
                    "engine_top_k": engine_top_k(query.top_n),
                    "match_mode": query.match_mode,
                    "min_score": query.min_score,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            for query in queries
        },
        key=str,
    )
    payload: dict[str, Any] = {
        "commit": commit,
        "schema_head": schema_head,
        "dataset_sha256": dataset_sha256,
        "snapshot_id": snapshot_id,
        "corpus_fingerprint": corpus_fingerprint,
        "configurations": [json.loads(item) for item in configurations],
        "algorithm": {"rrf_k": 60, "graph_expansion": False, "top_n_clamp": 200},
        "embedding": dict(embedding),
        "reranker": {**dict(reranker), "actual": dict(reranker_actual)},
    }
    payload["sha256"] = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    return payload


def read_only_database_url(database_url: str, *, statement_timeout_ms: int) -> URL:
    """显式 DSN 加数据库级只读/超时保护；不读取 DATABASE_URL 或 .env。"""
    if type(statement_timeout_ms) is not int or statement_timeout_ms < 1:
        raise ValueError("statement_timeout_ms 必须是正整数")
    url = make_url(database_url)
    if url.drivername != "postgresql+psycopg_async":
        raise ValueError("消融 database_url 必须使用 postgresql+psycopg_async")
    if "options" in url.query:
        raise ValueError("database_url 不得自带 options；请使用脚本生成的只读 options")
    options = f"-c default_transaction_read_only=on -c statement_timeout={statement_timeout_ms}"
    return url.set(query={**url.query, "options": options})


def build_mcp_arguments(query: BenchmarkQuery) -> dict[str, Any]:
    """只传显式 scope，绝不触发 Key 隐式 scope 兜底。"""
    return {
        "query": query.query,
        query.scope_kind: str(query.scope[query.scope_kind]),
        "top_n": query.top_n,
        "min_score": query.min_score,
        "match_mode": query.match_mode,
        "semantic_tags": False,
    }


def _mcp_payload(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    content = getattr(result, "content", None)
    if content and getattr(content[0], "text", None):
        payload = json.loads(content[0].text)
        if isinstance(payload, dict):
            return payload
    raise ValueError("MCP 检索响应缺少 JSON object structured_content")


def create_http_mcp_client(mcp_url: str, mcp_key: str) -> Any:
    """构造真实 HTTP 传输；FastMCP Client 本身不接收 headers 参数。"""
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    transport = StreamableHttpTransport(mcp_url, headers={"X-MCP-Key": mcp_key})
    return Client(transport)


async def run_mcp_queries(
    queries: Sequence[BenchmarkQuery],
    *,
    mcp_url: str,
    mcp_key: str,
    client_factory: Any = None,
    repeat: int = 1,
    warmup: int = 0,
) -> list[dict[str, Any]]:
    """逐题执行真实 HTTP FastMCP；预热失败抛出，测量异常记录类型并继续。"""
    if not mcp_url.startswith(("http://", "https://")):
        raise ValueError("mcp_url 必须是显式 HTTP(S) URL")
    if not mcp_key:
        raise ValueError("调用方必须显式提供 MCP Key")
    if type(repeat) is not int or repeat < 1:
        raise ValueError("repeat 必须是正整数")
    if type(warmup) is not int or warmup < 0:
        raise ValueError("warmup 必须是非负整数")
    if client_factory is None:
        client_context = create_http_mcp_client(mcp_url, mcp_key)
    else:
        client_context = client_factory(mcp_url, headers={"X-MCP-Key": mcp_key})

    rows: list[dict[str, Any]] = []
    async with client_context as client:
        for query in queries:
            for _ in range(warmup):
                await client.call_tool(query.tool, build_mcp_arguments(query))
            for run_index in range(1, repeat + 1):
                started = time.perf_counter()
                try:
                    result = await client.call_tool(query.tool, build_mcp_arguments(query))
                    latency_ms = (time.perf_counter() - started) * 1000
                    payload = _mcp_payload(result)
                    fused = payload.get("fused", [])
                    if not isinstance(fused, list):
                        raise ValueError(f"MCP {query.query_id} 响应 fused 不是数组")
                except Exception as exc:  # noqa: BLE001 - 单题失败保留报告并继续后续测量
                    latency_ms = (time.perf_counter() - started) * 1000
                    rows.append(
                        evaluate_query(
                            query,
                            [],
                            latency_ms=latency_ms,
                            latency_basis="client_e2e",
                            run_index=run_index,
                            result_status="error",
                            error_type=type(exc).__name__,
                            reranker={
                                "status": "not_observable_over_mcp",
                                "executed": None,
                                "calls": None,
                                "fallbacks": None,
                            },
                            candidate_basis="mcp_call_error_no_candidates",
                        )
                    )
                    continue
                rows.append(
                    evaluate_query(
                        query,
                        fused,
                        degraded=bool(payload.get("degraded", False)),
                        degraded_reason=payload.get("degraded_reason"),
                        latency_ms=latency_ms,
                        latency_basis="client_e2e",
                        run_index=run_index,
                        result_status="success",
                        reranker={
                            "status": "not_observable_over_mcp",
                            "executed": None,
                            "calls": None,
                            "fallbacks": None,
                        },
                        fused_pool=None,
                        candidates=payload.get("candidates_total"),
                        candidate_basis=(
                            "mcp candidates_total=min_score过滤后/top_n截断前；"
                            "fused_pool未由MCP出参暴露"
                        ),
                    )
                )
    return rows


def _fuse_pool(
    vector_results: list[Any],
    fulltext_results: list[Any],
    exact_results: list[Any] | None = None,
) -> list[Any]:
    from mem_lake.search.fusion import _apply_vector_scores, rrf_fuse

    result_lists = [vector_results, fulltext_results]
    if exact_results is not None:
        result_lists.append(exact_results)
    pool = rrf_fuse(
        result_lists, k=60, top_n=sum(len(results) for results in result_lists)
    )
    return _apply_vector_scores(pool, vector_results, exact_results)


def _filter_ablation_pool(
    query: BenchmarkQuery,
    pool: list[Any],
    vector_results: list[Any],
    fulltext_results: list[Any],
    exact_results: list[Any] | None = None,
) -> list[Any]:
    """复现 fusion：完整融合池形成后、Reranker/top_n 前应用阈值。"""
    if query.min_score is None:
        return pool
    vector_scores = {
        result.node_id: result.score for result in vector_results if result.score is not None
    }
    exempt_ids = {result.node_id for result in fulltext_results}
    exempt_ids.update(result.node_id for result in exact_results or [])
    return [
        result
        for result in pool
        if result.node_id in exempt_ids
        or result.node_id not in vector_scores
        or vector_scores[result.node_id] >= query.min_score
    ]


def assemble_ablation_rankings(
    query: BenchmarkQuery,
    vector_results: list[Any],
    fulltext_results: list[Any],
    *,
    exact_results: list[Any] | None = None,
    reranked: Sequence[Any],
) -> dict[str, dict[str, Any]]:
    """复现阈值/最终 top_n，分别保留 fused_pool 与 candidates 口径。"""
    pool = _filter_ablation_pool(
        query,
        _fuse_pool(vector_results, fulltext_results, exact_results),
        vector_results,
        fulltext_results,
        exact_results,
    )
    vector_scores = {
        result.node_id: result.score for result in vector_results if result.score is not None
    }
    fulltext_ids = {result.node_id for result in fulltext_results}

    def passes(result: Any, *, fulltext_exempt: bool = True) -> bool:
        if fulltext_exempt and result.node_id in fulltext_ids:
            return True
        if result.node_id not in vector_scores:
            return True
        threshold = query.min_score if query.min_score is not None else 0.0
        return vector_scores.get(result.node_id, -1) >= threshold

    def final(results: Iterable[Any], *, fulltext_exempt: bool = True) -> list[Any]:
        selected = list(results)
        if query.min_score is not None:
            selected = [result for result in selected if passes(result, fulltext_exempt=fulltext_exempt)]
        return selected

    vector_candidates = sum(1 for result in vector_results if passes(result, fulltext_exempt=False))
    candidates = len(pool)
    basis = "fused_pool/candidates=min_score过滤后、top_n截断前的已检索候选池"
    exact_results = exact_results or []
    return {
        "exact": {
            "hits": list(exact_results[: query.top_n]),
            "fused_pool": len(exact_results),
            "candidates": len(exact_results),
            "candidate_basis": "exact候选池；确定性标识符命中豁免min_score",
        },
        "vector": {
            "hits": final(vector_results[: query.top_n], fulltext_exempt=False),
            "fused_pool": len(vector_results),
            "candidates": vector_candidates,
            "candidate_basis": "vector候选池；" + basis,
        },
        "fulltext": {
            "hits": list(fulltext_results[: query.top_n]),
            "fused_pool": len(fulltext_results),
            "candidates": len(fulltext_results),
            "candidate_basis": "fulltext候选池；全文命中豁免min_score",
        },
        "rrf": {
            "hits": list(pool[: query.top_n]),
            "fused_pool": len(pool),
            "candidates": candidates,
            "candidate_basis": basis,
        },
        "rrf_rerank": {
            "hits": list(reranked[: query.top_n]),
            "fused_pool": len(pool),
            "candidates": candidates,
            "candidate_basis": basis + "；rerank仅重排top_n候选",
        },
    }


class RerankTrackingClient:
    """代理 EmbeddingClient，仅观测调用，不改变 _apply_rerank 的输入或回退逻辑。"""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.calls = 0
        self.successful_calls = 0
        self.failures = 0
        self.unavailable_fallbacks = 0

    async def embed_one(self, *args: Any, **kwargs: Any) -> list[float]:
        return await self._client.embed_one(*args, **kwargs)

    async def health(self) -> dict[str, Any]:
        return await self._client.health()

    async def has_rerank(self) -> bool:
        try:
            available = bool(await self._client.has_rerank())
        except Exception:
            self.unavailable_fallbacks += 1
            raise
        if not available:
            self.unavailable_fallbacks += 1
        return available

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        self.calls += 1
        try:
            result = await self._client.rerank(query, texts)
        except Exception:
            self.failures += 1
            raise
        self.successful_calls += 1
        return result

    @property
    def actual(self) -> dict[str, Any]:
        fallbacks = self.failures + self.unavailable_fallbacks
        if self.successful_calls and fallbacks:
            status = "partial_fallback"
        elif self.successful_calls:
            status = "executed"
        elif fallbacks:
            status = "fallback"
        else:
            status = "not_executed"
        return {
            "status": status,
            "executed": self.successful_calls > 0,
            "calls": self.calls,
            "successful_calls": self.successful_calls,
            "fallbacks": fallbacks,
        }


def _search_hit(result: Any) -> dict[str, Any]:
    return {
        "node_id": str(result.node_id),
        "title": result.title,
        "node_type": result.node_type,
        "score": result.score,
        "source": result.source,
        "matched_facet": result.matched_facet,
    }


def _reranker_delta(before: Mapping[str, Any], after: Mapping[str, Any], enabled: bool) -> dict[str, Any]:
    delta = {
        key: int(after.get(key, 0)) - int(before.get(key, 0))
        for key in ("calls", "successful_calls", "fallbacks")
    }
    if not enabled:
        return {"status": "disabled", "executed": False, **delta}
    if delta["successful_calls"] and delta["fallbacks"]:
        status = "partial_fallback"
    elif delta["successful_calls"]:
        status = "executed"
    elif delta["fallbacks"]:
        status = "fallback"
    else:
        status = "not_executed"
    return {"status": status, "executed": delta["successful_calls"] > 0, **delta}


async def _corpus_fingerprint(session_factory: Any, queries: Sequence[BenchmarkQuery]) -> str:
    """对显式 scope 内语料和向量做只读哈希；哈希报告不含正文或标题。"""
    from sqlalchemy import or_, select
    from sqlalchemy.sql import cast
    from sqlalchemy.types import Text

    from mem_lake.knowledge.models import KnowledgeNode, NodeEmbedding

    conditions = []
    for query in queries:
        if "project_id" in query.scope:
            conditions.append(KnowledgeNode.project_id == query.scope["project_id"])
        else:
            system_id = query.scope["system_id"]
            conditions.append(KnowledgeNode.system_id == system_id)
            from mem_lake.knowledge.models import SystemProject

            project_ids = select(SystemProject.project_id).where(SystemProject.system_id == system_id)
            conditions.append(KnowledgeNode.project_id.in_(project_ids))
    if not conditions:
        return hashlib.sha256(b"").hexdigest()
    scope_condition = or_(*conditions)
    digest = hashlib.sha256()
    async with session_factory() as session:
        nodes = await session.execute(
            select(
                KnowledgeNode.id,
                KnowledgeNode.project_id,
                KnowledgeNode.system_id,
                KnowledgeNode.type,
                KnowledgeNode.title,
                KnowledgeNode.content,
                KnowledgeNode.properties,
                KnowledgeNode.tags,
                KnowledgeNode.source,
                KnowledgeNode.status,
                KnowledgeNode.version,
                KnowledgeNode.is_deleted,
            )
            .where(scope_condition)
            .order_by(KnowledgeNode.id)
        )
        for row in nodes:
            digest.update(
                json.dumps(row._asdict(), ensure_ascii=False, sort_keys=True, default=str).encode(
                    "utf-8"
                )
            )
            digest.update(b"\n")
        embeddings = await session.execute(
            select(
                NodeEmbedding.node_id,
                NodeEmbedding.facet,
                cast(NodeEmbedding.content_vector, Text),
            )
            .join(KnowledgeNode, KnowledgeNode.id == NodeEmbedding.node_id)
            .where(scope_condition)
            .order_by(NodeEmbedding.node_id, NodeEmbedding.facet)
        )
        for row in embeddings:
            digest.update(json.dumps(tuple(row), ensure_ascii=False, default=str).encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()


async def run_ablation_queries(
    queries: Sequence[BenchmarkQuery],
    *,
    database_url: str,
    embedding_url: str,
    embedding_dimension: int,
    reranker_enabled: bool,
    reranker_model: str,
    reranker_top_k: int = DEFAULT_RERANK_TOP_K,
    statement_timeout_ms: int = 30_000,
) -> AblationRunResult:
    """强制只读执行 Vector/FullText/RRF/RRF+Reranker，不创建内存 MCP app。"""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from mem_lake.config import get_settings
    from mem_lake.embedding.client import EmbeddingClient
    from mem_lake.gateway.tools.search_tools import _build_fulltext_query
    from mem_lake.knowledge.repository import get_system_project_ids
    from mem_lake.search.exact import ExactIdentifierSearcher
    from mem_lake.search.filters import FilterSpec
    from mem_lake.search.fulltext import FullTextSearcher
    from mem_lake.search.fusion import _apply_rerank, _load_full_contents
    from mem_lake.search.query_plan import build_query_plan
    from mem_lake.search.vector import VectorSearcher

    if reranker_enabled and not reranker_model:
        raise ValueError("启用 Reranker 时必须显式声明 reranker_model")
    settings = get_settings()
    settings.ENABLE_RERANK = reranker_enabled
    settings.RERANK_MODEL_PATH = reranker_model
    settings.RERANK_TOP_K = reranker_top_k

    engine = create_async_engine(
        read_only_database_url(database_url, statement_timeout_ms=statement_timeout_ms),
        pool_pre_ping=True,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    client = EmbeddingClient(base_url=embedding_url, dimension=embedding_dimension)
    tracker = RerankTrackingClient(client)
    rows: list[dict[str, Any]] = []
    system_projects: dict[uuid.UUID, tuple[uuid.UUID, ...]] = {}
    try:
        health = await client.health()
        async with session_factory() as session:
            versions = list((await session.execute(text("SELECT version_num FROM alembic_version"))).scalars())
        if not versions:
            raise ValueError("无法通过 SELECT 确认 alembic_version schema head")
        schema_head = ",".join(sorted(str(version) for version in versions))
        corpus_fingerprint = await _corpus_fingerprint(session_factory, queries)

        vector_searcher = VectorSearcher(tracker, diagnostics_enabled=True)
        fulltext_searcher = FullTextSearcher()
        for query in queries:
            scope = dict(query.scope)
            filters: Any
            if query.tool == "search_code_snippets" and "system_id" in scope:
                system_id = scope["system_id"]
                if system_id not in system_projects:
                    async with session_factory() as session:
                        project_ids = await get_system_project_ids(session, system_id=system_id)
                    if not project_ids:
                        raise ValueError(f"system {system_id} 下未挂载任何项目")
                    system_projects[system_id] = tuple(project_ids)
                filters = FilterSpec(
                    project_ids=system_projects[system_id],
                    system_id=system_id,
                    node_types=TOOL_NODE_TYPES[query.tool],
                )
            else:
                filters = FilterSpec(**scope, node_types=TOOL_NODE_TYPES[query.tool])

            started = time.perf_counter()
            degraded: dict[str, str] = {}
            try:
                query_vector = await tracker.embed_one(query.query, prompt_name="query")
                async with session_factory() as session:
                    vector_results = await vector_searcher.search_by_vector(
                        session, query_vector, top_k=engine_top_k(query.top_n), filters=filters
                    )
            except Exception as exc:  # noqa: BLE001 - 与 hybrid_search 一样按引擎降级
                vector_results = []
                degraded["vector"] = type(exc).__name__
            query_plan = build_query_plan(
                query.query, _build_fulltext_query(query.query, query.match_mode)
            )
            exact_terms = (
                query_plan.exact_terms if query.tool == "search_code_snippets" else ()
            )
            try:
                async with session_factory() as session:
                    exact_results = await ExactIdentifierSearcher().search(
                        session, exact_terms, engine_top_k(query.top_n), filters
                    )
            except Exception as exc:  # noqa: BLE001
                exact_results = []
                degraded["exact"] = type(exc).__name__
            try:
                async with session_factory() as session:
                    fulltext_results = await fulltext_searcher.search(
                        session, query_plan.keyword_query, engine_top_k(query.top_n), filters
                    )
            except Exception as exc:  # noqa: BLE001
                fulltext_results = []
                degraded["fulltext"] = type(exc).__name__

            pool = _filter_ablation_pool(
                query,
                _fuse_pool(vector_results, fulltext_results, exact_results),
                vector_results,
                fulltext_results,
                exact_results,
            )
            before_rerank = tracker.actual

            async def load_contents(node_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
                return await _load_full_contents(node_ids, session_factory=session_factory)

            reranked = await _apply_rerank(
                pool, tracker, query.top_n, query.query, content_loader=load_contents
            )
            after_rerank = tracker.actual
            reranker_actual = _reranker_delta(before_rerank, after_rerank, reranker_enabled)
            variants = assemble_ablation_rankings(
                query,
                vector_results,
                fulltext_results,
                exact_results=exact_results,
                reranked=reranked,
            )
            latency_ms = (time.perf_counter() - started) * 1000
            for variant, values in variants.items():
                row = evaluate_query(
                    query,
                    [_search_hit(result) for result in values["hits"]],
                    degraded=bool(degraded),
                    degraded_reason="; ".join(f"{key}: {value}" for key, value in degraded.items())
                    or None,
                    latency_ms=latency_ms,
                    latency_basis="shared_sequential_ablation_not_variant_comparable",
                    run_index=1,
                    result_status="success",
                    reranker=reranker_actual
                    if variant == "rrf_rerank"
                    else {"status": "not_applicable", "executed": False, "calls": 0, "fallbacks": 0},
                    fused_pool=values["fused_pool"],
                    candidates=values["candidates"],
                    candidate_basis=values["candidate_basis"],
                )
                row["variant"] = variant
                rows.append(row)
        return AblationRunResult(
            tuple(rows), schema_head, corpus_fingerprint, health, tracker.actual
        )
    finally:
        await client.close()
        await engine.dispose()


def _git_commit() -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True, stderr=subprocess.DEVNULL
    ).strip()


def _variant_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        variant: {
            "metrics": aggregate_metrics([row for row in rows if row["variant"] == variant]),
            "queries": [row for row in rows if row["variant"] == variant],
        }
        for variant in ("exact", "vector", "fulltext", "rrf", "rrf_rerank")
    }


def _consistency(mcp_rows: Sequence[Mapping[str, Any]], ablation_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rrf_rerank = {row["query_id"]: row for row in ablation_rows if row["variant"] == "rrf_rerank"}
    checks = []
    for mcp in mcp_rows:
        ablation = rrf_rerank[mcp["query_id"]]
        mcp_ids = [item["node_id"] for item in mcp["ranking"]]
        ablation_ids = [item["node_id"] for item in ablation["ranking"]]
        checks.append(
            {
                "query_id": mcp["query_id"],
                "tool": mcp["tool"],
                "scope_kind": mcp["scope_kind"],
                "ids_match": mcp_ids == ablation_ids,
                "candidates_match": mcp["candidates"] == ablation["candidates"],
                "mcp_returned": mcp["returned"],
                "ablation_returned": ablation["returned"],
            }
        )
    groups: dict[str, dict[str, Any]] = {}
    for check in checks:
        key = f"{check['tool']}:{check['scope_kind']}"
        group = groups.setdefault(key, {"count": 0, "passed": 0})
        group["count"] += 1
        group["passed"] += int(check["ids_match"] and check["candidates_match"])
    return {
        "status": "pass"
        if all(check["ids_match"] and check["candidates_match"] for check in checks)
        else "fail",
        "by_tool_scope": groups,
        "checks": checks,
    }


def _validate_args(args: argparse.Namespace) -> None:
    if type(args.repeat) is not int or args.repeat < 1:
        raise ValueError("repeat 必须是正整数")
    if type(args.warmup) is not int or args.warmup < 0:
        raise ValueError("warmup 必须是非负整数")
    for name in ("max_p95_regression_ms", "max_p95_regression_ratio"):
        value = getattr(args, name, None)
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError(f"{name} 必须是非负有限数值")
    if args.mode in {"mcp", "compare"}:
        for name in ("mcp_url", "mcp_key", "schema_head"):
            if not getattr(args, name):
                raise ValueError(f"{args.mode} 模式必须显式提供 --{name.replace('_', '-')}")
        if not args.mcp_test_environment:
            raise ValueError("完整 FastMCP 仅允许独立 *_test 环境；必须显式 --mcp-test-environment")
    if args.mode in {"ablation", "compare"}:
        for name in ("database_url", "embedding_url"):
            if not getattr(args, name):
                raise ValueError(f"{args.mode} 模式必须显式提供 --{name.replace('_', '-')}")
        if args.reranker is None:
            raise ValueError("消融必须显式选择 --reranker 或 --no-reranker")


async def _async_main(args: argparse.Namespace) -> dict[str, Any]:
    _validate_args(args)
    dataset = load_dataset(args.dataset)
    mcp_rows: list[dict[str, Any]] = []
    ablation: AblationRunResult | None = None
    if args.mode in {"mcp", "compare"}:
        mcp_rows = await run_mcp_queries(
            dataset.queries,
            mcp_url=args.mcp_url,
            mcp_key=args.mcp_key,
            repeat=args.repeat,
            warmup=args.warmup,
        )
    if args.mode in {"ablation", "compare"}:
        ablation = await run_ablation_queries(
            dataset.queries,
            database_url=args.database_url,
            embedding_url=args.embedding_url,
            embedding_dimension=args.embedding_dimension,
            reranker_enabled=args.reranker,
            reranker_model=args.reranker_model,
            reranker_top_k=args.reranker_top_k,
            statement_timeout_ms=args.statement_timeout_ms,
        )

    if ablation:
        if args.schema_head and args.schema_head != ablation.schema_head:
            raise ValueError(
                f"显式 schema_head={args.schema_head} 与数据库只读结果={ablation.schema_head} 不一致"
            )
        schema_head = ablation.schema_head
        corpus_fingerprint = ablation.corpus_fingerprint
        actual_model = ablation.embedding_health.get("model")
        if actual_model != args.embedding_model:
            raise ValueError(f"显式 embedding_model 与服务 health.model 不一致: {actual_model!r}")
        embedding = {
            "provider": ablation.embedding_health.get("provider"),
            "model": actual_model,
            "dimension": ablation.embedding_health.get("dimension"),
            "url_source": "explicit_cli",
        }
        reranker_actual = ablation.reranker_actual
    else:
        schema_head = args.schema_head
        corpus_fingerprint = args.corpus_fingerprint
        embedding = {
            "provider": "caller_declared",
            "model": args.embedding_model,
            "dimension": args.embedding_dimension,
            "url_source": "remote_mcp_not_introspected",
        }
        reranker_actual = {
            "status": "not_observable_over_mcp",
            "executed": None,
            "calls": None,
            "successful_calls": None,
            "fallbacks": None,
        }
    reranker_enabled = args.reranker if args.reranker is not None else None
    fingerprint = build_fingerprint(
        commit=_git_commit(),
        schema_head=schema_head,
        dataset_sha256=dataset.sha256,
        snapshot_id=args.snapshot_id,
        corpus_fingerprint=corpus_fingerprint,
        queries=dataset.queries,
        embedding=embedding,
        reranker={
            "enabled": reranker_enabled,
            "model": args.reranker_model,
            "top_k": args.reranker_top_k,
            "source": "caller_declared",
        },
        reranker_actual=reranker_actual,
    )
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "dataset_kind": args.dataset_kind,
        "baseline_status": (
            "synthetic_validation_only_not_real_baseline"
            if args.dataset_kind == "synthetic"
            else "executed_real_dataset"
        ),
        "mode": args.mode,
        "fingerprint": fingerprint,
        "read_only": {
            "mcp": "explicit HTTP only; independent *_test attested by caller; no in-process app/lifespan",
            "ablation": "explicit DSN; default_transaction_read_only=on; SELECT/search only; no commit",
        },
        "performance_protocol": {
            "repeat": args.repeat,
            "warmup": args.warmup,
            "concurrency": 1,
        },
    }
    if mcp_rows:
        report["user_path"] = {
            "metrics": aggregate_metrics(mcp_rows),
            "performance": aggregate_performance(mcp_rows),
            "queries": mcp_rows,
        }
    if ablation:
        report["ablation"] = _variant_report(ablation.rows)
    if args.mode == "compare":
        report["consistency"] = _consistency(mcp_rows, ablation.rows if ablation else [])
    if args.baseline_report:
        if _tool_error_count(report):
            report["performance_comparison"] = {
                "status": "skipped_tool_errors",
                "reason": "测量存在工具错误，性能基线比较不适用",
            }
        else:
            baseline = json.loads(Path(args.baseline_report).read_text(encoding="utf-8"))
            report["performance_comparison"] = compare_performance_reports(
                baseline,
                report,
                max_p95_regression_ms=args.max_p95_regression_ms,
                max_p95_regression_ratio=args.max_p95_regression_ratio,
            )
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mcp", "ablation", "compare"), required=True)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--dataset-kind", choices=("synthetic", "real"), default="synthetic")
    parser.add_argument("--output", required=True)
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--schema-head")
    parser.add_argument("--corpus-fingerprint")
    parser.add_argument("--mcp-url")
    parser.add_argument("--mcp-key")
    parser.add_argument("--mcp-test-environment", action="store_true")
    parser.add_argument("--database-url")
    parser.add_argument("--embedding-url")
    parser.add_argument("--embedding-model", required=True)
    parser.add_argument("--embedding-dimension", type=int, default=1024)
    parser.add_argument("--reranker-model", required=True)
    parser.add_argument("--reranker", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--reranker-top-k", type=int, default=DEFAULT_RERANK_TOP_K)
    parser.add_argument("--statement-timeout-ms", type=int, default=30_000)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--warmup", type=int, default=0)
    parser.add_argument("--baseline-report")
    parser.add_argument("--max-p95-regression-ms", type=float)
    parser.add_argument("--max-p95-regression-ratio", type=float)
    return parser


def _tool_error_count(report: Mapping[str, Any]) -> int:
    """统计真实用户路径中的失败测量；ablation-only 报告没有工具错误。"""
    user_path = report.get("user_path") or {}
    rows = user_path.get("queries") or []
    return sum(row.get("result_status", "success") != "success" for row in rows)


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    output = Path(args.output).resolve()
    docs_plan = (REPO_ROOT / "docs" / "plan").resolve()
    if not output.is_relative_to(docs_plan):
        parser.error("--output 必须位于 docs/plan，防止真实业务标题/ID 写入可跟踪文件")
    if args.baseline_report:
        baseline_path = Path(args.baseline_report).resolve()
        if not baseline_path.is_relative_to(docs_plan):
            parser.error("--baseline-report 必须位于 docs/plan，防止读取可跟踪业务报告")
        args.baseline_report = str(baseline_path)
    try:
        report = asyncio.run(_async_main(args))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - CLI 统一非零退出，不输出配置/Key
        parser.exit(1, f"retrieval benchmark failed: {type(exc).__name__}: {exc}\n")
    tool_errors = _tool_error_count(report)
    if tool_errors:
        parser.exit(4, f"retrieval benchmark tool errors={tool_errors}; see {output}\n")
    if report.get("consistency", {}).get("status") == "fail":
        parser.exit(2, f"retrieval benchmark consistency failed; see {output}\n")
    if report.get("performance_comparison", {}).get("status") == "fail":
        parser.exit(3, f"retrieval benchmark performance regression; see {output}\n")
    print(str(output))


if __name__ == "__main__":
    main()
