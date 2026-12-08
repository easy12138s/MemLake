"""Reranker 输入文本构造：高价值结构化字段优先，正文置后。"""

from collections.abc import Mapping, Sequence
from typing import Any

from mem_lake.knowledge.embed import EMBED_PROPERTY_FIELDS, _render_value

# signature/snippet 是合法 CodeSnippet 属性，但当前未进入多 Facet；精排阶段补充使用。
_RERANK_EXTRA_FIELDS = {"CodeSnippet": ("signature", "snippet")}


def build_rerank_text(
    *,
    node_type: str,
    title: str,
    content: str,
    properties: Mapping[str, Any] | None,
    tags: Sequence[str] | None,
) -> str:
    """按节点类型构造精排输入。

    标题、关键属性和标签位于正文之前，确保后续 Token 截断优先保留判别信息。
    仅使用既有嵌入字段白名单和少量合法补充字段，不序列化整个 properties。
    """
    parts = [f"类型: {node_type}", f"标题: {title.strip()}"]
    props = properties or {}
    fields = tuple(
        dict.fromkeys(
            (*EMBED_PROPERTY_FIELDS.get(node_type, []), *_RERANK_EXTRA_FIELDS.get(node_type, ()))
        )
    )
    for key in fields:
        rendered = _render_value(props.get(key))
        if rendered:
            parts.append(f"{key}: {rendered}")
    if tags:
        parts.append("标签: " + " ".join(str(tag).strip() for tag in tags if str(tag).strip()))
    if content and content.strip():
        parts.append(f"正文: {content.strip()}")
    return "\n".join(parts)
