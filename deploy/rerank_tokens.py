"""Cross-Encoder query/document Token 预算（无模型依赖，便于独立测试）。"""

from typing import Any

# 稳定内部错误码：客户端按 code 分类，不匹配中文错误消息。
QUERY_TOKEN_BUDGET_EXCEEDED = "query_token_budget_exceeded"


class RerankTokenBudgetError(ValueError):
    """query 占满 pair 预算，无法为 document 保留任何 token。"""

    code = QUERY_TOKEN_BUDGET_EXCEEDED


def map_rerank_input_error(
    exc: Exception,
) -> tuple[int, dict[str, str] | str] | None:
    """把可预期的 rerank 输入错误映射为 HTTP 422；系统异常返回 None。

    预算错误使用结构化 detail（code + message），其余 ValueError 保持原有
    字符串 detail。调用方据此区分“输入预算问题”和真实服务故障。
    """
    if isinstance(exc, RerankTokenBudgetError):
        return 422, {"code": exc.code, "message": str(exc)}
    if isinstance(exc, ValueError):
        return 422, str(exc)
    return None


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
        raise RerankTokenBudgetError(
            "query 超出 Reranker pair Token 预算，无法保留 document"
            f"（query_tokens={len(query_ids)}, max_length={max_length}, "
            f"special_tokens={special_tokens}）"
        )
    document_ids = tokenizer.encode(document, add_special_tokens=False)[:budget]
    return query, tokenizer.decode(document_ids, skip_special_tokens=False)
