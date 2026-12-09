"""检索性能控制台：真实 PostgreSQL 时间窗口、分位数、慢调用与兼容性。"""

import json
import uuid
from datetime import datetime

import pytest

from mem_lake.audit.models import AuditLog
from mem_lake.visual.search_performance import get_search_performance

NOW = datetime(2030, 1, 2, 0, 0, 0)


async def _add_log(
    db_session,
    *,
    actor: str,
    tool_name: str,
    created_at: datetime,
    duration_ms,
    result_status: str = "success",
    timing: dict | None = None,
    degraded: bool | None = None,
    request_id: str | None = None,
    include_sensitive_payload: bool = False,
):
    detail = {
        "tool_name": tool_name,
        "duration_ms": duration_ms,
        "result_status": result_status,
        "request_id": request_id or uuid.uuid4().hex[:12],
    }
    if timing is not None:
        detail["search_timing_ms"] = timing
    if degraded is not None:
        detail["degraded"] = degraded
    if include_sensitive_payload:
        detail.update(
            query="sensitive query",
            title="secret title",
            content="secret content",
            ranking=[{"node_id": "secret-node"}],
        )
    db_session.add(
        AuditLog(
            actor=actor,
            action="tool_call",
            target_type="tool",
            detail=detail,
            created_at=created_at,
        )
    )
    await db_session.flush()


async def test_window_percentiles_phases_series_and_slow_calls(db_session):
    """窗口统计来自审计样本，而非累计 Histogram；各边界和隐私字段均固定。"""
    actor_a = f"perf-a-{uuid.uuid4()}"
    actor_b = f"perf-b-{uuid.uuid4()}"
    current_rows = [
        # 旧行：只有总耗时，不得补出 vector/exact=0。
        (actor_a, "search_code_snippets", datetime(2030, 1, 1, 23, 5), 100, "success", None, False),
        # 另一 actor 同窗口样本必须计入；Exact 数值是此组唯一有效样本。
        (
            actor_b,
            "search_similar_requirements",
            datetime(2030, 1, 1, 23, 10),
            200,
            "success",
            {"vector": 20.0, "exact": 5.0},
            False,
        ),
        (
            actor_a,
            "search_code_snippets",
            datetime(2030, 1, 1, 23, 20),
            300,
            "error",
            {"vector": 30.0, "exact": None},
            True,
        ),
        (
            actor_a,
            "search_code_snippets",
            datetime(2030, 1, 1, 23, 30),
            400,
            "success",
            {"vector": 40.0, "exact": None},
            False,
        ),
    ]
    for index, (actor, tool, ts, duration, status, timing, degraded) in enumerate(current_rows):
        await _add_log(
            db_session,
            actor=actor,
            tool_name=tool,
            created_at=ts,
            duration_ms=duration,
            result_status=status,
            timing=timing,
            degraded=degraded,
            request_id=f"req-{duration}",
            include_sensitive_payload=index == 3,
        )

    # 前一等长窗口 [22:00, 23:00)。
    await _add_log(
        db_session,
        actor=actor_a,
        tool_name="search_code_snippets",
        created_at=datetime(2030, 1, 1, 22, 5),
        duration_ms=50,
    )
    await _add_log(
        db_session,
        actor=actor_a,
        tool_name="search_similar_requirements",
        created_at=datetime(2030, 1, 1, 22, 30),
        duration_ms=150,
    )
    # 非检索工具、窗口外和非法 JSON 数值不得进入任何统计。
    await _add_log(
        db_session,
        actor=actor_a,
        tool_name="publish_requirement",
        created_at=datetime(2030, 1, 1, 23, 40),
        duration_ms=999,
    )
    await _add_log(
        db_session,
        actor=actor_a,
        tool_name="search_code_snippets",
        created_at=datetime(2030, 1, 1, 21, 59),
        duration_ms=999,
    )
    await _add_log(
        db_session,
        actor=actor_a,
        tool_name="search_code_snippets",
        created_at=datetime(2030, 1, 1, 23, 45),
        duration_ms="not-a-number",
    )

    report = await get_search_performance(db_session, window="1h", now=NOW, slow_limit=2)

    assert report["window"] == "1h"
    assert report["current"]["start"] == "2030-01-01T23:00:00"
    assert report["current"]["end"] == "2030-01-02T00:00:00"
    assert report["previous"]["start"] == "2030-01-01T22:00:00"
    overall = report["current"]["overall"]
    assert overall["sample_count"] == 4
    assert overall["success_count"] == 3
    assert overall["error_count"] == 1
    assert overall["degraded_count"] == 1
    assert overall["mean_ms"] == 250.0
    assert overall["p50_ms"] == 250.0
    assert overall["p95_ms"] == 385.0
    assert overall["p99_ms"] == 397.0
    assert overall["max_ms"] == 400.0

    previous = report["previous"]["overall"]
    assert previous["sample_count"] == 2
    assert previous["p50_ms"] == 100.0
    assert previous["p95_ms"] == 145.0

    by_tool = report["current"]["by_tool"]
    assert by_tool["search_code_snippets"]["sample_count"] == 3
    assert by_tool["search_code_snippets"]["p50_ms"] == 300.0
    assert by_tool["search_code_snippets"]["p95_ms"] == 390.0
    assert by_tool["search_similar_requirements"]["p50_ms"] == 200.0

    phases = report["current"]["phases"]
    assert phases["vector"] == {"sample_count": 3, "p50_ms": 30.0, "p95_ms": 39.0}
    assert phases["exact"] == {"sample_count": 1, "p50_ms": 5.0, "p95_ms": 5.0}

    series = report["current"]["series"]
    assert [point["sample_count"] for point in series] == [1, 1, 1, 1]
    assert [point["p50_ms"] for point in series] == [100.0, 200.0, 300.0, 400.0]
    assert series[0]["bucket_start"] == "2030-01-01T23:05:00"

    slow = report["slow_calls"]
    assert [row["duration_ms"] for row in slow] == [400.0, 300.0]
    assert {row["request_id"] for row in slow} == {"req-400", "req-300"}
    expected_keys = {
        "request_id",
        "created_at",
        "actor",
        "tool_name",
        "result_status",
        "duration_ms",
        "search_timing_ms",
        "candidates_total",
        "returned",
        "degraded",
        "rerank_status",
    }
    assert all(set(row) == expected_keys for row in slow)
    serialized = json.dumps(report, ensure_ascii=False)
    assert "sensitive query" not in serialized
    assert "secret title" not in serialized
    assert "secret content" not in serialized
    assert "secret-node" not in serialized


