"""Access Key 服务层：认证、创建、吊销、查询。

对齐 PDD 3.1 认证机制与 3.5 RBAC 模型。提供 gateway 层（M6）调用的查询接口，
封装 access_key 表的 CRUD + bcrypt 校验逻辑。

职责边界：
- authenticate_access_key：完整认证流程（parse_key_id → 查 DB → bcrypt 校验 → 返回身份信息）
- create_access_key：生成 Access Key（明文仅返回一次）+ bcrypt hash 持久化
- revoke_access_key：吊销（status=revoked + revoked_at），幂等
- list_access_keys：按条件查询（不含 key_hash，避免泄漏）
- get_access_key_by_id：按 id 查询（供 gateway 层校验 project_scope 使用）

不 commit，由调用方（gateway 工具层）控制事务边界。
"""

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import DateTime, String, bindparam, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from mem_lake.audit.service import write_audit_log
from mem_lake.auth.models import (
    AccessKey,
    build_plaintext,
    generate_access_key,
    generate_secret,
    hash_access_key,
    parse_key_id,
    verify_access_key,
)
from mem_lake.auth.rbac import validate_role
from mem_lake.errors import UserInputError


class AccessKeyNotFoundError(Exception):
    """Access Key 不存在时抛出。"""


class AccessKeyRevokedError(Exception):
    """Access Key 已吊销时抛出。"""


async def get_access_key_by_id(
    session: AsyncSession, key_id: uuid.UUID
) -> AccessKey | None:
    """按 id 查询 Access Key（含已吊销）。

    返回 None 表示不存在。调用方根据 status 字段判断是否 active。
    """
    result = await session.execute(
        select(AccessKey).where(AccessKey.id == key_id)
    )
    return result.scalar_one_or_none()


def _norm_scope(value: Any) -> dict[str, Any]:
    """归一化 scope；旧 Key 缺省 read_only=false，其他层级保持不变。"""
    if not isinstance(value, dict):
        raise UserInputError(
            f"project_scope 必须是 {{systems,projects}} 字典，实际类型: {type(value).__name__}"
        )
    return {
        "systems": list(value.get("systems") or []),
        "projects": list(value.get("projects") or []),
        "read_only": bool(value.get("read_only", False)),
    }


async def authenticate_access_key(
    session: AsyncSession, plaintext: str
) -> dict[str, Any] | None:
    """完整 Access Key 认证流程。

    流程：
    1. parse_key_id 从明文解析 row id（格式 ak_{id_hex}.{secret}）
    2. 按 id 查 DB access_key 表
    3. 校验 status=active（已吊销返回 None）
    4. bcrypt 校验明文与 key_hash
    5. 返回 {key_id, role, project_scope} 或 None（任一步骤失败）

    不 commit。每次请求重新验证身份（PDD 3.1：不从连接历史推断授权）。
    """
    key_id = parse_key_id(plaintext)
    if key_id is None:
        return None

    access_key = await get_access_key_by_id(session, key_id)
    if access_key is None:
        return None

    if access_key.status != "active":
        return None

    if not verify_access_key(plaintext, access_key.key_hash):
        return None

    scope = _norm_scope(access_key.project_scope)
    return {
        "key_id": access_key.id,
        "role": access_key.role,
        "project_scope": scope["projects"],
        "scope": scope,
        "lax_mode": bool(access_key.lax_mode),
    }


