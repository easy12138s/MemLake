"""基于 audit_log 的检索性能时间窗口查询。

Prometheus Histogram 继续服务实时指标；本模块用逐次审计记录计算真实的当前/
前序窗口分位数。所有查询只读，窗口范围统一为 [start, end)。
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mem_lake.observability.search_timing import OBSERVED_SEARCH_TOOLS


@dataclass(frozen=True)
class PerformanceWindow:
    """控制台窗口及趋势时间桶。"""

    name: str
    seconds: int
    bucket_seconds: int


WINDOWS = {
    "1h": PerformanceWindow("1h", 3600, 300),
    "6h": PerformanceWindow("6h", 21600, 1800),
    "24h": PerformanceWindow("24h", 86400, 3600),
}

_PHASES = (
    "hybrid_total",
    "recall",
    "embed",
    "vector",
    "fulltext",
    "fulltext_explain",
    "exact",
    "graph",
    "fuse",
    "rerank_stage",
    "rerank",
    "orchestration",
)

# 仅来自服务端固定白名单，不接受请求输入。
_TOOL_SQL = ", ".join(f"'{name}'" for name in sorted(OBSERVED_SEARCH_TOOLS))
_SCOPED_CTE = f"""
WITH scoped AS (
    SELECT
        id,
        actor,
        created_at,
        detail,
        CASE
            WHEN jsonb_typeof(detail->'duration_ms') = 'number'
            THEN (detail->>'duration_ms')::double precision
        END AS duration_ms
    FROM audit_log
    WHERE action = 'tool_call'
      AND detail->>'tool_name' IN ({_TOOL_SQL})
      AND created_at >= :start
      AND created_at < :end
)
"""
_STATS_SQL = """
    count(duration_ms) AS sample_count,
    count(*) FILTER (
        WHERE duration_ms IS NOT NULL AND detail->>'result_status' = 'success'
    ) AS success_count,
    count(*) FILTER (
        WHERE duration_ms IS NOT NULL AND detail->>'result_status' = 'error'
    ) AS error_count,
    count(*) FILTER (
        WHERE duration_ms IS NOT NULL AND detail->>'degraded' = 'true'
    ) AS degraded_count,
    avg(duration_ms) AS mean_ms,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95_ms,
    percentile_cont(0.99) WITHIN GROUP (ORDER BY duration_ms) AS p99_ms,
    max(duration_ms) AS max_ms
"""
_PHASE_VALUES_SQL = ",\n".join(f"        ('{phase}', detail #> '{{search_timing_ms,{phase}}}')" for phase in _PHASES)


def _number(value: Any) -> float | None:
    return round(float(value), 3) if value is not None else None


def _empty_summary() -> dict[str, Any]:
    return {
        "sample_count": 0,
        "success_count": 0,
        "error_count": 0,
        "degraded_count": 0,
        "mean_ms": None,
        "p50_ms": None,
        "p95_ms": None,
        "p99_ms": None,
        "max_ms": None,
    }


def _summary(row: Any) -> dict[str, Any]:
    result = _empty_summary()
    for key in ("sample_count", "success_count", "error_count", "degraded_count"):
        result[key] = int(row[key] or 0)
    for key in ("mean_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms"):
        result[key] = _number(row[key])
    return result


def _empty_phase() -> dict[str, Any]:
    return {"sample_count": 0, "p50_ms": None, "p95_ms": None}


async def _overall(session: AsyncSession, *, start: datetime, end: datetime) -> dict[str, Any]:
    result = await session.execute(
        text(_SCOPED_CTE + "SELECT " + _STATS_SQL + " FROM scoped"),
        {"start": start, "end": end},
    )
    return _summary(result.mappings().one())


async def _by_tool(session: AsyncSession, *, start: datetime, end: datetime) -> dict[str, dict[str, Any]]:
    result = await session.execute(
        text(
            _SCOPED_CTE
            + "SELECT detail->>'tool_name' AS tool_name, "
            + _STATS_SQL
            + " FROM scoped GROUP BY detail->>'tool_name' ORDER BY tool_name"
        ),
        {"start": start, "end": end},
    )
    return {row["tool_name"]: _summary(row) for row in result.mappings()}


async def _phases(session: AsyncSession, *, start: datetime, end: datetime) -> dict[str, dict[str, Any]]:
    sql = (
        _SCOPED_CTE
        + """
SELECT
    phase,
    count(value) AS sample_count,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY value)
        FILTER (WHERE value IS NOT NULL) AS p50_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY value)
        FILTER (WHERE value IS NOT NULL) AS p95_ms
