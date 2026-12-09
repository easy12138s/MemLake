"""混合检索内部计时与请求作用域。

只承载进程内遥测，不读写数据库或网络，也不进入 MCP 出参。耗时使用秒计时、
毫秒保存；Prometheus 继续消费未舍入秒数。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from mem_lake.observability.metrics import SEARCH_PHASE_DURATION


@dataclass
class SearchTiming:
    """单次混合检索的阶段耗时与 Rerank 执行状态。"""

    phases_ms: dict[str, float | None] = field(default_factory=dict)
    rerank_status: str = "disabled"

    def observe(self, phase: str, seconds: float) -> None:
        """记录实际执行阶段的耗时，并保留现有 Prometheus phase 指标。"""
        self.phases_ms[phase] = round(seconds * 1000, 3)
        SEARCH_PHASE_DURATION.labels(phase=phase).observe(seconds)

    def skip(self, phase: str) -> None:
        """显式记录未执行阶段；null 与数值零语义不同。"""
        self.phases_ms[phase] = None


_CURRENT_TIMING: ContextVar[SearchTiming | None] = ContextVar(
    "memlake_search_timing", default=None
)


@contextmanager
def search_timing_scope(timing: SearchTiming) -> Iterator[SearchTiming]:
    """在当前 async 调用链中绑定 timing，退出时恢复前一个上下文。"""
    token = _CURRENT_TIMING.set(timing)
    try:
        yield timing
    finally:
        _CURRENT_TIMING.reset(token)


def current_search_timing() -> SearchTiming | None:
    """返回当前检索的 timing；直接调用或无作用域时为 None。"""
    return _CURRENT_TIMING.get()
