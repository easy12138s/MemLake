"""add CodeSnippet identifier expression indexes

为 ExactIdentifierSearcher 的 name/file_path 精确匹配提供部分 B-tree 索引。
仅覆盖 type='CodeSnippet'，避免其他节点类型放大索引；不修改业务数据。

Revision ID: 0010_code_id_idx
Revises: 0009_expand_fts
Create Date: 2026-12-08
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010_code_id_idx"
down_revision: str | Sequence[str] | None = "0009_expand_fts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_node_code_name ON knowledge_node "
        "((properties->>'name')) WHERE type = 'CodeSnippet'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_node_code_path ON knowledge_node "
        "((properties->>'file_path')) WHERE type = 'CodeSnippet'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_node_code_path")
    op.execute("DROP INDEX IF EXISTS idx_node_code_name")
