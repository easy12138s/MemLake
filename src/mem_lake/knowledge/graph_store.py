"""GraphStore 抽象接口：add_node、add_edge、neighbors、neighbors_with_context、sync_node_title。

对齐 PDD 10.2 GraphStore 抽象层。定义图操作原语，AGEGraphStore 为 v1.0 实现，
未来可替换为 Neo4j 等其他图后端，业务代码无感。
"""

import uuid
from abc import ABC, abstractmethod
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession


class EdgeTargetNotFoundError(Exception):
    """边端点节点在图中不存在时抛出。

    AGE 的 MATCH ... CREATE 在 MATCH 失败时静默跳过（Cypher 标准行为），
    实现层必须在创建后校验结果，端点缺失时抛出本异常触发调用方事务回滚。
    """


class GraphStore(ABC):
    """图存储抽象基类，定义图操作原语。

    接口契约：
    - properties 永远含 project_id 用于图内项目隔离
    - 返回的 dict 为 agtype 解析后的普通 dict（含 id/label/properties 键）
    - 所有方法均在传入的 session 事务内执行，不 commit
    """

    @abstractmethod
    async def add_node(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        label: str,
        properties: dict[str, Any],
    ) -> None:
        """添加节点。label 为节点类型，properties 必须含 id 与 project_id。"""

    @abstractmethod
    async def add_edge(
        self,
        session: AsyncSession,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_type: str,
        properties: dict[str, Any],
    ) -> None:
        """添加边。edge_type 为关系类型，properties 携带边元数据。

        端点节点不存在时抛 EdgeTargetNotFoundError（禁止静默丢边）。
        """

    @abstractmethod
    async def sync_node_title(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        title: str,
    ) -> None:
        """按 id 幂等更新图节点的 title（title 冗余同步，图节点非真相源）。

        用于节点标题变更时保持图投影与 PG 表一致；节点不存在时静默无操作。
        """

    @abstractmethod
    async def sync_node_project_id(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        project_id: uuid.UUID | None,
    ) -> None:
        """按 id 幂等更新图节点的 project_id（None=移除属性，回悬浮态）。

        用于悬浮 ↔ 项目绑定时保持图投影与 PG 表一致；节点不存在静默无操作
        （图投影非真相源，一致性以 PG 为准）。
        """

    @abstractmethod
    async def neighbors(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        edge_type: str | None = None,
        depth: int = 1,
    ) -> list[dict[str, Any]]:
        """邻居遍历。返回邻居节点 dict 列表。edge_type=None 表示不限类型。"""

    @abstractmethod
    async def neighbors_with_context(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        depth: int = 2,
        *,
        barrier_node_types: frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        """邻居遍历并透出路径边类型与跳数（收口检索层鸭子类型调用）。

        返回结构化结果列表，每项：{"node": <agtype 节点 dict>, "edge_types": [label...],
        "depth": <跳数>}。depth 为路径跳数（= len(edge_types)）。同一目标节点若经
        多条路径到达，保留跳数最小者。遍历为无向，direction 无第一语义，不返回方向。
        供 get_requirement_context 替换 unknown 占位（search.graph.context_traverse）。

        barrier_node_types：可选「不可穿越节点类型」集合。这些类型的节点仍可作为
        路径终点出现在结果中，但不得作为中间节点继续扩展（需求上下文用其把
        ProjectProfile 挡在扩展阶段）。None（默认）表示无屏障，行为与旧版一致。
        """

    @abstractmethod
    async def subgraph_edges(
        self,
        session: AsyncSession,
        node_ids: list[uuid.UUID],
    ) -> list[dict[str, Any]]:
        """返回 node_ids 集合内部的有向边（两端点均在集合内）。

        每项：{"source": str, "target": str, "edge_type": str, "properties": dict}。
        source/target 为图节点 id 属性字符串（与 knowledge_node.id 一致）；
        node_ids 为空返回空列表（不触 AGE）。
        """
