"""检索遥测进入既有工具审计：一次写入、并发隔离、异常保留与隐私边界。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from mem_lake.embedding.client import QUERY_TOKEN_BUDGET_EXCEEDED
from mem_lake.gateway.middleware import AuditLogMiddleware
from mem_lake.observability.search_timing import (
    SearchAuditTelemetry,
    record_search_audit,
)


class _FakeSession:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


class _FakeSessionFactory:
    def __init__(self, session):
        self._session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *_args):
        return None


@pytest.fixture
def audit_dependencies(monkeypatch):
    """替换外部 DB 写入，保留真实 middleware/collector 行为。"""
    writes = []
    session = _FakeSession()

    async def fake_write(_session, **kwargs):
        writes.append(kwargs)

    monkeypatch.setattr("mem_lake.audit.service.write_audit_log", fake_write)
    monkeypatch.setattr(
        "mem_lake.gateway.middleware.AsyncSessionLocal", _FakeSessionFactory(session)
    )
    monkeypatch.setattr(
        "mem_lake.gateway.middleware.get_access_token",
        lambda: SimpleNamespace(claims={"key_id": "actor-test"}),
    )
    return writes, session


def _context(tool_name="search_code_snippets"):
    return SimpleNamespace(message=SimpleNamespace(name=tool_name, arguments={}))


def _hybrid_result(vector_ms):
    return {
        "query": "sensitive query",
        "ranking": [{"node_id": "must-not-leak"}],
        "timing_ms": {
            "hybrid_total": 40.0,
            "recall": 30.0,
            "vector": vector_ms,
            "exact": None,
        },
        "rerank_status": "executed",
    }


async def test_search_audit_reuses_single_write_and_excludes_query(audit_dependencies, monkeypatch):
    """只复用原审计 INSERT；保留遥测但不接收 query/ranking/node_id。"""
    writes, session = audit_dependencies
    clock = iter([100.0, 100.1, 100.2, 100.3])
    monkeypatch.setattr(
        "mem_lake.gateway.middleware.time.perf_counter", lambda: next(clock, 100.3)
    )

    async def call_next(_context):
        record_search_audit(
            _hybrid_result(10.0), candidates_total=3, returned=2, degraded=False
        )
        return {"ok": True}

    result = await AuditLogMiddleware().on_call_tool(_context(), call_next)

    assert result == {"ok": True}
    assert len(writes) == 1
    assert session.commits == 1
    detail = writes[0]["detail"]
    assert detail["search_timing_ms"]["vector"] == 10.0
    assert detail["search_timing_ms"]["exact"] is None
    assert detail["search_timing_ms"]["orchestration"] == pytest.approx(60.0, abs=0.01)
    assert detail["candidates_total"] == 3
    assert detail["returned"] == 2
    assert detail["degraded"] is False
    assert detail["rerank_status"] == "executed"
    assert detail["request_id"]
    serialized = json.dumps(detail)
    assert "sensitive query" not in serialized
    assert "must-not-leak" not in serialized
    assert "ranking" not in detail


async def test_parallel_audit_scopes_do_not_mix_timings(audit_dependencies):
    """两个并发 MCP 调用分别写 10/20ms，不得共享 collector。"""
    writes, _ = audit_dependencies

    async def invoke(vector_ms):
        async def call_next(_context):
            await asyncio.sleep(0)
            record_search_audit(
                _hybrid_result(vector_ms),
                candidates_total=1,
                returned=1,
                degraded=False,
            )
            await asyncio.sleep(0)
            return vector_ms

        return await AuditLogMiddleware().on_call_tool(_context(), call_next)

    assert await asyncio.gather(invoke(10.0), invoke(20.0)) == [10.0, 20.0]
    assert len(writes) == 2
    assert {write["detail"]["search_timing_ms"]["vector"] for write in writes} == {10.0, 20.0}


async def test_non_search_tool_has_no_search_timing(audit_dependencies):
    """白名单外工具即使调用 record 也 no-op，不写检索字段。"""
    writes, _ = audit_dependencies

    async def call_next(_context):
        record_search_audit(_hybrid_result(10.0), candidates_total=1, returned=1, degraded=False)
        return "ok"

    await AuditLogMiddleware().on_call_tool(_context("publish_requirement"), call_next)

    assert "search_timing_ms" not in writes[0]["detail"]


async def test_query_token_budget_audit_marks_degraded(audit_dependencies):
    """Query token 预算降级进入既有审计：degraded=true 且原因明确。"""
    writes, _ = audit_dependencies
    result = _hybrid_result(10.0)
    result["rerank_status"] = QUERY_TOKEN_BUDGET_EXCEEDED

    async def call_next(_context):
        record_search_audit(
            result, candidates_total=3, returned=2, degraded=False
        )
        return "ok"

    await AuditLogMiddleware().on_call_tool(_context(), call_next)

    detail = writes[0]["detail"]
    assert detail["degraded"] is True
    assert detail["rerank_status"] == QUERY_TOKEN_BUDGET_EXCEEDED
    assert detail["search_timing_ms"]["vector"] == 10.0


async def test_failure_before_record_has_no_empty_timing(audit_dependencies):
    """业务校验在检索前失败时，不伪造全 null 的阶段对象。"""
    writes, _ = audit_dependencies

    async def call_next(_context):
        raise ValueError("validation failed")

    with pytest.raises(ValueError, match="validation failed"):
        await AuditLogMiddleware().on_call_tool(_context(), call_next)

    detail = writes[0]["detail"]
    assert detail["result_status"] == "error"
    assert "search_timing_ms" not in detail


async def test_failure_after_record_preserves_actual_timing(audit_dependencies):
    """后处理失败仍保留已发生检索计时，同时标记工具 error。"""
    writes, _ = audit_dependencies

    async def call_next(_context):
        record_search_audit(_hybrid_result(20.0), candidates_total=2, returned=1, degraded=True)
        raise RuntimeError("postprocess failed")

    with pytest.raises(RuntimeError, match="postprocess failed"):
        await AuditLogMiddleware().on_call_tool(_context(), call_next)

    detail = writes[0]["detail"]
    assert detail["result_status"] == "error"
    assert detail["search_timing_ms"]["vector"] == 20.0
    assert detail["degraded"] is True


def test_finish_without_hybrid_total_has_no_orchestration():
    """没有 hybrid 记录时不产生伪造的编排耗时或其他检索字段。"""
    assert SearchAuditTelemetry().finish(10.0) == {}
