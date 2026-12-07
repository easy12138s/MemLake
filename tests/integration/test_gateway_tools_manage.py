"""manage_tools 集成测试：Access Key 与项目画像经真实 MCP 链路端到端验证。

用 FastMCP 内存客户端触发真实中间件链 + 生命周期（需 Docker PG/AGE/embedding）。
通过 monkeypatch 认证相关函数为 admin，避免依赖真实 Access Key / HTTP 头。
"""

import json
import uuid
from datetime import datetime

import pytest
from fastmcp import Client
from fastmcp.server.auth import AccessToken

from mem_lake.gateway.server import create_mcp_server


@pytest.fixture
def admin_app(monkeypatch):
    """认证为 admin 的内存 FastMCP 实例（委托 _install_identity，认证链路 patch 单源）。"""
    return _install_identity(monkeypatch, role="admin", key_id=uuid.uuid4())


def _parse(result):
    """从 CallToolResult 解析出参 dict，失败时抛错。

    列表型工具返回具名结构 {"items": [...], "total": N}，调用方按需 .get("items", ...) 取列表。
    """
    if getattr(result, "is_error", False):
        text = ""
        for item in getattr(result, "content", []) or []:
            if hasattr(item, "text"):
                text = item.text
                break
        raise AssertionError(f"工具返回错误: {text or '未知错误'}")
    sc = getattr(result, "structured_content", None)
    if isinstance(sc, dict):
        return sc
    for item in getattr(result, "content", []) or []:
        if hasattr(item, "text"):
            return json.loads(item.text)
    return {}


def _error_text(result) -> str:
    """从 CallToolResult 提取错误文案（is_error=True 时）。"""
    text = ""
    for item in getattr(result, "content", []) or []:
        if hasattr(item, "text"):
            text = item.text
            break
    return text


def _profile_payload(name: str = "AutoIDProject") -> dict:
    return {
        "title": "自动ID项目画像",
        "content": "测试描述",
        "properties": {
            "name": name,
            "description": "自动生成 project_id 测试",
            "tech_stack": ["Python"],
            "architecture": "monolith",
        },
        "tags": [],
        "work_dir": "/tmp/test-project",
    }


async def test_manage_project_profile_auto_id(admin_app):
    """create 不传 project_id → 服务端自动生成并通过 project_id 出参返回。"""
    async with Client(admin_app) as client:
        result = await client.call_tool(
            "manage_project_profile",
            {"action": "create", "profile": _profile_payload()},
        )
        data = _parse(result)
        assert "project_id" in data
        pid = uuid.UUID(data["project_id"])
        assert isinstance(pid, uuid.UUID)
        assert data["action"] == "create"
        assert data["status"] == "approved"

        # 生成的 project_id 可经 get_project_profile 查回
        prof = await client.call_tool(
            "get_project_info", {"action": "get", "project_id": str(pid), "include_profile": True}
        )
        prof_data = _parse(prof)
        assert prof_data["project"]["project_id"] == str(pid)


async def test_manage_project_profile_explicit_id_returns_same(admin_app):
    """create 传入 project_id → 出参原样返回同一 ID。"""
    pid = uuid.uuid4()
    async with Client(admin_app) as client:
        result = await client.call_tool(
            "manage_project_profile",
            {
                "action": "create",
                "project_id": str(pid),
                "profile": _profile_payload("ExplicitProject"),
            },
        )
        data = _parse(result)
        assert uuid.UUID(data["project_id"]) == pid


