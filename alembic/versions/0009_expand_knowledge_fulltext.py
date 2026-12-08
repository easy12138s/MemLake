"""expand knowledge_node full-text index with typed properties

按节点类型把关键 properties 纳入 content_tsv，解决标识符/业务属性只在向量或完全
不可检索的问题。title/content 与新增属性均保持默认权重，避免同批次改变排序口径。

升级会替换触发器并回填全部存量 content_tsv；生产须在备份后的维护窗口执行，
期间停止知识写入。downgrade 恢复 title/content 触发器并回填旧索引。

Revision ID: 0009_expand_fts
Revises: 0008_audit_action_idx
Create Date: 2026-12-08
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009_expand_fts"
down_revision: str | Sequence[str] | None = "0008_audit_action_idx"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION memlake_knowledge_tsv_trigger() RETURNS trigger AS $$
DECLARE
    props_text text := '';
BEGIN
    CASE NEW.type
        WHEN 'CodeSnippet' THEN
            props_text := concat_ws(' ',
                NEW.properties->>'name', NEW.properties->>'signature',
                NEW.properties->>'file_path', NEW.properties->>'responsibility',
                NEW.properties->>'language', NEW.properties->>'snippet');
        WHEN 'Requirement' THEN
            props_text := concat_ws(' ',
                NEW.properties->>'module', NEW.properties->>'acceptance_criteria',
                NEW.properties->>'external_id');
        WHEN 'Pitfall' THEN
            props_text := concat_ws(' ',
                NEW.properties->>'symptom', NEW.properties->>'root_cause',
                NEW.properties->>'solution', NEW.properties->>'severity');
        WHEN 'Solution' THEN
            props_text := concat_ws(' ',
                NEW.properties->>'approach', NEW.properties->>'version',
                NEW.properties->>'alternatives');
        WHEN 'DesignIntent' THEN
            props_text := concat_ws(' ',
                NEW.properties->>'rationale', NEW.properties->>'trade_offs',
                NEW.properties->>'references');
        WHEN 'Decision' THEN
            props_text := concat_ws(' ',
                NEW.properties->>'decision_id', NEW.properties->>'decision');
        WHEN 'ProjectProfile' THEN
            props_text := concat_ws(' ',
                NEW.properties->>'name', NEW.properties->>'description',
                NEW.properties->>'tech_stack', NEW.properties->>'architecture',
                NEW.properties->>'work_dir', NEW.properties->>'repo');
        ELSE
            props_text := '';
    END CASE;

    NEW.content_tsv := to_tsvector('public.chinese', coalesce(NEW.title, ''))
        || to_tsvector('public.chinese', coalesce(NEW.content, ''))
        || to_tsvector('public.chinese', props_text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""


def upgrade() -> None:
    op.execute(_FUNCTION_SQL)
    op.execute("DROP TRIGGER IF EXISTS trg_knowledge_node_tsv ON knowledge_node")
    op.execute(
        "CREATE TRIGGER trg_knowledge_node_tsv "
        "BEFORE INSERT OR UPDATE ON knowledge_node "
        "FOR EACH ROW EXECUTE FUNCTION memlake_knowledge_tsv_trigger()"
    )
    # BEFORE UPDATE 会用新函数重算；不修改知识正文、属性、版本或图数据。
    op.execute("UPDATE knowledge_node SET content_tsv = NULL")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_knowledge_node_tsv ON knowledge_node")
    op.execute(
        "CREATE TRIGGER trg_knowledge_node_tsv "
        "BEFORE INSERT OR UPDATE ON knowledge_node "
        "FOR EACH ROW EXECUTE FUNCTION "
        "tsvector_update_trigger(content_tsv, 'public.chinese', title, content)"
    )
    op.execute("UPDATE knowledge_node SET content_tsv = NULL")
    op.execute("DROP FUNCTION IF EXISTS memlake_knowledge_tsv_trigger()")
