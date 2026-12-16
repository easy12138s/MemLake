"""Reranker 文本构造与 query/document Token 预算测试。"""

import pytest

from deploy.rerank_tokens import (
    QUERY_TOKEN_BUDGET_EXCEEDED,
    RerankTokenBudgetError,
    truncate_rerank_pair,
)
from mem_lake.embedding.client import (
    QUERY_TOKEN_BUDGET_EXCEEDED as CLIENT_QUERY_TOKEN_BUDGET_EXCEEDED,
)
from mem_lake.search.rerank_text import build_rerank_text


def test_rerank_text_prioritizes_identifiers_before_full_content():
    content = "前" * 250 + "正文后段的结算撤销规则"
    text = build_rerank_text(
        node_type="CodeSnippet",
        title="医保结算服务",
        content=content,
        properties={
            "name": "MedicalSettlementService",
            "type": "class",
            "responsibility": "结算处理",
            "file_path": "medical/settlement/service.py",
            "signature": "settle(...)",
            "unknown": "不得进入",
        },
        tags=["结算", "医保"],
    )

    assert "name: MedicalSettlementService" in text
    assert "file_path: medical/settlement/service.py" in text
    assert "signature: settle(...)" in text
    assert "正文后段的结算撤销规则" in text
    assert "unknown" not in text
    assert text.index("signature: settle(...)") < text.index("正文:")
    assert text.index("标签: 结算 医保") < text.index("正文:")


def test_rerank_text_skips_empty_and_non_target_properties():
    text = build_rerank_text(
        node_type="Pitfall",
        title="重复结算",
        content="补充说明",
        properties={"symptom": "重复扣费", "root_cause": "撤销未记流水", "solution": "追加流水", "other": "x"},
        tags=[],
    )

    assert "symptom: 重复扣费" in text
    assert "root_cause: 撤销未记流水" in text
    assert "solution: 追加流水" in text
    assert "other" not in text
    assert "标签:" not in text


class _CharacterTokenizer:
    def encode(self, text, *, add_special_tokens=False):
        assert add_special_tokens is False
        return list(text)

    def decode(self, token_ids, *, skip_special_tokens=False):
        return "".join(token_ids)

    def num_special_tokens_to_add(self, *, pair):
        assert pair is True
        return 2


class _SemanticTokenizer(_CharacterTokenizer):
    """按 token 而非字符计数的替身，证明预算使用 tokenizer 结果。"""

    _TOKENS = {
        "如何撤销结算": ["中"] * 6,
        "how to cancel settlement": ["en"] * 4,
        "MedicalSettlementService": ["id"] * 3,
    }

    def encode(self, text, *, add_special_tokens=False):
        assert add_special_tokens is False
        return self._TOKENS.get(text, list(text))


def test_token_truncation_preserves_query_and_priority_fields():
    query = "如何撤销结算"
    document = "标题: 结算服务\nsignature: settle(...)\n标签: 结算\n正文: " + "长" * 100

    actual_query, actual_document = truncate_rerank_pair(
        _CharacterTokenizer(), query, document, max_length=55
    )

    assert actual_query == query
    assert "signature: settle(...)" in actual_document
    assert "标签: 结算" in actual_document
    assert len(actual_document) == 55 - len(query) - 2


def test_token_truncation_rejects_query_that_leaves_no_document_budget():
    with pytest.raises(ValueError, match="query"):
        truncate_rerank_pair(_CharacterTokenizer(), "超长查询", "正文", max_length=6)


def test_budget_one_keeps_one_document_token():
    """max_length 恰好只给 document 留 1 个 token 时，保留该 token。"""
    actual_query, actual_document = truncate_rerank_pair(
        _CharacterTokenizer(), "ab", "文档", max_length=5
    )

    assert actual_query == "ab"
    assert actual_document == "文"


def test_budget_zero_raises_typed_error_with_stable_code():
    """document 预算为 0 时明确拒绝，并携带稳定错误码。"""
    with pytest.raises(RerankTokenBudgetError) as excinfo:
        truncate_rerank_pair(_CharacterTokenizer(), "abc", "正文", max_length=5)

    assert excinfo.value.code == QUERY_TOKEN_BUDGET_EXCEEDED
    assert excinfo.value.code == CLIENT_QUERY_TOKEN_BUDGET_EXCEEDED


@pytest.mark.parametrize(
    ("query", "expected_query_tokens"),
    [
        ("如何撤销结算", 6),
        ("how to cancel settlement", 4),
        ("MedicalSettlementService", 3),
    ],
)
def test_token_budget_uses_tokenizer_counts(query: str, expected_query_tokens: int):
    """中文、英文、标识符都按 tokenizer 的 token 数计算，而不是字符数。"""
    max_length = 2 + expected_query_tokens + 4

    actual_query, actual_document = truncate_rerank_pair(
        _SemanticTokenizer(), query, "文档内容ABCD", max_length=max_length
    )

    assert actual_query == query
    assert actual_document == "文档内容"


def test_empty_document_does_not_regress():
    """空 document 返回空串，不影响 query 保留。"""
    actual_query, actual_document = truncate_rerank_pair(
        _CharacterTokenizer(), "q", "", max_length=10
    )
    assert actual_query == "q"
    assert actual_document == ""