async def test_window_boundaries_are_half_open(db_session):
    """start 包含、end 排除，当前与前序窗口在交界处不重复计数。"""
    actor = f"perf-boundary-{uuid.uuid4()}"
    await _add_log(
        db_session,
        actor=actor,
        tool_name="search_code_snippets",
        created_at=datetime(2030, 1, 1, 22, 0),
        duration_ms=50,
    )
    await _add_log(
        db_session,
        actor=actor,
        tool_name="search_code_snippets",
        created_at=datetime(2030, 1, 1, 23, 0),
        duration_ms=100,
    )
    await _add_log(db_session, actor=actor, tool_name="search_code_snippets", created_at=NOW, duration_ms=400)

    report = await get_search_performance(db_session, window="1h", now=NOW)

    assert report["current"]["overall"]["sample_count"] == 1
    assert report["current"]["overall"]["p50_ms"] == 100.0
    assert report["previous"]["overall"]["sample_count"] == 1
    assert report["previous"]["overall"]["p50_ms"] == 50.0


async def test_empty_window_returns_null_percentiles_and_zero_phase_counts(db_session):
    """无数据不是零毫秒：总数为 0，分位数为 null，慢调用和趋势为空。"""
    report = await get_search_performance(db_session, window="24h", now=datetime(2040, 1, 1))

    overall = report["current"]["overall"]
    assert overall["sample_count"] == 0
    assert overall["p50_ms"] is None
    assert overall["p95_ms"] is None
    assert report["previous"]["overall"]["sample_count"] == 0
    assert report["current"]["phases"]["vector"] == {
        "sample_count": 0,
        "p50_ms": None,
        "p95_ms": None,
    }
    assert report["current"]["by_tool"] == {}
    assert report["current"]["series"] == []
    assert report["slow_calls"] == []


@pytest.mark.parametrize("window", ["2h", "", "24H"])
async def test_invalid_window_is_rejected(window):
    with pytest.raises(ValueError, match="window"):
        await get_search_performance(object(), window=window)


@pytest.mark.parametrize("slow_limit", [0, -1, 51, True, "20"])
async def test_invalid_slow_limit_is_rejected(slow_limit):
    with pytest.raises(ValueError, match="slow_limit"):
        await get_search_performance(object(), window="1h", slow_limit=slow_limit)
