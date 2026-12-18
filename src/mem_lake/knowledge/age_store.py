"""AGEGraphStore 实现：基于 Apache AGE 的 Cypher 操作与边 CRUD。

技术决策（Phase 1 探索 + 网络搜索 AGE 官方文档 + 实测验证）：
- apache-age-python 驱动依赖 psycopg2 同步 cursor，与项目 psycopg3 async 不兼容，改用原生 SQL
- AGE cypher() 第三参数（params）只能与 Prepared Statements 配合使用（AGE 官方文档明确：
  https://age.apache.org/age-manual/master/intro/cypher.html "The parameter map can only
  be used with Prepared Statements. An error will be thrown otherwise."）
- PREPARE/EXECUTE 中的 $1（PG positional param）与 psycopg3 wire protocol 的 $1 冲突，
  导致 IndeterminateDatatype 错误。解决方案：graph_name 从 config 读取（非用户输入），
  安全地嵌入为字符串字面量，避免 psycopg3 参数化与 PREPARE $1 冲突。
- EXECUTE 的 agtype map 通过随机 dollar-quote 标签包裹（json.dumps 生成，随机标签防碰撞）
- label/edge_type 通过 schema 白名单校验后字符串拼接（Cypher 语法部分，非值）
"""

import json
import logging
import re
import uuid
from functools import lru_cache
from typing import Any, Iterable, Iterator, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mem_lake.config import get_settings
from mem_lake.knowledge.graph_store import EdgeTargetNotFoundError, GraphStore
from mem_lake.knowledge.schema import (
    MAX_TRAVERSAL_DEPTH,
    validate_edge_type,
    validate_node_type,
)

# agtype 返回值类型后缀（::vertex / ::edge / ::path）
# AGE 嵌套结构（path、subgraph）内含多个后缀，需全局移除（非仅末尾）。
# \b 边界匹配避免误伤 "vertexx" 等子串；:: 不出现在 JSON 语法部分，
# 测试数据中的字符串值不含 ::vertex/::edge/::path 字面量。
_AGE_TYPE_SUFFIX_RE = re.compile(r"::(vertex|edge|path)\b")

# 边属性键白名单正则：仅允许字母/数字/下划线，首字符为字母或下划线
# 用于动态构建 SET 子句时防止 Cypher 注入（属性键拼入 Cypher 语法部分）
_EDGE_PROP_KEY_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

# 边属性键保留字：与 _exec_cypher 的 params 命名空间冲突的键，
# 允许覆盖会静默替换端点参数（from_id/to_id），必须拒绝。
_RESERVED_EDGE_PROP_KEYS = frozenset({"from_id", "to_id"})

# 变长遍历的结果行上限：防止稠密图+深度 5 组合爆炸（截断由调用方按需提示）。
MAX_NEIGHBOR_ROWS = 1000
# 单条 AGE Cypher 的事务级超时（毫秒）；不影响普通 SQL。
GRAPH_STATEMENT_TIMEOUT_MS = 60_000

logger = logging.getLogger("mem_lake.knowledge.age_store")


