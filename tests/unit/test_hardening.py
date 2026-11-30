"""整改加固回归测试：认证限流、错误文案、schema 枚举、边属性校验。"""

import uuid

import pytest

from mem_lake.approval.validation import PayloadValidationError, _validate_item_payload
from mem_lake.errors import UserInputError
from mem_lake.gateway.middleware import AccessKeyAuthMiddleware
from mem_lake.gateway.tools._shared import (
    NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS,
    is_vector_degraded,
    to_tool_error,
)
from mem_lake.knowledge.schema import (
    SchemaValidationError,
    validate_edge_properties,
    validate_node,
)
from mem_lake.search.fusion import _unwrap_engine_result


@pytest.mark.asyncio
async def test_auth_middleware_success_does_not_consume_failure_budget(monkeypatch):
    """连续成功认证不得触发失败限流（反向代理共享 IP 场景的关键回归）。"""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from fastmcp.exceptions import McpError

    from mem_lake.gateway import middleware as mwmod

    monkeypatch.setattr(
        mwmod, "get_settings", lambda: SimpleNamespace(MCP_AUTH_RATE_LIMIT_QPS=2)
    )
    request = SimpleNamespace(
        client=SimpleNamespace(host="1.2.3.4"), scope={}
    )
    monkeypatch.setattr(mwmod, "get_http_request", lambda: request)
    monkeypatch.setattr(
        mwmod, "get_http_headers", lambda **_kwargs: {"authorization": "Bearer k"}
    )
    monkeypatch.setattr(
        mwmod, "extract_access_key_from_headers", lambda _headers: "k"
    )
    monkeypatch.setattr(mwmod, "validate_protocol_version", lambda *_a, **_k: None)

    @asynccontextmanager
    async def fake_session():
        yield None

    monkeypatch.setattr(mwmod, "AsyncSessionLocal", fake_session)

    async def ok_auth(_session, _key):
        return {
            "key_id": uuid.uuid4(),
            "role": "admin",
            "lax_mode": False,
            "scope": {"systems": [], "projects": []},
        }

    monkeypatch.setattr(mwmod, "authenticate_access_key", ok_auth)

    async def call_next(_context):
        return "ok"

    ctx = SimpleNamespace(
        message=SimpleNamespace(method="tools/list", _meta=None)
    )
    mw = mwmod.AccessKeyAuthMiddleware()
    for _ in range(5):
        assert await mw.on_request(ctx, call_next) == "ok"
    assert mw._is_auth_blocked("1.2.3.4") is False

    async def bad_auth(_session, _key):
        return None

    monkeypatch.setattr(mwmod, "authenticate_access_key", bad_auth)
    for _ in range(2):
        assert await mw.on_request(ctx, call_next) == "ok"
    assert mw._is_auth_blocked("1.2.3.4") is True
    with pytest.raises(McpError, match="认证失败请求过于频繁"):
        await mw.on_request(ctx, call_next)


def test_auth_limiter_tracks_failures_only():
    """认证限流只记录失败尝试；成功认证路径不计数（否则会误伤正常流量）。"""
    mw = AccessKeyAuthMiddleware()
    for _ in range(mw._auth_qps):
        assert mw._is_auth_blocked("127.0.0.1") is False
        mw._record_auth_failure("127.0.0.1")
    assert mw._is_auth_blocked("127.0.0.1") is True
    # 其他来源 IP 不受影响
    assert mw._is_auth_blocked("10.0.0.2") is False


def test_to_tool_error_preserves_user_input_error_message():
    err = to_tool_error(UserInputError("project_id 与 system_id 至少提供一个"))
    assert "project_id 与 system_id 至少提供一个" in str(err)


def test_to_tool_error_hides_unexpected_value_error():
    err = to_tool_error(ValueError("postgresql://user:secret@db/internal"))
    assert "secret" not in str(err)
    assert "ValueError" in str(err)


def test_vector_degraded_only_when_vector_or_embed_failed():
    assert is_vector_degraded({"vector": "RuntimeError"}) is True
    assert is_vector_degraded({"embed": "RuntimeError"}) is True
    assert is_vector_degraded({"graph": "RuntimeError"}) is False
    assert is_vector_degraded({"fulltext_tsquery": "RuntimeError"}) is False
    assert is_vector_degraded({}) is False
    assert is_vector_degraded(None) is False


def test_validate_runtime_rejects_malformed_database_url():
    from mem_lake.config import Settings

    settings = Settings(DATABASE_URL="not a valid url")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        settings.validate_runtime()


@pytest.mark.asyncio
async def test_check_embedding_dimension_translates_missing_table():
    from sqlalchemy.exc import SQLAlchemyError

    from mem_lake.db.init import check_embedding_dimension

    class _Session:
        async def execute(self, *_args, **_kwargs):
            raise SQLAlchemyError('relation "node_embedding" does not exist')

    with pytest.raises(RuntimeError, match="node_embedding"):
        await check_embedding_dimension(_Session(), 1024)


def test_engine_degraded_reason_does_not_leak_exception_message():
    degraded: dict[str, str] = {}
    result = _unwrap_engine_result(
        ValueError("postgresql://user:secret@db/internal"), "vector", degraded
    )
    assert result == []
    assert degraded == {"vector": "ValueError"}
    assert "secret" not in str(degraded)


def test_requirement_priority_enum_rejected():
    with pytest.raises(SchemaValidationError, match="priority"):
        validate_node("Requirement", {"priority": "high", "module": "auth"})


def test_code_snippet_type_enum_rejected():
    with pytest.raises(SchemaValidationError, match="type"):
        validate_node(
            "CodeSnippet",
            {
                "name": "X",
                "type": "service",
                "responsibility": "r",
                "file_path": "x.py",
            },
        )


def test_edge_property_key_rejected():
    with pytest.raises(SchemaValidationError, match="from_id"):
        validate_edge_properties({"from_id": "x"})


def test_edge_self_loop_rejected():
    node_id = str(uuid.uuid4())
    item = {
        "item_type": "edge",
        "action": "create",
        "entity_type": "relates_to",
        "payload": {"from_ref": node_id, "to_ref": node_id, "properties": {}},
    }
    with pytest.raises(PayloadValidationError, match="自环"):
        _validate_item_payload(item, 0)


def test_middleware_order_puts_audit_outside_rbac():
    from mem_lake.gateway.server import create_mcp_server

    names = [type(x).__name__ for x in create_mcp_server().middleware]
    assert names[:3] == [
        "AccessKeyAuthMiddleware",
        "RateLimitMiddleware",
        "AuditLogMiddleware",
    ]
    assert names.index("AuditLogMiddleware") < names.index("RBACMiddleware")


def test_create_key_annotations_are_not_idempotent():
    assert NON_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS.idempotent_hint is False
