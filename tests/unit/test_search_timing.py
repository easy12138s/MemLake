"""检索内部计时：毫秒/空值语义、Prometheus 上报与 ContextVar 隔离。"""

import asyncio

import pytest
from prometheus_client import REGISTRY

from mem_lake.observability.search_timing import (
    SearchTiming,
    current_search_timing,
    search_timing_scope,
)


def test_search_timing_records_ms_and_skipped_null():
    """计时不丢精度、未执行为 null，并保持既有 phase 指标上报。"""
    timing = SearchTiming()

    def _count() -> float:
        return (
            REGISTRY.get_sample_value(
                "memlake_search_phase_duration_seconds_count", {"phase": "fuse"}
            )
            or 0.0
        )

    before = _count()
    timing.observe("fuse", 0.0125)
    timing.skip("exact")

    assert timing.phases_ms["fuse"] == 12.5
    assert timing.phases_ms["exact"] is None
    assert _count() == before + 1


async def test_timing_scopes_isolate_parallel_searches():
    """两个并发检索各自看到自身 timing，任务结束后上下文为空。"""

    async def _run(seconds: float) -> SearchTiming:
        timing = SearchTiming()
        with search_timing_scope(timing):
            assert current_search_timing() is timing
            await asyncio.sleep(0)
            timing.observe("vector", seconds)
            await asyncio.sleep(0)
        return timing

    first, second = await asyncio.gather(_run(0.010), _run(0.020))

    assert first.phases_ms["vector"] == 10.0
    assert second.phases_ms["vector"] == 20.0
    assert current_search_timing() is None


def test_timing_scope_resets_after_exception():
    """异常退出也必须 reset，避免后续请求继承半成品计时。"""
    timing = SearchTiming()

    with pytest.raises(RuntimeError, match="synthetic failure"):
        with search_timing_scope(timing):
            assert current_search_timing() is timing
            raise RuntimeError("synthetic failure")

    assert current_search_timing() is None