async def create_access_key(
    session: AsyncSession,
    *,
    role: str,
    project_scope: dict[str, Any],
    created_by: str = "system",
    lax_mode: bool = False,
    name: str | None = None,
    owner: str | None = None,
) -> tuple[uuid.UUID, str]:
    """创建 Access Key。

    流程：
    1. validate_role 校验角色合法性
    2. generate_access_key 生成明文（ak_{id_hex}.{secret}）
    3. hash_access_key bcrypt 哈希
    4. INSERT access_key 表
    5. write_audit_log 记录创建审计

    返回 (key_id, plaintext)，明文仅返回一次，调用方负责安全传递给用户。

    project_scope：两级访问范围 {systems:[...], projects:[...]}（system：PM 需求层；project：资产层）。
    lax_mode：宽松模式标记（false=严格需审批，true=免审批直接入库）。
    name/owner：可读名称/用途标签与使用人（可选，C1/ISSUE-18；NULL=未登记）。

    不 commit。
    """
    if not validate_role(role):
        raise UserInputError(f"非法角色: {role}")

    scope = _norm_scope(project_scope)
    stored_scope = dict(scope)
    if not stored_scope["read_only"]:
        # 默认 false 不落库，保持既有 Key/旧客户端的 scope 结构；读取时由 _norm_scope 补默认值。
        stored_scope.pop("read_only")
    key_id, plaintext = generate_access_key()
    key_hash = hash_access_key(plaintext)

    access_key = AccessKey(
        id=key_id,
        key_hash=key_hash,
        role=role,
        name=name,
        owner=owner,
        project_scope=stored_scope,
        status="active",
        lax_mode=lax_mode,
    )
    session.add(access_key)
    await session.flush()

    await write_audit_log(
        session,
        actor=created_by,
        action="create",
        target_type="access_key",
        target_id=key_id,
        detail={
            "role": role,
            "name": name,
            "owner": owner,
            "system_count": len(scope["systems"]),
            "project_count": len(scope["projects"]),
            "lax_mode": lax_mode,
            "read_only": scope["read_only"],
        },
    )

    return key_id, plaintext


async def revoke_access_key(
    session: AsyncSession,
    *,
    key_id: uuid.UUID,
    actor: str = "system",
) -> None:
    """吊销 Access Key（status=revoked + revoked_at）。

    幂等：已吊销的 Access Key 重复吊销不报错。
    不存在抛 AccessKeyNotFoundError。

    不 commit。
    """
    access_key = await get_access_key_by_id(session, key_id)
    if access_key is None:
        raise AccessKeyNotFoundError(f"Access Key 不存在: {key_id}")

    if access_key.status == "revoked":
        return

    await session.execute(
        update(AccessKey)
        .where(AccessKey.id == key_id)
        .values(status="revoked", revoked_at=datetime.now(timezone.utc))
    )

    await write_audit_log(
        session,
        actor=actor,
        action="revoke",
        target_type="access_key",
        target_id=key_id,
        detail={"previous_role": access_key.role},
    )