FROM scoped
CROSS JOIN LATERAL (VALUES
"""
        + _PHASE_VALUES_SQL
        + """
) AS phase_values(phase, raw_value)
CROSS JOIN LATERAL (
    SELECT
        CASE
            WHEN jsonb_typeof(raw_value) = 'number'
            THEN (raw_value #>> '{}')::double precision
        END AS value
) AS parsed
GROUP BY phase
"""
    )
    result = await session.execute(text(sql), {"start": start, "end": end})
    phases = {phase: _empty_phase() for phase in _PHASES}
    for row in result.mappings():
        phases[row["phase"]] = {
            "sample_count": int(row["sample_count"] or 0),
            "p50_ms": _number(row["p50_ms"]),
            "p95_ms": _number(row["p95_ms"]),
        }
    return phases


async def _series(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    bucket_seconds: int,
) -> list[dict[str, Any]]:
    result = await session.execute(
        text(
            _SCOPED_CTE
            + """
SELECT
    date_bin(
        make_interval(secs => :bucket_seconds),
        created_at,
        TIMESTAMP '2000-01-01'
    ) AS bucket_start,
    count(duration_ms) AS sample_count,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95_ms
FROM scoped
WHERE duration_ms IS NOT NULL
GROUP BY bucket_start
ORDER BY bucket_start
"""
        ),
        {"start": start, "end": end, "bucket_seconds": bucket_seconds},
    )
    return [
        {
            "bucket_start": row["bucket_start"].isoformat(),
            "sample_count": int(row["sample_count"] or 0),
            "p50_ms": _number(row["p50_ms"]),
            "p95_ms": _number(row["p95_ms"]),
        }
        for row in result.mappings()
    ]


def _slow_call(row: Any) -> dict[str, Any]:
    detail = row["detail"] or {}
    timing = detail.get("search_timing_ms")
    return {
        "request_id": detail.get("request_id"),
        "created_at": row["created_at"].isoformat(),
        "actor": row["actor"],
        "tool_name": detail.get("tool_name"),
        "result_status": detail.get("result_status"),
        "duration_ms": _number(row["duration_ms"]),
        "search_timing_ms": timing if isinstance(timing, dict) else None,
        "candidates_total": detail.get("candidates_total"),
        "returned": detail.get("returned"),
        "degraded": detail.get("degraded"),
        "rerank_status": detail.get("rerank_status"),
    }


async def _slow_calls(
    session: AsyncSession, *, start: datetime, end: datetime, slow_limit: int
) -> list[dict[str, Any]]:
    result = await session.execute(
        text(
            _SCOPED_CTE
            + """
SELECT id, actor, created_at, detail, duration_ms
FROM scoped
WHERE duration_ms IS NOT NULL
ORDER BY duration_ms DESC, created_at DESC, id DESC
LIMIT :slow_limit
"""
        ),
        {"start": start, "end": end, "slow_limit": slow_limit},
    )
    return [_slow_call(row) for row in result.mappings()]


async def get_search_performance(
    session: AsyncSession,
    *,
    window: str,
    now: datetime | None = None,
    slow_limit: int = 20,
) -> dict[str, Any]:
    """返回当前/前序窗口统计、阶段拆解、时间桶趋势和慢调用。"""
    if window not in WINDOWS:
        raise ValueError(f"非法 window: {window!r}；合法值: {sorted(WINDOWS)}")
    if type(slow_limit) is not int or not 1 <= slow_limit <= 50:
        raise ValueError("slow_limit 必须是 1..50 的整数")
    spec = WINDOWS[window]
    end = now or datetime.now(UTC).replace(tzinfo=None)
    if end.tzinfo is not None:
        end = end.astimezone(UTC).replace(tzinfo=None)
    start = end - timedelta(seconds=spec.seconds)
    previous_start = start - timedelta(seconds=spec.seconds)
    bounds = {"start": start, "end": end}

    current_overall = await _overall(session, **bounds)
    previous_overall = await _overall(session, start=previous_start, end=start)
    by_tool = await _by_tool(session, **bounds)
    phases = await _phases(session, **bounds)
    series = await _series(session, **bounds, bucket_seconds=spec.bucket_seconds)
    slow_calls = await _slow_calls(session, **bounds, slow_limit=slow_limit)
    return {
        "window": window,
        "current": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "overall": current_overall,
            "by_tool": by_tool,
            "phases": phases,
            "series": series,
        },
        "previous": {
            "start": previous_start.isoformat(),
            "end": start.isoformat(),
            "overall": previous_overall,
        },
        "slow_calls": slow_calls,
    }