async def test_manage_project_profile_update_clears_stale_vectors(admin_app, db_session):
    """画像更新后、异步补向量完成前，旧语义向量不得继续参与检索。"""
    from sqlalchemy import select

    from mem_lake.knowledge.models import KnowledgeNode, NodeEmbedding

    project_id = uuid.uuid4()
    async with Client(admin_app) as client:
        await _create_profile(client, str(project_id), "StaleVec")
        node_id = (
            await db_session.execute(
                select(KnowledgeNode.id).where(
                    KnowledgeNode.project_id == project_id,
                    KnowledgeNode.type == "ProjectProfile",
                )
            )
        ).scalar_one()
        db_session.add(
            NodeEmbedding(
                node_id=node_id,
                facet="content",
                content_vector=[0.1] * 1024,
            )
        )
        await db_session.commit()

        result = await client.call_tool(
            "manage_project_profile",
            {
                "action": "update",
                "node_id": str(node_id),
                "profile": _profile_payload("StaleVecUpdated"),
            },
        )
        _parse(result)

    remaining = (
        await db_session.execute(
            select(NodeEmbedding).where(NodeEmbedding.node_id == node_id)
        )
    ).scalars().all()
    assert remaining == []


async def test_create_access_key_accepts_many_duplicate_profiles(admin_app, db_session):
    """回归：某项目有多份画像时，其他项目的授权不得被误拒。

    旧实现用 list_project_profiles(limit=N*4) 做存在性判定，而该 LIMIT 是全局的
    （created_at 倒序取前 N 行）——A 的画像占满配额时 B 会被误判为「尚未建档」。
    """
    from sqlalchemy import update as sa_update

    from mem_lake.knowledge.models import KnowledgeNode

    async with Client(admin_app) as client:
        pid_many = str(uuid.uuid4())
        pid_one = str(uuid.uuid4())
        # 先建 B 的画像，再建 A 的 8 份画像——created_at 倒序时 A 全部排在 B 前面，
        # 全局 LIMIT=4*2=8 恰好把 B 挤出结果集（Postgres now() 同事务同值，
        # 故显式错开 created_at 以保证顺序确定）。
        await _create_profile(client, pid_one, "项目B")
        for i in range(8):
            await _create_profile(client, pid_many, f"项目A-{i}")
        rows = (
            await db_session.execute(
                sa_update(KnowledgeNode)
                .where(KnowledgeNode.project_id == uuid.UUID(pid_many))
                .values(created_at=datetime(2026, 1, 2, 0, 0, 0))
            )
        )
        assert rows.rowcount == 8

        created = await client.call_tool(
            "create_access_key",
            {"role": "dev", "project_scope": [pid_many, pid_one]},
        )
        data = _parse(created)
        assert set(data["project_scope"]) == {pid_many, pid_one}


async def test_create_access_key_rejects_project_without_profile(admin_app):
    """无画像项目被拒时，错误文案必须带「尚未创建画像」+ 可执行修复指引。

    回归缺陷：裸 ValueError 经 to_tool_error 会退化成「工具调用失败: ValueError」，
    运维拿不到「先用 manage_project_profile 建档」的可执行提示，幽灵项目治理形同虚设。
    """
    async with Client(admin_app) as client:
        result = await client.call_tool(
            "create_access_key",
            {"role": "dev", "project_scope": [str(uuid.uuid4())]},
            raise_on_error=False,
        )
        assert result.is_error
        text = _error_text(result)
        assert "尚未创建画像" in text
        assert "manage_project_profile" in text


async def test_manage_project_profile_rejects_relative_work_dir(admin_app):
    """work_dir 非法时错误文案必须带「绝对路径」指引（而非泛化错误）。"""
    async with Client(admin_app) as client:
        payload = _profile_payload()
        payload["work_dir"] = "relative/path"
        result = await client.call_tool(
            "manage_project_profile",
            {"action": "create", "profile": payload},
            raise_on_error=False,
        )
        assert result.is_error
        text = _error_text(result)
        assert "绝对路径" in text
        assert "work_dir" in text


async def test_create_access_key_rotate(admin_app):
    """rotate_access_key 返回新明文，且 key_id 不变。"""
    async with Client(admin_app) as client:
        pid = str(uuid.uuid4())
        await _create_profile(client, pid)
        created = await client.call_tool(
            "create_access_key",
            {"role": "dev", "project_scope": [pid]},
        )
        created_data = _parse(created)
        key_id = created_data["key_id"]
        old_plaintext = created_data["plaintext"]

        rotated = await client.call_tool(
            "rotate_access_key", {"key_id": key_id}
        )
        rotated_data = _parse(rotated)
        assert rotated_data["key_id"] == key_id
        new_plaintext = rotated_data["plaintext"]
        assert new_plaintext.startswith("ak_")
        assert new_plaintext != old_plaintext

        # create / rotate 均返回两部分初始化产物
        _assert_onboarding(created_data, old_plaintext, "dev")
        _assert_onboarding(rotated_data, new_plaintext, "dev")


