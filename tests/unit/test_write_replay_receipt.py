"""幂等重放回执一致性回归测试。

首次响应丢失后，重试必须返回与首次等价的关键字段（尤其 bind 的 affected），
否则调用方无法确认绑定结果。
"""

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from mem_lake.gateway.tools import write_tools


def _batch(*, status: str = "pending_review", review_comment: str | None = None,
           conflict_hint: dict | None = None, items: list | None = None,
           batch_type: str = "update_node"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        batch_type=batch_type,
        status=status,
        submitted_at=datetime.now(timezone.utc),
        submission_id=None,
        conflict_hint=conflict_hint,
        review_comment=review_comment,
        items=items or [],
    )


def test_infer_replay_decision_auto_approved():
    batch = _batch(
        status="approved",
        review_comment="auto_approved: no conflict detected",
    )
    assert write_tools._infer_replay_decision(batch) == "auto_approved"


def test_infer_replay_decision_needs_human_review():
    batch = _batch(
        status="pending_review",
        conflict_hint={"has_conflict": True},
    )
    assert write_tools._infer_replay_decision(batch) == "needs_human_review"


def test_infer_replay_decision_none_for_plain_pending():
    assert write_tools._infer_replay_decision(_batch()) is None


@pytest.mark.asyncio
async def test_affected_from_batch_rebuilds_bind_receipt():
    node_id = uuid.uuid4()
    project_id = uuid.uuid4()
    item = SimpleNamespace(
        item_type="node",
        action="update",
        payload={"node_id": str(node_id), "project_id": str(project_id)},
    )
    batch = _batch(items=[item])

    class _Result:
        def all(self):
            return [(node_id, "Requirement", "需求标题")]

    class _Session:
        async def execute(self, *_args, **_kwargs):
            return _Result()

    affected = await write_tools._affected_from_batch(_Session(), batch)
    assert affected == [
        {
            "node_id": str(node_id),
            "node_type": "Requirement",
            "title": "需求标题",
            "project_id": str(project_id),
        }
    ]


@pytest.mark.asyncio
async def test_replay_bind_returns_affected(monkeypatch):
    node_id = uuid.uuid4()
    project_id = uuid.uuid4()
    item = SimpleNamespace(
        item_type="node",
        action="update",
        payload={"node_id": str(node_id), "project_id": str(project_id)},
    )
    batch = _batch(items=[item], batch_type="bind_requirement")
    expected_affected = [
        {
            "node_id": str(node_id),
            "node_type": "Requirement",
            "title": "需求标题",
            "project_id": str(project_id),
        }
    ]

    @asynccontextmanager
    async def _session():
        yield object()

    async def _find(_session, **_kwargs):
        return SimpleNamespace(id=batch.id)

    async def _detail(_session, _batch_id):
        return batch

    async def _affected(_session, _batch):
        return expected_affected

    monkeypatch.setattr(write_tools, "readonly_session", _session)
    monkeypatch.setattr(write_tools, "_find_by_idempotency_key", _find)
    monkeypatch.setattr(write_tools, "get_batch_detail", _detail)
    monkeypatch.setattr(write_tools, "_affected_from_batch", _affected)
    monkeypatch.setattr(write_tools, "get_current_lax_mode", lambda: False)
    monkeypatch.setattr(
        write_tools, "resolve_write_mode", lambda **_kwargs: "strict", raising=False
    )

    out = await write_tools._replay_batch_by_operation_id(
        operation_id="op-1",
        batch_type="bind_requirement",
        key_id="ak_pm",
    )
    assert out is not None
    assert out.affected == expected_affected
    assert out.batch_id == batch.id
