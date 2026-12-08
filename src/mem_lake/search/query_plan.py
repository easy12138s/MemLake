"""轻量查询计划：保留原始查询，仅提取高置信代码标识符。"""

import re
from dataclasses import dataclass

_MAX_EXACT_TERMS = 5
_MAX_TERM_LENGTH = 128
_PATTERNS = (
    # 路径优先，避免其中的 snake_case 片段被重复提取。
    re.compile(r"(?<!\S)(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+(?!\S)"),
    re.compile(r"(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+(?![A-Za-z0-9_])"),
)


@dataclass(frozen=True)
class SearchQueryPlan:
    semantic_query: str
    keyword_query: str
    exact_terms: tuple[str, ...]


def build_query_plan(query: str, keyword_query: str) -> SearchQueryPlan:
    """构造确定性计划；不改写语义/关键词查询，不转换标识符大小写。"""
    matches: list[tuple[int, int, str]] = []
    for pattern in _PATTERNS:
        matches.extend((match.start(), match.end(), match.group(0)) for match in pattern.finditer(query))
    matches.sort(key=lambda item: (item[0], -(item[1] - item[0])))

    terms: list[str] = []
    seen: set[str] = set()
    end = -1
    for start, stop, term in matches:
        if start < end or len(term) > _MAX_TERM_LENGTH:
            continue
        end = stop
        if term not in seen:
            seen.add(term)
            terms.append(term)
        if len(terms) >= _MAX_EXACT_TERMS:
            break
    return SearchQueryPlan(query, keyword_query, tuple(terms))