def _assert_onboarding(output: dict, plaintext: str, role: str) -> None:
    """断言 create/rotate 出参含 mcp_config（给用户）与 user_hint（给用户，不含 Key）。"""
    import json as _json

    mcp_config = output["mcp_config"]
    assert isinstance(mcp_config, str) and mcp_config.strip()
    cfg = _json.loads(mcp_config)
    assert cfg["mcpServers"]["mem-lake"]["url"]
    assert cfg["mcpServers"]["mem-lake"]["headers"]["X-MCP-Key"] == plaintext

    hint = output["user_hint"]
    assert isinstance(hint, str) and hint.strip()
    assert f"memlake://skills/{role}/SKILL" in hint
    assert "get_skill" in hint
    # 安全：Key 不应出现在给用户的提示词里
    assert plaintext not in hint


async def test_create_access_key_onboarding(admin_app):
    """create_access_key 返回 mcp_config（JSON 给用户）与 user_hint（给用户，不含 Key）。"""
    async with Client(admin_app) as client:
        pid = str(uuid.uuid4())
        await _create_profile(client, pid)
        created = await client.call_tool(
            "create_access_key",
            {"role": "pm", "project_scope": [pid]},
        )
        data = _parse(created)
        _assert_onboarding(data, data["plaintext"], "pm")


async def test_create_key_with_system_and_read_only_scope_preserves_flags(
    admin_app, db_session
):
    from mem_lake.auth.models import AccessKey

    async with Client(admin_app) as client:
        pid = str(uuid.uuid4())
        await _create_profile(client, pid, "ReadOnlyProject")
        system = _parse(
            await client.call_tool(
                "manage_system",
                {"action": "create", "name": f"RO-{uuid.uuid4()}"},
            )
        )
        sid = system["system_id"]

        created = _parse(
            await client.call_tool(
                "create_access_key",
                {
                    "role": "dev",
                    "project_scope": [pid],
                    "system_scope": [sid],
                    "read_only": True,
                },
            )
        )
        key_id = created["key_id"]
        assert created["system_scope"] == [sid]
        assert created["read_only"] is True

        stored = await db_session.get(AccessKey, uuid.UUID(key_id))
        assert stored.project_scope["systems"] == [sid]
        assert stored.project_scope["read_only"] is True

        updated = _parse(
            await client.call_tool(
                "update_access_key_scope",
                {"project_scope": [pid], "key_ids": [key_id]},
            )
        )["items"][0]
        assert updated["system_scope"] == [sid]
        assert updated["read_only"] is True

        bound = _parse(
            await client.call_tool(
                "manage_system",
                {"action": "bind_keys", "system_id": sid, "key_ids": [key_id]},
            )
        )
        assert bound["affected_key_ids"] == [key_id]
        await db_session.refresh(stored)
        assert stored.project_scope["read_only"] is True

        writable = _parse(
            await client.call_tool(
                "set_access_key_mode",
                {"key_ids": [key_id], "lax_mode": None, "read_only": False},
            )
        )["items"][0]
        assert writable["read_only"] is False
        assert writable["lax_mode"] is False


async def test_admin_read_only_key_is_rejected(admin_app):
    async with Client(admin_app) as client:
        result = await client.call_tool(
            "create_access_key",
            {"role": "admin", "project_scope": [], "read_only": True},
            raise_on_error=False,
        )
        assert result.is_error
        assert "admin" in _error_text(result)
        assert "read_only" in _error_text(result)