async def list_access_keys(
    session: AsyncSession,
    *,
    role: str | None = None,
    status: str | None = None,
    lax_mode: bool | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[AccessKey]:
    """按条件列出 Access Key（不含 key_hash，避免泄漏）。

    过滤规则：
    - role=None：不过滤角色
    - status=None：返回所有状态（active + revoked）
    - lax_mode=None：不过滤审核模式；True/False 时按宽松/严格过滤
    - limit=None：全量返回；传入则分页（可视化用户页分页用）
    - 返回的 AccessKey 对象的 key_hash 字段为 None（通过 defer 排除）

    不 commit。
    """
    stmt = select(AccessKey).options(defer(AccessKey.key_hash))
    if role is not None:
        stmt = stmt.where(AccessKey.role == role)
    if status is not None:
        stmt = stmt.where(AccessKey.status == status)
    if lax_mode is not None:
        stmt = stmt.where(AccessKey.lax_mode == lax_mode)

    stmt = stmt.order_by(AccessKey.created_at.desc())
    if limit is not None:
        stmt = stmt.limit(limit).offset(offset)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_access_key_summary(
    session: AsyncSession,
    *,
    role: str | None = None,
    status: str | None = None,
    active_since: datetime,
) -> dict[str, int]:
    """满足 role/status 筛选的 Access Key 汇总 {total, active, revoked, active_24h}。

    - total 同时作为分页总数（与 list_access_keys 同过滤口径）
    - active_24h 统计近 24h 内有 tool_call 审计记录的 Key 数
      （audit_log.actor 与 access_key.id 的字符串形式对应）
    - active_since 为 naive UTC 时间（对齐 audit_log.created_at 无时区列）

    不 commit。
    """
    result = await session.execute(
        text(
            """
            SELECT
                count(*) AS total,
                count(*) FILTER (WHERE status = 'active') AS active,
                count(*) FILTER (WHERE status = 'revoked') AS revoked,
                count(*) FILTER (WHERE EXISTS (
                    SELECT 1 FROM audit_log a
                    WHERE a.action = 'tool_call'
                      AND a.actor = access_key.id::text
                      AND a.created_at >= :active_since
                )) AS active_24h
            FROM access_key
            WHERE (:role IS NULL OR role = :role)
              AND (:status IS NULL OR status = :status)
            """
        ).bindparams(
            # 显式类型：None 值下 psycopg 需据此推断参数类型，避免 AmbiguousParameter
            bindparam("role", role, type_=String()),
            bindparam("status", status, type_=String()),
            bindparam("active_since", active_since, type_=DateTime()),
        )
    )
    row = result.mappings().one()
    return {key: int(value) for key, value in dict(row).items()}


async def _fetch_access_keys(
    session: AsyncSession, target_ids: list[uuid.UUID]
) -> list[AccessKey]:
    """按 id 列表重新查回 Access Key（key_hash 已 defer），按创建时间倒序。

    三个 update 函数（scope/systems/mode）更新后重查的共享 helper，
    确保重查逻辑单一实现。
    """
    # 前面的 text UPDATE 不会自动使 identity map 中的旧对象过期；
    # 先 expire_all，确保返回的是最新 project_scope（否则回执可能是旧值）。
    session.expire_all()
    result = await session.execute(
        select(AccessKey)
        .options(defer(AccessKey.key_hash))
        .where(AccessKey.id.in_(target_ids))
        .order_by(AccessKey.created_at.desc())
    )
    return list(result.scalars().all())


async def update_access_key_scope(
    session: AsyncSession,
    *,
    project_scope: list[uuid.UUID],
    key_ids: list[uuid.UUID] | None = None,
    role_filter: str | None = None,
    grant_all_projects: bool = False,
    actor: str = "system",
) -> list[AccessKey]:
    """动态更新 Access Key 的资产层项目范围（scope.projects）。

    定位目标 Key（三选一，优先级 key_ids > role_filter > grant_all_projects）：
    - key_ids：显式指定一个或多个 Key
    - role_filter：按角色批量（如 "dev" → 所有 dev Key）
    - grant_all_projects：全部 Key（用于「一键全项目」授权）

    未指定任何定位方式时抛 ValueError。只更新 projects 层，**保留各 Key 已绑定的
    systems 层**（由 manage_system.bind_keys 维护）。不动 role/hash/status。

    返回受影响、且重新查回的 AccessKey 列表（key_hash 已 defer）。

    不 commit。
    """
    target_ids = await _resolve_scope_targets(
        session, key_ids, role_filter, grant_all_projects
    )
    if not target_ids:
        return []

    projects_json = json.dumps([str(pid) for pid in project_scope])
    await session.execute(
        text(
            "UPDATE access_key SET project_scope = "
            "jsonb_set(COALESCE(project_scope,'{}')::jsonb, '{projects}', CAST(:pj AS jsonb)) "
            "WHERE id IN :ids"
        ).bindparams(
            bindparam("pj", projects_json),
            bindparam("ids", target_ids, expanding=True),
        )
    )

    # 重新查回（defer key_hash）用于出参，确保返回最新 project_scope
    updated = await _fetch_access_keys(session, target_ids)

    await write_audit_log(
        session,
        actor=actor,
        action="update_scope",
        target_type="access_key",
        detail={
            "target_count": len(updated),
            "key_ids": [str(i) for i in target_ids],
            "role_filter": role_filter,
            "grant_all_projects": grant_all_projects,
            "projects": projects_json,
        },
    )
    return updated


async def update_access_key_systems(
    session: AsyncSession,
    *,
    system_ids: list[uuid.UUID],
    key_ids: list[uuid.UUID] | None = None,
    role_filter: str | None = None,
    grant_all: bool = False,
    actor: str = "system",
) -> list[AccessKey]:
    """给目标 Key 绑定 system 层范围（scope.systems）。

    定位方式与 update_access_key_scope 一致（key_ids > role_filter > grant_all）。
    只更新 systems 层，保留各 Key 的 projects 层。用于 manage_system.bind_keys。

    返回受影响 AccessKey 列表（key_hash 已 defer）。不 commit。
    """
    target_ids = await _resolve_scope_targets(
        session, key_ids, role_filter, grant_all
    )
    if not target_ids:
        return []

    systems_json = json.dumps([str(sid) for sid in system_ids])
    await session.execute(
        text(
            "UPDATE access_key SET project_scope = "
            "jsonb_set(COALESCE(project_scope,'{}')::jsonb, '{systems}', "
            "(SELECT COALESCE(jsonb_agg(s ORDER BY s), '[]'::jsonb) "
            "  FROM ( "
            "    SELECT t.value::text AS s "
            "      FROM jsonb_array_elements_text(COALESCE(project_scope->'systems','[]'::jsonb)) t "
            "    UNION "
            "    SELECT t2.value AS s "
            "      FROM jsonb_array_elements_text(CAST(:sj AS jsonb)) t2 "
            "  ) merged "
            ")::jsonb) "
            "WHERE id IN :ids"
        ).bindparams(
            bindparam("sj", systems_json),
            bindparam("ids", target_ids, expanding=True),
        )
    )

    # 重新查回（defer key_hash）用于出参
    updated = await _fetch_access_keys(session, target_ids)

    await write_audit_log(
        session,
        actor=actor,
        action="update_system_scope",
        target_type="access_key",
        detail={
            "target_count": len(updated),
            "key_ids": [str(i) for i in target_ids],
            "role_filter": role_filter,
            "grant_all": grant_all,
            "systems": systems_json,
        },
    )
    return updated


async def remove_access_key_systems(
    session: AsyncSession,
    *,
    system_ids: list[uuid.UUID],
    key_ids: list[uuid.UUID] | None = None,
    role_filter: str | None = None,
    grant_all: bool = False,
    actor: str = "system",
) -> list[AccessKey]:
    """从目标 Key 的 scope.systems 中移除指定 system（保留 projects 层）。

    与 update_access_key_systems（只增不减）互补，供最小权限回收使用。
    不 commit。
    """
    target_ids = await _resolve_scope_targets(
        session, key_ids, role_filter, grant_all
    )
    if not target_ids or not system_ids:
        return []

    systems_json = json.dumps([str(sid) for sid in system_ids])
    await session.execute(
        text(
            "UPDATE access_key SET project_scope = "
            "jsonb_set(COALESCE(project_scope,'{}')::jsonb, '{systems}', "
            "(SELECT COALESCE(jsonb_agg(s ORDER BY s), '[]'::jsonb) "
            " FROM ( "
            "   SELECT DISTINCT t.value::text AS s "
            "   FROM jsonb_array_elements_text("
            "     COALESCE(project_scope->'systems','[]'::jsonb)) t "
            "   WHERE t.value::text NOT IN ("
            "     SELECT jsonb_array_elements_text(CAST(:sj AS jsonb))) "
            " ) kept "
            ")::jsonb) "
            "WHERE id IN :ids"
        ).bindparams(
            bindparam("sj", systems_json),
            bindparam("ids", target_ids, expanding=True),
        )
    )

    updated = await _fetch_access_keys(session, target_ids)
    await write_audit_log(
        session,
        actor=actor,
        action="update_system_scope",
        target_type="access_key",
        detail={
            "target_count": len(updated),
            "key_ids": [str(i) for i in target_ids],
            "role_filter": role_filter,
            "grant_all": grant_all,
            "removed_systems": systems_json,
        },
    )
    return updated


async def update_access_key_mode(
    session: AsyncSession,
    *,
    lax_mode: bool | None = None,
    read_only: bool | None = None,
    key_ids: list[uuid.UUID] | None = None,
    role_filter: str | None = None,
    grant_all_projects: bool = False,
    actor: str = "system",
) -> list[AccessKey]:
    """更新审核模式与只读工具面；至少修改一项，其他 scope 层级保持不变。"""
    if lax_mode is None and read_only is None:
        raise UserInputError("lax_mode 与 read_only 至少提供一个")

    target_ids = await _resolve_scope_targets(
        session, key_ids, role_filter, grant_all_projects
    )
    if not target_ids:
        return []

    if read_only:
        roles = await session.execute(
            select(AccessKey.role).where(AccessKey.id.in_(target_ids))
        )
        if "admin" in set(roles.scalars().all()):
            raise UserInputError("admin Key 不支持 read_only，避免锁死治理入口")

    if lax_mode is not None:
        await session.execute(
            update(AccessKey)
            .where(AccessKey.id.in_(target_ids))
            .values(lax_mode=lax_mode)
        )
    if read_only is not None:
        read_only_json = json.dumps(read_only)
        await session.execute(
            text(
                "UPDATE access_key SET project_scope = "
                "jsonb_set(COALESCE(project_scope,'{}')::jsonb, '{read_only}', "
                "CAST(:ro AS jsonb)) WHERE id IN :ids"
            ).bindparams(
                bindparam("ro", read_only_json),
                bindparam("ids", target_ids, expanding=True),
            )
        )

    # 重新查回（defer key_hash）用于出参
    updated = await _fetch_access_keys(session, target_ids)

    await write_audit_log(
        session,
        actor=actor,
        action="update_mode",
        target_type="access_key",
        detail={
            "target_count": len(updated),
            "key_ids": [str(i) for i in target_ids],
            "role_filter": role_filter,
            "grant_all_projects": grant_all_projects,
            "lax_mode": lax_mode,
            "read_only": read_only,
        },
    )
    return updated


async def rotate_access_key(
    session: AsyncSession,
    *,
    key_id: uuid.UUID,
    actor: str = "system",
) -> tuple[AccessKey, str]:
    """轮换 Access Key 密钥（保留 row id，旧明文立即失效）。

    流程：
    1. 按 id 查 Key，不存在抛 AccessKeyNotFoundError
    2. 已吊销抛 AccessKeyRevokedError（不可轮换）
    3. 生成新 secret，拼装新明文（ak_{id_hex}.{new_secret}），重算 key_hash
    4. 更新行 key_hash，旧明文因 hash 不匹配立即失效

    返回 (access_key, plaintext)，明文仅此一次返回，调用方负责安全保存。

    不 commit。
    """
    access_key = await get_access_key_by_id(session, key_id)
    if access_key is None:
        raise AccessKeyNotFoundError(f"Access Key 不存在: {key_id}")
    if access_key.status != "active":
        raise AccessKeyRevokedError(f"已吊销的 Access Key 不可轮换: {key_id}")

    secret = generate_secret()
    plaintext = build_plaintext(access_key.id, secret)
    access_key.key_hash = hash_access_key(plaintext)
    await session.flush()

    await write_audit_log(
        session,
        actor=actor,
        action="rotate",
        target_type="access_key",
        target_id=key_id,
    )
    return access_key, plaintext


async def _resolve_scope_targets(
    session: AsyncSession,
    key_ids: list[uuid.UUID] | None,
    role_filter: str | None,
    grant_all_projects: bool,
) -> list[uuid.UUID]:
    """解析 update_access_key_scope 的目标 Key ID 列表。

    key_ids 优先；其次 role_filter（按角色查全部）；再次 grant_all_projects
    （全部 Key）；都为空返回空列表（调用方据此视为非法入参）。
    """
    if key_ids:
        return [uuid.UUID(str(k)) for k in key_ids]
    if role_filter is None and not grant_all_projects:
        return []
    stmt = select(AccessKey.id)
    if role_filter is not None:
        stmt = stmt.where(AccessKey.role == role_filter)
    # grant_all_projects=True 且不带 role_filter：不加 role 过滤 → 全部 Key
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_access_key_stats(session: AsyncSession) -> dict[str, dict[str, int]]:
    """Access Key 按 role+status 分组计数（可视化总览用，只读）。"""
    result = await session.execute(
        select(AccessKey.role, AccessKey.status, func.count())
        .group_by(AccessKey.role, AccessKey.status)
    )
    stats: dict[str, dict[str, int]] = {}
    for role, status, cnt in result.all():
        stats.setdefault(role, {})[status] = int(cnt)
    return stats
