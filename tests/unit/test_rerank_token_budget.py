"""Rerank query token 预算：边界、422 错误码、客户端分类、fusion 降级与审计。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import httpx
import pytest
from prometheus_client import REGISTRY

from deploy.rerank_tokens import (
    QUERY_TOKEN_BUDGET_EXCEEDED,
    RerankTokenBudgetError,
    map_rerank_input_error,
    truncate_rerank_pair,
)
from mem_lake.embedding.client import EmbeddingClient, EmbeddingInputError
from mem_lake.observability.search_timing import (
    SearchTiming,
    record_search_audit,
    search_audit_scope,
    search_timing_scope,
)
from mem_lake.search.fusion import SearchResult, _apply_rerank


class _CharacterTokenizer:
    def encode(self, text, *, add_special_tokens=False):
        assert add_special_tokens is False
        return list(text)

    def decode(self, token_ids, *, skip_special_tokens=False):
        assert skip_special_tokens is False
        return "".join(token_ids)

    def num_special_tokens_to_add(self, *, pair):
        assert pair is True
        return 2


def _result(title: str) -> SearchResult:
    return SearchResult(
        node_id=uuid.uuid4(),
        title=title,
        content=title,
        node_type="Requirement",
        score=0.9,
        source="fused",
        properties={},
        tags=[],
    )


def _metric_value() -> float:
    return REGISTRY.get_sample_value("memlake_rerank_fallback_total") or 0.0


@pytest.fixture
def rerank_enabled(monkeypatch):
    monkeypatch.setattr(
        "mem_lake.search.fusion.get_settings",
        lambda: SimpleNamespace(
            ENABLE_RERANK=True,
            RERANK_MODEL_PATH="/models/rerank",
            RERANK_TOP_K=8,
        ),
    )


async def _client_with_handler(handler) -> EmbeddingClient:
    client = EmbeddingClient(base_url="http://test", dimension=1024)
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(handler)
    )
    return client


def test_rerank_input_error_maps_budget_to_422_code():
    """服务端错误映射：预算错误 → HTTP 422 + 稳定内部错误码。"""
    status_code, detail = map_rerank_input_error(
        RerankTokenBudgetError("query 超出预算")
    )

    assert status_code == 422
    assert detail == {
        "code": QUERY_TOKEN_BUDGET_EXCEEDED,
        "message": "query 超出预算",
    }


def test_rerank_input_error_keeps_other_value_errors_422():
    """其他输入契约错误仍是 422，但不伪装成预算错误。"""
    assert map_rerank_input_error(ValueError("max_length 必须 >= 2")) == (
        422,
        "max_length 必须 >= 2",
    )


def test_rerank_input_error_does_not_swallow_system_errors():
    """真实系统异常不映射为 422，仍由上层保留诊断。"""
    assert map_rerank_input_error(RuntimeError("predict failed")) is None


async def test_query_budget_end_to_end_degrades_to_rrf_and_audits(rerank_enabled):
    """预算耗尽 → 422 错误码 → 客户端输入错误 → RRF 原序 + 审计 degraded。"""
    query = "q" * 510
    with pytest.raises(RerankTokenBudgetError) as excinfo:
        truncate_rerank_pair(
            _CharacterTokenizer(), query, "正文", max_length=512
        )
    status_code, detail = map_rerank_input_error(excinfo.value)
    assert status_code == 422

    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "has_rerank": True})
        assert request.url.path == "/rerank"
        return httpx.Response(422, json={"detail": detail})

    client = await _client_with_handler(handler)
    results = [_result("A"), _result("B"), _result("C")]
    timing = SearchTiming()
    before = _metric_value()
    try:
        with search_timing_scope(timing):
            output = await _apply_rerank(results, client, top_n=3, query=query)
    finally:
        await client.close()

    assert [item.node_id for item in output] == [item.node_id for item in results]
    assert timing.rerank_status == QUERY_TOKEN_BUDGET_EXCEEDED
    assert requests == ["/health", "/rerank"]
    assert _metric_value() - before == 1.0

    with search_audit_scope("search_similar_requirements") as telemetry:
        assert telemetry is not None
        record_search_audit(
            {
                "timing_ms": {"hybrid_total": 10.0, "rerank_stage": 1.0},
                "rerank_status": timing.rerank_status,
            },
            candidates_total=3,
            returned=3,
            degraded=False,
        )
        audit_detail = telemetry.finish(20.0)

    assert audit_detail["degraded"] is True
    assert audit_detail["rerank_status"] == QUERY_TOKEN_BUDGET_EXCEEDED
    assert audit_detail["search_timing_ms"]["rerank_stage"] == 1.0


async def test_ordinary_5xx_stays_plain_fallback(rerank_enabled):
    """普通 5xx 仍是普通 fallback，不伪装成 query 预算错误。"""
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "has_rerank": True})
        assert request.url.path == "/rerank"
        return httpx.Response(500, json={"detail": "synthetic server failure"})

    client = await _client_with_handler(handler)
    results = [_result("A"), _result("B")]
    timing = SearchTiming()
    before = _metric_value()
    try:
        with search_timing_scope(timing):
            output = await _apply_rerank(results, client, top_n=2, query="q")
    finally:
        await client.close()

    assert [item.node_id for item in output] == [item.node_id for item in results]
    assert timing.rerank_status == "fallback"
    assert requests == ["/health", "/rerank"]
    assert _metric_value() - before == 1.0


async def test_network_error_stays_plain_fallback(rerank_enabled):
    """网络错误仍是普通 fallback，不误判为 query 预算错误。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "has_rerank": True})
        raise httpx.ConnectError("synthetic network failure")

    client = await _client_with_handler(handler)
    results = [_result("A"), _result("B")]
    timing = SearchTiming()
    before = _metric_value()
    try:
        with search_timing_scope(timing):
            output = await _apply_rerank(results, client, top_n=2, query="q")
    finally:
        await client.close()

    assert [item.node_id for item in output] == [item.node_id for item in results]
    assert timing.rerank_status == "fallback"
    assert _metric_value() - before == 1.0


async def test_rerank_client_rejects_budget_422_without_retry():
    """客户端识别预算 422，抛输入错误且不重试。"""
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(
            422,
            json={
                "detail": {
                    "code": QUERY_TOKEN_BUDGET_EXCEEDED,
                    "message": "query 超出预算",
                }
            },
        )

    client = await _client_with_handler(handler)
    try:
        with pytest.raises(EmbeddingInputError) as excinfo:
            await client.rerank("q" * 510, ["doc"])
    finally:
        await client.close()

    assert excinfo.value.error_code == QUERY_TOKEN_BUDGET_EXCEEDED
    assert excinfo.value.retryable is False
    assert requests == ["/rerank"]