async def test_update_access_key_scope_by_role(admin_app):
    """update_access_key_scope 按 role_filter 批量更新该角色 Key 的 project_scope。"""
    async with Client(admin_app) as client:
        pid = uuid.uuid4()
        await _create_profile(client, str(pid))
        # 创建两个 dev Key
        c1 = _parse(
            await client.call_tool(
                "create_access_key", {"role": "dev", "project_scope": []}
            )
        )
        c2 = _parse(
            await client.call_tool(
                "create_access_key", {"role": "dev", "project_scope": []}
            )
        )
        k1, k2 = c1["key_id"], c2["key_id"]

        updated = await client.call_tool(
            "update_access_key_scope",
            {"project_scope": [str(pid)], "role_filter": "dev"},
        )
        updated_data = _parse(updated).get("items", [])
        scoped_ids = {k["key_id"] for k in updated_data}
        # 本次创建的两个 dev Key 必须被更新
        assert k1 in scoped_ids and k2 in scoped_ids
        for k in updated_data:
            if k["key_id"] in {k1, k2}:
                assert k["project_scope"] == [str(pid)]


async def test_update_access_key_scope_requires_target(admin_app):
    """update_access_key_scope 未指定任何定位方式时返回空列表。"""
    async with Client(admin_app) as client:
        pid = str(uuid.uuid4())
        await _create_profile(client, pid)
        updated = await client.call_tool(
            "update_access_key_scope", {"project_scope": [pid]}
        )
        updated_data = _parse(updated).get("items", [])
        assert updated_data == []


async def test_update_access_key_scope_key_ids_as_string(admin_app):
    """update_access_key_scope 的 key_ids 以字符串（逗号分隔）传入时仍正确归一化并更新。

    复现并修复：部分客户端将数组序列化成字符串，导致 pydantic 报
    "Input should be a list"。工具层 _normalize_uuid_list 归一化后路径可用。
    """
    async with Client(admin_app) as client:
        pid = uuid.uuid4()
        await _create_profile(client, str(pid))
        c1 = _parse(
            await client.call_tool(
                "create_access_key", {"role": "dev", "project_scope": []}
            )
        )
        c2 = _parse(
            await client.call_tool(
                "create_access_key", {"role": "dev", "project_scope": []}
            )
        )
        k1, k2 = c1["key_id"], c2["key_id"]

        # 以逗号分隔的字符串传入 key_ids（模拟客户端序列化）
        updated = await client.call_tool(
            "update_access_key_scope",
            {"project_scope": [str(pid)], "key_ids": f"{k1},{k2}"},
        )
        updated_data = _parse(updated).get("items", [])
        scoped_ids = {k["key_id"] for k in updated_data}
        assert {k1, k2} == scoped_ids
        for k in updated_data:
            assert k["project_scope"] == [str(pid)]


async def test_set_access_key_mode_by_key_ids(admin_app):
    """set_access_key_mode 显式指定 key_ids 可把该 Key 设为宽松（lax_mode=true）。"""
    async with Client(admin_app) as client:
        c1 = _parse(
            await client.call_tool(
                "create_access_key", {"role": "dev", "project_scope": []}
            )
        )
        c2 = _parse(
            await client.call_tool(
                "create_access_key", {"role": "dev", "project_scope": []}
            )
        )
        k1 = c1["key_id"]
        assert c1["lax_mode"] is False  # create 默认严格

        updated = await client.call_tool(
            "set_access_key_mode", {"lax_mode": True, "key_ids": [k1]}
        )
        updated_data = _parse(updated).get("items", [])
        mode_ids = {k["key_id"] for k in updated_data}
        assert k1 in mode_ids
        target = next(k for k in updated_data if k["key_id"] == k1)
        assert target["lax_mode"] is True
        # 未被指定的 k2 不受影响
        assert c2["key_id"] not in mode_ids