class AGEGraphStore(GraphStore):
    """基于 Apache AGE 的 GraphStore 实现。

    通过原生 SQL 调用 ag_catalog.cypher 执行 Cypher。
    properties 值通过 PREPARE/EXECUTE 参数化，label/edge_type 通过白名单校验。
    """

    def __init__(self, graph_name: str) -> None:
        self._graph_name = graph_name

    async def _ensure_age_session(self, session: AsyncSession) -> None:
        """确保会话已加载 AGE 扩展并设置事务级 search_path（幂等）。

        cypher() 函数与裸 agtype 类型依赖 search_path 含 ag_catalog
        （AGE 对 PREPARE 参数化路径的硬依赖，全限定 `ag_catalog.cypher` 对
        无参数路径可行但参数化路径的 $1 类型匹配失败）。采用 `SET LOCAL`：
        仅在当前事务内生效，事务结束（commit/rollback）自动恢复原 search_path，
        消除此前 `SET` 的会话级残留（连接归还后不再污染同连接后续查询）。
        """
        await session.execute(text("LOAD 'age'"))
        await session.execute(text("SET LOCAL search_path = ag_catalog, public"))

    async def _exec_cypher(
        self,
        session: AsyncSession,
        cypher_stmt: str,
        params: dict[str, Any] | None = None,
    ) -> list[Any]:
        """执行 Cypher 语句并返回结果列表。

        - params 为 None 时：直接执行 cypher()（无第三参数）
        - params 非 None 时：用 PREPARE/EXECUTE/DEALLOCATE 参数化
        - cypher_stmt 用 $age$ ... $age$ dollar-quote 包裹

        技术要点（AGE 官方文档 + psycopg3 兼容性）：
        - AGE cypher() 第三参数只能用于 Prepared Statements，不能直接传字面量
        - PREPARE 的 $1（PG positional param）与 psycopg3 wire protocol 的 $1 冲突，
          因此 graph_name 嵌入为字符串字面量（来自 config，非用户输入，安全）
        - EXECUTE 的 agtype map 用随机 dollar-quote 标签包裹，避免内容碰撞
        """
        await self._ensure_age_session(session)
        # 图查询事务级超时：避免畸形/高连接度遍历长期占用连接。
        await session.execute(
            text(f"SET LOCAL statement_timeout = {GRAPH_STATEMENT_TIMEOUT_MS}")
        )
        dollar_cypher = f"$age$ {cypher_stmt} $age$"
        # graph_name 从 config 读取（非用户输入），安全嵌入为字面量
        graph_literal = f"'{self._graph_name}'"

        if params is None:
            sql = text(
                f"SELECT * FROM ag_catalog.cypher({graph_literal}, {dollar_cypher}) "
                f"AS (result ag_catalog.agtype)"
            )
            result = await session.execute(sql)
            return [row[0] for row in result]

        # 参数化：PREPARE/EXECUTE/DEALLOCATE
        # graph_name 嵌入为字面量，避免 psycopg3 参数 $N 与 PREPARE 的 $1 冲突
        stmt_name = f"age_query_{uuid.uuid4().hex[:8]}"
        params_json = json.dumps(params)

        prepare_sql = text(
            f"PREPARE {stmt_name}(ag_catalog.agtype) AS "
            f"SELECT * FROM ag_catalog.cypher({graph_literal}, {dollar_cypher}, $1) "
            f"AS (result ag_catalog.agtype)"
        )
        await session.execute(prepare_sql)

        try:
            # EXECUTE 传 agtype map：用随机 dollar-quote 标签包裹（json.dumps 保证合法 JSON，
            # 随机标签防止 params 内容含 dollar-quote 导致碰撞）
            tag = f"p{uuid.uuid4().hex[:8]}"
            execute_sql = text(f"EXECUTE {stmt_name}(${tag}${params_json}${tag}$)")
            result = await session.execute(execute_sql)
        except Exception:
            # EXECUTE 失败后 PG 事务进入 aborted 状态（25P02），finally 中的 DEALLOCATE
            # 必抛 InFailedSqlTransaction 并替换原始 Cypher 错误。此处清理动作改 best-effort：
            # 捕获次级异常仅告警，保留原始异常向上传播。prepared statement 为会话级对象，
            # 异常路径下少量泄漏由连接池连接回收兜底（连接归还即释放）。
            try:
                await session.execute(text(f"DEALLOCATE {stmt_name}"))
            except Exception as exc:  # noqa: BLE001  # 清理动作失败不掩盖原始异常
                logger.warning(
                    "DEALLOCATE %s 失败（可能因事务 aborted），交由连接池回收兜底: %s",
                    stmt_name,
                    exc,
                )
            raise
        await session.execute(text(f"DEALLOCATE {stmt_name}"))
        return [row[0] for row in result]

    def _parse_agtype(self, value: Any) -> dict[str, Any] | list[Any] | None:
        """解析 agtype 字符串为 Python 对象。

        AGE 返回 '{"id":..., "label":..., "properties":{...}}::vertex' 形式的字符串。
        嵌套结构（path、collect 的 vertex/edge 列表）内含多个 ::vertex/::edge/::path
        类型后缀，统一移除后 json.loads 解析。解析失败返回 None（不抛异常，由调用方判空）。
        """
        if value is None:
            return None
        s = str(value)
        # 全局移除所有 ::vertex/::edge/::path 类型后缀（含嵌套结构内的多个后缀）
        s = _AGE_TYPE_SUFFIX_RE.sub("", s)
        try:
            # json.loads 返回类型被 mypy 视为 Any，cast 收敛为声明的联合返回类型
            return cast(dict[str, Any] | list[Any], json.loads(s))
        except (json.JSONDecodeError, ValueError):
            # 解析失败留痕（原始值前 200 字符），避免静默丢数据无日志可查；
            # 返回 None 的优雅降级保留（调用方判空）。
            logger.warning("agtype 解析失败，返回 None：%.200s", s)
            return None

    async def _exec_node_cypher(
        self, session: AsyncSession, node_id: uuid.UUID, cypher: str
    ) -> list[Any]:
        """以 $node_id 参数执行 Cypher（neighbors 系列共用）。"""
        return await self._exec_cypher(session, cypher, {"node_id": str(node_id)})

    def _parse_node_rows(self, rows: Iterable[Any]) -> list[dict[str, Any]]:
        """agtype 行解析为节点 dict 列表（None 剔除）。"""
        return [
            cast(dict[str, Any], p)
            for p in (self._parse_agtype(r) for r in rows)
            if p is not None
        ]

    def _iter_path_results(
        self, rows: Iterable[Any]
    ) -> Iterator[tuple[dict[str, Any], list[Any]]]:
        """路径行（{node, edges}）解析生成器：yield (node, edges)，跳过非法行。"""
        for row in rows:
            parsed = self._parse_agtype(row)
            if not isinstance(parsed, dict):
                continue
            node = parsed.get("node")
            edges = parsed.get("edges") or []
            if not isinstance(node, dict):
                continue
            yield node, edges

    async def add_node(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        label: str,
        properties: dict[str, Any],
    ) -> None:
        """添加节点。label 经白名单校验，properties 通过 PREPARE 参数化。

        图节点仅引用 knowledge_node.id（不重复存储完整 properties），
        携带 id/project_id/title/system_id 用于图查询过滤与展示。label 校验用
        validate_node_type（仅校验类型，不校验必填字段，因图节点不存完整属性）。
        system_id 缺失时写 ""（与 project_id 口径一致），保证图侧可按 system
        维度直接分组/过滤。
        """
        validate_node_type(label)
        cypher = (
            f"CREATE (n:{label} {{id: $node_id, project_id: $project_id, "
            f"system_id: $system_id, title: $title}}) "
            f"RETURN n"
        )
        params = {
            "node_id": str(node_id),
            "project_id": str(properties.get("project_id", "")),
            "system_id": str(properties.get("system_id", "")),
            "title": str(properties.get("title", "")),
        }
        await self._exec_cypher(session, cypher, params)

    async def add_edge(
        self,
        session: AsyncSession,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_type: str,
        properties: dict[str, Any],
    ) -> None:
        """添加边。edge_type 经白名单校验，properties 逐属性 SET。

        AGE SET 子句仅支持 SET r.prop = $value 逐属性设置（不支持 SET r = $map，
        参见 AGE 官方文档 https://age.apache.org/age-manual/master/clauses/set.html）。
        因此将 properties dict 展开为独立 Cypher 参数，动态构建 SET 子句。
        属性键经白名单正则校验（仅字母/数字/下划线），防止 Cypher 注入。

        端点校验：Cypher 末尾 RETURN r，MATCH 失败时返回 0 行，
        抛 EdgeTargetNotFoundError（AGE 的 MATCH 失败静默跳过 CREATE，必须显式检测）。
        """
        validate_edge_type(edge_type)

        # 校验属性键安全性（拼入 Cypher 语法部分，非参数值）
        for key in properties:
            if key in _RESERVED_EDGE_PROP_KEYS:
                # 保留字检查——from_id/to_id 已在 params 命名空间占用，
                # 允许覆盖会静默替换端点参数，抛 ValueError 拒绝。
                raise ValueError(
                    f"非法边属性键: {key}，from_id/to_id 为保留字（防参数覆盖）"
                )
            if not _EDGE_PROP_KEY_RE.match(key):
                raise ValueError(
                    f"非法边属性键: {key}，仅允许字母/数字/下划线且首字符为字母或下划线"
                )

        # 动态构建 SET 子句：r.key1 = $key1, r.key2 = $key2
        set_clauses = ", ".join(f"r.{k} = ${k}" for k in properties) if properties else ""

        cypher = (
            f"MATCH (a {{id: $from_id}}), (b {{id: $to_id}}) "
            f"CREATE (a)-[r:{edge_type}]->(b)"
        )
        if set_clauses:
            cypher += f" SET {set_clauses}"
        # RETURN r 使 SET 不再是 terminal clause：MATCH 失败时返回 0 行，
        # 据此检测 AGE 静默跳过（Cypher MATCH 失败不报错的标准行为）
        cypher += " RETURN r"

        # 展开属性为独立参数（与 SET 子句中的 $key 对应）
        params: dict[str, Any] = {
            "from_id": str(from_id),
            "to_id": str(to_id),
        }
        for k, v in properties.items():
            params[k] = v

        rows = await self._exec_cypher(session, cypher, params)
        if not rows:
            raise EdgeTargetNotFoundError(
                f"边端点节点在图中不存在: from_id={from_id}, to_id={to_id}, "
                f"edge_type={edge_type}（MATCH 失败导致 CREATE 未执行）"
            )

    async def sync_node_title(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        title: str,
    ) -> None:
        """按 id 幂等更新图节点的 title。

        title 为属性值，通过 _exec_cypher 参数化（非 Cypher 语法片段），无需白名单校验。
        节点不存在时 MATCH 返回 0 行，静默无操作（图投影"非真相源"定位，一致性以 PG 为准）。
        """
        cypher = "MATCH (n {id: $node_id}) SET n.title = $title RETURN n"
        params = {"node_id": str(node_id), "title": str(title)}
        await self._exec_cypher(session, cypher, params)

    async def sync_node_project_id(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        project_id: uuid.UUID | None,
    ) -> None:
        """按 id 幂等更新图节点的 project_id（None=REMOVE 属性，回悬浮态）。

        与 sync_node_title 同款参数化路径；节点不存在时静默无操作。
        """
        if project_id is None:
            cypher = "MATCH (n {id: $node_id}) REMOVE n.project_id RETURN n"
            params = {"node_id": str(node_id)}
        else:
            cypher = "MATCH (n {id: $node_id}) SET n.project_id = $pid RETURN n"
            params = {"node_id": str(node_id), "pid": str(project_id)}
        await self._exec_cypher(session, cypher, params)

    async def neighbors(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        edge_type: str | None = None,
        depth: int = 1,
    ) -> list[dict[str, Any]]:
        """邻居遍历。edge_type=None 时不限类型，depth 控制遍历深度。

        语义说明：本实现的遍历为**无向**（-[r]- / -[*1..N]- 模式），即有向边
        （如 depends_on: a 依赖 b）的双向端点都会被互相遍历到。对"影响范围
        分析"而言这是保守且合理的语义（被依赖方变更同样影响依赖方）；调用方
        若需要严格方向语义，需在结果层另行过滤（AGE v1.7.0 的 SQLAlchemy
        text() 兼容性限制，见下方边类型过滤说明）。稠密图上无向变长遍历
        是组合增长，depth 取值应保守（影响分析默认 5 以内、当前数据规模无碍）。

        边类型过滤实现说明（基于 AGE 官方文档 + SQLAlchemy 兼容性 + AGE v1.7.0 实测）：
        - AGE 官方语法 [:TYPE*1..N] 可过滤变长边类型（AGE MATCH 文档示例
          MATCH p = (actor)-[:ACTED_IN*2]-(co_actor)），但 SQLAlchemy text()
          将 [:TYPE*1..N] 中的 :TYPE 误解析为绑定参数，报错
          "A value is required for bind parameter 'TYPE'"
        - AGE v1.7.0 不支持 openCypher 的 ALL(x IN list WHERE ...) 谓词
        - depth=1 方案：用单边模式 -[r]- 配合 WHERE type(r) = 'TYPE'
          （AGE MATCH 文档：MATCH (:Person)-[r]->(movie) RETURN type(r)）
          r 为单条边，type(r) 返回其类型，实测可用
        - depth>1 方案：取变长路径 + 边列表，Python 端按 edge_type 过滤
          （AGE v1.7.0 限制，无法在 Cypher 内完成全路径边类型校验）
        - edge_type 已由 validate_edge_type 白名单校验（12 种合法类型），
          安全拼入 Cypher 字符串字面量（非用户输入）
        """
        # depth 上界 clamp（稠密图无向变长遍历组合增长，所有分支生效）
        depth = min(depth, MAX_TRAVERSAL_DEPTH)
        if edge_type is not None:
            validate_edge_type(edge_type)
            if depth == 1:
                # depth=1：单边模式，r 为单条边，WHERE type(r) = 'TYPE' 过滤
                cypher = (
                    f"MATCH (n {{id: $node_id}})-[r]-(m) "
                    f"WHERE type(r) = '{edge_type}' "
                    f"RETURN DISTINCT m LIMIT {MAX_NEIGHBOR_ROWS}"
                )
                rows = await self._exec_node_cypher(session, node_id, cypher)
                # members 为 agtype 节点 dict
                return self._parse_node_rows(rows)
            else:
                # depth>1：AGE v1.7.0 不支持 ALL() 谓词，取路径后在 Python 端过滤
                cypher = (
                    f"MATCH (n {{id: $node_id}})-[r*1..{depth}]-(m) "
                    f"RETURN {{node: m, edges: r}} AS result LIMIT {MAX_NEIGHBOR_ROWS}"
                )
                rows = await self._exec_node_cypher(session, node_id, cypher)
                result: list[dict[str, Any]] = []
                seen: set[str] = set()
                for node, edges in self._iter_path_results(rows):
                    # 检查路径中所有边类型都匹配（边 dict 的 label 字段即边类型）
                    if not all(
                        isinstance(e, dict) and e.get("label") == edge_type
                        for e in edges
                    ):
                        continue
                    nid = node.get("properties", {}).get("id")
                    if nid and nid not in seen:
                        seen.add(nid)
                        result.append(node)
                return result

        # 无 edge_type 过滤：变长模式直接返回
        cypher = (
            f"MATCH (n {{id: $node_id}})-[*1..{depth}]-(m) "
            f"RETURN DISTINCT m LIMIT {MAX_NEIGHBOR_ROWS}"
        )
        rows = await self._exec_node_cypher(session, node_id, cypher)
        # members 为 agtype 节点 dict
        return self._parse_node_rows(rows)

    async def neighbors_with_context(
        self,
        session: AsyncSession,
        node_id: uuid.UUID,
        depth: int = 2,
        *,
        barrier_node_types: frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        """邻居遍历并透出路径边类型与跳数（供 get_requirement_context 替换 unknown 占位）。

        返回结构化结果列表，每项：{"node": <agtype 节点 dict>, "edge_types": [label...],
        "depth": <跳数>}。edge_types 为从起点出发沿路径每一跳的边类型（label）列表，
        depth 为路径跳数（= len(edge_types)）。

        去重：同一目标节点若经多条路径到达，保留跳数最小者（并列取首次遇见）。
        图遍历为无向（-[r]-），direction 无第一语义，故本方法不返回方向。

        barrier_node_types：不可作为「中间节点」的类型集合；这些类型的节点仍可作为
        终点返回，但路径不得穿过它们继续扩展。在 AGE 查询内用路径节点标签约束实现
        （AGE 1.7 不支持 ALL() 谓词，改用 list comprehension + size）。None=无屏障。
        """
        # depth clamp 下界 1 / 上界 MAX_TRAVERSAL_DEPTH
        depth = min(max(depth, 1), MAX_TRAVERSAL_DEPTH)
        barrier_clause = ""
        match_prefix = f"MATCH (n {{id: $node_id}})-[r*1..{depth}]-(m) "
        if barrier_node_types:
            # 类型经 schema 白名单校验后拼入 Cypher 标签字面量（非用户自由文本）
            for label in barrier_node_types:
                validate_node_type(label)
            labels = sorted(barrier_node_types)
            labels_literal = ", ".join(f"'{label}'" for label in labels)
            # 路径 p 的首个节点是遍历根、末节点是终点 m；只约束 [1..-1] 中间段，
            # 因此屏障类型作为终点仍可返回，但不会经由它继续向外扩展。
            match_prefix = f"MATCH p=(n {{id: $node_id}})-[r*1..{depth}]-(m) "
            barrier_clause = (
                "WHERE size([x IN nodes(p)[1..-1] "
                f"WHERE label(x) IN [{labels_literal}]]) = 0 "
            )
        cypher = (
            f"{match_prefix}{barrier_clause}"
            f"RETURN {{node: m, edges: r}} AS result LIMIT {MAX_NEIGHBOR_ROWS}"
        )
        rows = await self._exec_node_cypher(session, node_id, cypher)
        seen: dict[str, dict[str, Any]] = {}
        for node, edges in self._iter_path_results(rows):
            nid = node.get("properties", {}).get("id")
            if not nid:
                continue
            edge_types = [
                e.get("label")
                for e in edges
                if isinstance(e, dict) and e.get("label")
            ]
            hop = len(edges)
            # 去重：保留最短路径
            if nid in seen:
                if hop < seen[nid]["depth"]:
                    seen[nid] = {
                        "node": node,
                        "edge_types": edge_types,
                        "depth": hop,
                    }
                continue
            seen[nid] = {
                "node": node,
                "edge_types": edge_types,
                "depth": hop,
            }
        return [v for v in seen.values()]

    async def subgraph_edges(
        self,
        session: AsyncSession,
        node_ids: list[uuid.UUID],
    ) -> list[dict[str, Any]]:
        """有界子图边查询：端点 id 列表经 PREPARE/agtype 参数绑定（IN $ids）。

        尖刺验证（2026-10-06 真实库只读探针 + TestSubgraphEdges）：
        - IN $ids 列表绑定可行（agtype map 内 JSON 数组），1000 元素
          （VISUAL_GRAPH_MAX_NODES 服务端硬顶规模）实测通过
        - properties(r) / type(r) 均可在 RETURN map 字面量内使用
        - 空列表短路返回，不触 AGE
        有向模式 (n)-[r]->(m) 保留 from/to 方向；集合外端点的边不返回。
        """
        if not node_ids:
            return []
        cypher = (
            "MATCH (n)-[r]->(m) "
            "WHERE n.id IN $ids AND m.id IN $ids "
            "RETURN {source: n.id, target: m.id, edge_type: type(r), "
            "properties: properties(r)} AS e"
        )
        rows = await self._exec_cypher(
            session, cypher, {"ids": [str(i) for i in node_ids]}
        )
        edges: list[dict[str, Any]] = []
        for row in rows:
            parsed = self._parse_agtype(row)
            if isinstance(parsed, dict) and parsed.get("source") and parsed.get("target"):
                edges.append(parsed)
        return edges

    async def incident_edges(
        self,
        session: AsyncSession,
        node_ids: list[uuid.UUID],
    ) -> list[dict[str, Any]]:
        """触及集合任一端点的边（一跳邻接查询，/api/graph/tree 数据源）。

        与 subgraph_edges（两端均须在集合内）互补：树视图以需求集合为锚点
        取一跳关联（需求-资产/需求-需求），资产端点不在集合内也须返回。
        参数绑定与解析复用 subgraph_edges 的既有模式。
        """
        if not node_ids:
            return []
        cypher = (
            "MATCH (n)-[r]->(m) "
            "WHERE n.id IN $ids OR m.id IN $ids "
            "RETURN {source: n.id, target: m.id, edge_type: type(r), "
            "properties: properties(r)} AS e"
        )
        rows = await self._exec_cypher(
            session, cypher, {"ids": [str(i) for i in node_ids]}
        )
        edges: list[dict[str, Any]] = []
        for row in rows:
            parsed = self._parse_agtype(row)
            if isinstance(parsed, dict) and parsed.get("source") and parsed.get("target"):
                edges.append(parsed)
        return edges


@lru_cache
def get_graph_store() -> AGEGraphStore:
    """返回 AGEGraphStore 进程单例。graph_name 从 config 读取。"""
    settings = get_settings()
    return AGEGraphStore(graph_name=settings.AGE_GRAPH_NAME)
