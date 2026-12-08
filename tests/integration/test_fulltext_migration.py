"""0009 全文属性迁移的独立数据库往返测试。"""

import os
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest

from mem_lake.config import get_settings


def _alembic(database_url: str, *args: str) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url.replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    env.pop("TEST_DATABASE_URL", None)
    result = subprocess.run(
        [".venv/bin/python", "-m", "alembic", *args],
        cwd=Path(__file__).parents[2],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _matches(database_url: str, node_id: str, term: str) -> bool:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT content_tsv @@ websearch_to_tsquery('chinese', %s) "
                "FROM knowledge_node WHERE id = %s",
                (term, node_id),
            )
            return bool(cur.fetchone()[0])


@pytest.mark.asyncio
async def test_fulltext_migration_upgrade_downgrade_roundtrip(init_tables):
    """旧触发器数据经 0009 回填可命中，回退后恢复 title/content 索引。"""
    base_url = get_settings().DATABASE_URL.replace("+psycopg_async", "")
    db_name = f"memlake_migration_{uuid.uuid4().hex[:12]}_test"
    with psycopg.connect(base_url, autocommit=True) as admin:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{db_name}"')

    from sqlalchemy.engine import make_url

    database_url = make_url(base_url).set(database=db_name).render_as_string(
        hide_password=False
    )
    node_id = str(uuid.uuid4())
    try:
        with psycopg.connect(database_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(Path("deploy/init/001_extensions.sql").read_text())

        _alembic(database_url, "upgrade", "0008_audit_action_idx")
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO knowledge_node "
                    "(id, project_id, type, title, content, properties, tags, source, created_by) "
                    "VALUES (%s, %s, 'CodeSnippet', '普通标题', '普通正文', "
                    "'{\"name\":\"zz_migration_identifier\",\"type\":\"class\","
                    "\"responsibility\":\"职责\",\"file_path\":\"zz_migration_path.py\"}', "
                    "'[]', '{}', 'tester')",
                    (node_id, str(uuid.uuid4())),
                )
        assert not _matches(database_url, node_id, "zz_migration_identifier")

        _alembic(database_url, "upgrade", "0009_expand_fts")
        assert _matches(database_url, node_id, "zz_migration_identifier")
        assert _matches(database_url, node_id, "zz_migration_path")

        _alembic(database_url, "upgrade", "0010_code_id_idx")
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT indexname FROM pg_indexes WHERE tablename = 'knowledge_node' "
                    "AND indexname IN ('idx_node_code_name', 'idx_node_code_path') ORDER BY indexname"
                )
                assert [row[0] for row in cur.fetchall()] == [
                    "idx_node_code_name",
                    "idx_node_code_path",
                ]

        # 回退必须按 0010→0009→0008；0010 索引先行清除。
        _alembic(database_url, "downgrade", "0009_expand_fts")
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM pg_indexes WHERE tablename = 'knowledge_node' "
                    "AND indexname IN ('idx_node_code_name', 'idx_node_code_path')"
                )
                assert cur.fetchone()[0] == 0

        _alembic(database_url, "downgrade", "0008_audit_action_idx")
        assert not _matches(database_url, node_id, "zz_migration_identifier")
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM pg_proc WHERE proname = 'memlake_knowledge_tsv_trigger'"
                )
                assert cur.fetchone()[0] == 0
    finally:
        with psycopg.connect(base_url, autocommit=True) as admin:
            with admin.cursor() as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