async def test_set_access_key_mode_by_role(admin_app):
    """set_access_key_mode 按 role_filter 可批量将该角色全部 Key 设为宽松。"""
    async with Client(admin_app) as client:
        c1 = _parse(
            await client.call_tool(
                "create_access_key", {"role": "dev", "project_scope": []}
            )
        )
        k1 = c1["key_id"]

        updated = await client.call_tool(
            "set_access_key_mode", {"lax_mode": True, "role_filter": "dev"}
        )
        updated_data = _parse(updated).get("items", [])
        mode_ids = {k["key_id"] for k in updated_data}
        assert k1 in mode_ids  # 本次创建的 dev Key 都被设为宽松


async def test_list_access_keys_filter_by_lax_mode(admin_app):
    """list_access_keys 按 lax_mode=true 过滤可查到宽松 Key，严格 Key 不在其中。"""
    async with Client(admin_app) as client:
        created = _parse(
            await client.call_tool(
                "create_access_key", {"role": "dev", "project_scope": []}
            )
        )
        target_key = created["key_id"]
        await client.call_tool(
            "set_access_key_mode", {"lax_mode": True, "key_ids": [target_key]}
        )

        lax_list = _parse(
            await client.call_tool("list_access_keys", {"lax_mode": True})
        ).get("items", [])
        lax_ids = {k["key_id"] for k in lax_list}
        assert target_key in lax_ids
        for k in lax_list:
            assert k["lax_mode"] is True

        strict_list = _parse(
            await client.call_tool("list_access_keys", {"lax_mode": False})
        ).get("items", [])
        strict_ids = {k["key_id"] for k in strict_list}
        assert target_key not in strict_ids
        for k in strict_list:
            assert k["lax_mode"] is False


# ============================================================================
# manage_system 归属操作：add_projects / remove_projects 增量语义
# 修复点：set_projects 为全量重置（覆盖语义），agent「挂一个项目」直觉传单项
# 会清空既有关联——新增增量 action，set_projects 描述明示覆盖（真实用户质疑）
# ============================================================================


async def _create_system(client) -> str:
    """建临时 System，返回 system_id（测试结束统一清理）。"""
    r = await client.call_tool(
        "manage_system", {"action": "create", "name": f"sys-{uuid.uuid4().hex[:8]}"}
    )
    return _parse(r)["system_id"]


async def _create_profile(client, project_id: str, name: str = "测试项目") -> None:
    """为指定 project_id 建画像（工具层要求项目先有画像才可挂载/授权）。"""
    await client.call_tool(
        "manage_project_profile",
        {
            "action": "create",
            "project_id": project_id,
            "profile": {
                "title": name,
                "content": f"{name} 的项目画像",
                "properties": {
                    "name": name,
                    "description": f"{name} 描述",
                    "tech_stack": ["Python"],
                    "architecture": "monolith",
                },
                "tags": [],
                "work_dir": "/tmp/test-project",
            },
        },
    )


async def _create_profiles(client, *project_ids: str) -> None:
    """批量为多个 project_id 建画像。"""
    for pid in project_ids:
        await _create_profile(client, pid, f"项目-{pid[:8]}")


async def _bound_project_ids(db_session, system_id: str) -> set[str]:
    """直查 system_project 表返回关联 project_id 集合（断言真相源）。"""
    from sqlalchemy import select as sa_select

    from mem_lake.knowledge.models import SystemProject

    sid = uuid.UUID(system_id)
    rows = (
        await db_session.execute(
            sa_select(SystemProject.project_id).where(SystemProject.system_id == sid)
        )
    ).scalars().all()
    return {str(r) for r in rows}


async def _cleanup_system(db_session, system_id: str) -> None:
    """删除测试产生的 System 与其归属关联（工具内部已 commit，不随回滚）。"""
    from sqlalchemy import delete

    from mem_lake.knowledge.models import System, SystemProject

    sid = uuid.UUID(system_id)
    await db_session.execute(
        delete(SystemProject).where(SystemProject.system_id == sid)
    )
    await db_session.execute(delete(System).where(System.id == sid))
    await db_session.commit()


