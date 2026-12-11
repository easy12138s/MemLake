"""Cross-Encoder query/document Token 预算（无模型依赖，便于独立测试）。"""

from typing import Any


def truncate_rerank_pair(
    tokenizer: Any,
    query: str,
    document: str,
    *,
    max_length: int,
) -> tuple[str, str]:
    """保留完整 query，仅在 pair 预算内截断 document。

    query 本身过长时明确失败，而不是静默截断 query 或让文档完全耗尽预算。
    返回的 query/document 仍由 CrossEncoder 按 pair 方式做最终编码。
    """
    if max_length < 2:
        raise ValueError("Reranker max_length 必须 >= 2")
    special = getattr(tokenizer, "num_special_tokens_to_add", None)
    special_tokens = int(special(pair=True)) if callable(special) else 2
    query_ids = tokenizer.encode(query, add_special_tokens=False)
    budget = max_length - special_tokens - len(query_ids)
    if budget < 1:
        raise ValueError("query 超出 Reranker pair Token 预算，无法保留 document")
    document_ids = tokenizer.encode(document, add_special_tokens=False)[:budget]
    return query, tokenizer.decode(document_ids, skip_special_tokens=False)
