"""add audit_log(action, created_at) index

审计查询/统计按 action='tool_call' + 时间窗口过滤；原索引只有 (actor, created_at)，
action 过滤退化全表扫描。本迁移只新增索引，无数据回写。

注意：使用普通 CREATE INDEX（非 CONCURRENTLY），存量审计表较大时会在建索引期间
阻塞写入；生产升级应安排在维护窗口。CONCURRENTLY 不能运行在 Alembic 默认事务中，
如需在线建索引请拆成非事务迁移。

Revision ID: 0008_audit_action_idx
Revises: 0007_fix_submission_idx
Create Date: 2026-11-27
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0008_audit_action_idx"
down_revision: Union[str, Sequence[str], None] = "0007_fix_submission_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_action_created "
        "ON audit_log (action, created_at)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_audit_action_created")