async def test_manage_system_set_projects_is_full_reset(admin_app, db_session):
    """set_projects=全量重置（覆盖语义锚点）：仅剩传入清单，既有关联被清。"""
    async with Client(admin_app) as client:
        sid = await _create_system(client)
        try:
            p1, p2, p3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
            await _create_profiles(client, p1, p2, p3)
            await client.call_tool("manage_system", {
                "action": "set_projects", "system_id": sid, "project_ids": [p1, p2],
            })
            await client.call_tool("manage_system", {
                "action": "set_projects", "system_id": sid, "project_ids": [p3],
            })
            assert await _bound_project_ids(db_session, sid) == {p3}
        finally:
            await _cleanup_system(db_session, sid)


async def test_manage_system_add_projects_incremental(admin_app, db_session):
    """add_projects 增量追加：不覆盖既有关联（语义陷阱修复的核心用例）。"""
    async with Client(admin_app) as client:
        sid = await _create_system(client)
        try:
            p1, p2, p3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
            await _create_profiles(client, p1, p2, p3)
            await client.call_tool("manage_system", {
                "action": "set_projects", "system_id": sid, "project_ids": [p1, p2],
            })
            r = await client.call_tool("manage_system", {
                "action": "add_projects", "system_id": sid, "project_ids": [p3],
            })
            out = _parse(r)
            assert out.get("added_count") == 1
            assert await _bound_project_ids(db_session, sid) == {p1, p2, p3}
        finally:
            await _cleanup_system(db_session, sid)


async def test_manage_system_add_projects_idempotent(admin_app, db_session):
    """重复 add 同一 project 幂等：不产生重复行，added_count 第二次为 0。"""
    async with Client(admin_app) as client:
        sid = await _create_system(client)
        try:
            p1 = str(uuid.uuid4())
            await _create_profile(client, p1)
            await client.call_tool("manage_system", {
                "action": "add_projects", "system_id": sid, "project_ids": [p1],
            })
            r2 = await client.call_tool("manage_system", {
                "action": "add_projects", "system_id": sid, "project_ids": [p1],
            })
            assert _parse(r2).get("added_count") == 0
            assert await _bound_project_ids(db_session, sid) == {p1}
        finally:
            await _cleanup_system(db_session, sid)


async def test_manage_system_remove_projects_precise(admin_app, db_session):
    """remove_projects 精确删除传入项，其余保留。"""
    async with Client(admin_app) as client:
        sid = await _create_system(client)
        try:
            p1, p2, p3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
            await _create_profiles(client, p1, p2, p3)
            await client.call_tool("manage_system", {
                "action": "set_projects", "system_id": sid, "project_ids": [p1, p2, p3],
            })
            r = await client.call_tool("manage_system", {
                "action": "remove_projects", "system_id": sid, "project_ids": [p2],
            })
            assert _parse(r).get("removed_count") == 1
            assert await _bound_project_ids(db_session, sid) == {p1, p3}
        finally:
            await _cleanup_system(db_session, sid)


async def test_manage_system_list_returns_project_ids(admin_app, db_session):
    """list 出参须含 project_ids 清单（ISSUE-13：原来只有 count 无法对账）。"""
    async with Client(admin_app) as client:
        sid = await _create_system(client)
        try:
            p1, p2 = str(uuid.uuid4()), str(uuid.uuid4())
            await _create_profiles(client, p1, p2)
            await client.call_tool("manage_system", {
                "action": "set_projects", "system_id": sid, "project_ids": [p1, p2],
            })
            r = await client.call_tool("manage_system", {"action": "list"})
            systems = _parse(r)["systems"]
            entry = next(s for s in systems if s["system_id"] == sid)
            assert set(entry["project_ids"]) == {p1, p2}
            assert entry["project_count"] == len(entry["project_ids"]) == 2
            # 既有 system 仍在列且出参形状完整（list 不吞存量；不依赖具体环境数据）
            others = [s for s in systems if s["system_id"] != sid]
            assert all("project_ids" in s for s in others)
        finally:
            await _cleanup_system(db_session, sid)


# ============================================================================
# 向量范围重嵌：项目兼容、缺省全库与范围冲突
# ============================================================================


async def _delete_reindex_tasks(*task_ids: uuid.UUID | None) -> None:
    """清理本组测试创建的任务，避免 NULL 全库范围影响其他用例。"""
    ids = [task_id for task_id in task_ids if task_id is not None]
    if not ids:
        return
    from sqlalchemy import delete

    from mem_lake.db.session import AsyncSessionLocal
    from mem_lake.gateway.models import ReindexTask

    async with AsyncSessionLocal() as session:
        await session.execute(delete(ReindexTask).where(ReindexTask.id.in_(ids)))
        await session.commit()


async def test_reindex_project_scope_remains_compatible(admin_app, monkeypatch):
    """显式项目参数仍创建项目范围任务，原出参语义不变。"""
    task_id = None
    project_id = uuid.uuid4()
    try:
        async with Client(admin_app) as client:
            from mem_lake.gateway import background_tasks

            monkeypatch.setattr(background_tasks, "_spawn_worker", lambda *args: None)
            data = _parse(
                await client.call_tool(
                    "reindex_project_vectors",
                    {"project_id": str(project_id), "batch_size": 1},
                )
            )
            task_id = uuid.UUID(data["task_id"])
            assert data["project_id"] == str(project_id)
            assert data["status"] == "pending"

            status = _parse(
                await client.call_tool(
                    "get_reindex_status", {"task_id": str(task_id)}
                )
            )
            assert status["project_id"] == str(project_id)
            assert status["status"] == "pending"
    finally:
        await _delete_reindex_tasks(task_id)


async def test_reindex_without_project_defaults_to_all_scope(admin_app, monkeypatch):
    """缺省项目参数创建全库范围任务，提交和状态出参均显式返回 null。"""
    task_id = None
    try:
        async with Client(admin_app) as client:
            from mem_lake.gateway import background_tasks

            monkeypatch.setattr(background_tasks, "_spawn_worker", lambda *args: None)
            data = _parse(await client.call_tool("reindex_project_vectors", {}))
            task_id = uuid.UUID(data["task_id"])
            assert "project_id" in data
            assert data["project_id"] is None
            assert data["status"] == "pending"

            status = _parse(
                await client.call_tool(
                    "get_reindex_status", {"task_id": str(task_id)}
                )
            )
            assert "project_id" in status
            assert status["project_id"] is None

        from mem_lake.db.session import AsyncSessionLocal
        from mem_lake.gateway.models import ReindexTask

        async with AsyncSessionLocal() as session:
            task = await session.get(ReindexTask, task_id)
            assert task is not None
            assert task.project_id is None
            assert task.target_node_ids is None
    finally:
        await _delete_reindex_tasks(task_id)


async def test_reindex_all_scope_rejects_running_project_task(admin_app, monkeypatch):
    """项目任务不能覆盖全库请求；冲突时返回可执行错误而非其 task_id。"""
    project_task_id = None
    try:
        async with Client(admin_app) as client:
            from mem_lake.gateway import background_tasks

            monkeypatch.setattr(background_tasks, "_spawn_worker", lambda *args: None)
            project_data = _parse(
                await client.call_tool(
                    "reindex_project_vectors",
                    {"project_id": str(uuid.uuid4()), "batch_size": 1},
                )
            )
            project_task_id = uuid.UUID(project_data["task_id"])

            result = await client.call_tool(
                "reindex_project_vectors", {}, raise_on_error=False
            )
            assert result.is_error
            assert "已有项目范围重嵌任务" in _error_text(result)
            assert "完成后再发起全库重嵌" in _error_text(result)
    finally:
        await _delete_reindex_tasks(project_task_id)


# ============================================================================
# C1/ISSUE-18：Access Key name/owner 与审计 actor 回显
# ============================================================================


def _install_identity(monkeypatch, *, role: str, key_id: uuid.UUID):
    """以指定 role + key_id 构造内存 app（认证结果与 token claims 同源，actor 可控）。"""

    class _FakeRequest:
        def __init__(self):
            self.scope: dict = {}

    req = _FakeRequest()

    async def _fake_auth(_session, _key):
        return {
            "key_id": key_id,
            "role": role,
            "project_scope": [],
            "lax_mode": False,
        }

    def _fake_token(*_args, **_kwargs):
        return AccessToken(
            token="dummy",
            client_id=str(key_id),
            scopes=[role],
            claims={
                "role": role,
                "key_id": str(key_id),
                "project_scope": [],
                "lax_mode": False,
            },
        )

    middleware_ns = "mem_lake.gateway.middleware"
    monkeypatch.setattr(
        f"{middleware_ns}.extract_access_key_from_headers",
        lambda _headers: "dummy-key",
    )
    monkeypatch.setattr(f"{middleware_ns}.authenticate_access_key", _fake_auth)
    monkeypatch.setattr(f"{middleware_ns}.get_http_request", lambda: req)
    monkeypatch.setattr(f"{middleware_ns}.get_access_token", _fake_token)
    monkeypatch.setattr(
        "mem_lake.gateway.dependencies.get_access_token", _fake_token
    )
    return create_mcp_server()


async def _delete_access_keys(*key_ids: uuid.UUID) -> None:
    """测试自清：删除本次创建的 Key，避免测试 Key 残留累积。"""
    from sqlalchemy import delete

    from mem_lake.auth.models import AccessKey
    from mem_lake.db.session import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        await session.execute(
            delete(AccessKey).where(AccessKey.id.in_(list(key_ids)))
        )
        await session.commit()


async def test_create_access_key_with_name_owner(admin_app):
    """C1：create 入参 name/owner 落库，并在 create/list 出参回显。"""
    created = None
    try:
        async with Client(admin_app) as client:
            pid = str(uuid.uuid4())
            await _create_profile(client, pid)
            created = _parse(
                await client.call_tool(
                    "create_access_key",
                    {
                        "role": "dev",
                        "project_scope": [pid],
                        "name": "示例系统-Dev-Agent",
                        "owner": "张三",
                    },
                )
            )
            assert created["name"] == "示例系统-Dev-Agent"
            assert created["owner"] == "张三"

            listed = _parse(
                await client.call_tool("list_access_keys", {"role": "dev"})
            )
            hit = next(
                i for i in listed["items"] if i["key_id"] == created["key_id"]
            )
            assert hit["name"] == "示例系统-Dev-Agent"
            assert hit["owner"] == "张三"
    finally:
        if created is not None:
            await _delete_access_keys(uuid.UUID(created["key_id"]))


async def test_query_audit_log_actor_name(monkeypatch):
    """C1：审计 actor 回显 name（actor 仍为 UUID 原值，兼容既有调用）。"""
    admin_key = uuid.uuid4()
    created = None
    try:
        async with Client(
            _install_identity(monkeypatch, role="admin", key_id=admin_key)
        ) as client:
            created = _parse(
                await client.call_tool(
                    "create_access_key",
                    {
                        "role": "admin",
                        "project_scope": [],
                        "name": "示例系统-张三-admin",
                        "owner": "张三",
                    },
                )
            )
        named_key = uuid.UUID(created["key_id"])

        # 以被命名 Key 的身份调用工具 → 产生 actor=该 Key 的 tool_call 审计
        async with Client(
            _install_identity(monkeypatch, role="admin", key_id=named_key)
        ) as client:
            _parse(await client.call_tool("list_access_keys", {}))

        async with Client(
            _install_identity(monkeypatch, role="admin", key_id=admin_key)
        ) as client:
            res = _parse(
                await client.call_tool(
                    "query_audit_log",
                    {
                        "actor": str(named_key),
                        "action": "tool_call",
                        "limit": 10,
                    },
                )
            )
        rows = [r for r in res["logs"] if r["actor"] == str(named_key)]
        assert rows, "应能查到被命名 Key 的 tool_call 审计"
        assert rows[0]["actor_name"] == "示例系统-张三-admin"
    finally:
        if created is not None:
            await _delete_access_keys(uuid.UUID(created["key_id"]))
