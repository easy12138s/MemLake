"""WP6：当前向量分数的 Facet 归因（不使用 window 外信息）。"""

import uuid

from mem_lake.knowledge.models import KnowledgeNode
from mem_lake.search.vector import VectorSearcher


def _node(node_id):
    return KnowledgeNode(
        id=node_id,
        project_id=uuid.uuid4(),
        type="CodeSnippet",
        title="诊断节点",
        content="正文",
        properties={},
        tags=[],
        source={},
        status="approved",
        is_deleted=False,
        created_by="tester",
    )


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class _Scalars:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class _ScalarResult:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return _Scalars(self.rows)


class _ProbeSession:
    def __init__(self, node, probe_rows):
        self.node = node
        self.probe_rows = probe_rows
        self.calls = 0

    async def execute(self, *_args, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            return None
        if self.calls == 2:
            return _Rows(self.probe_rows)
        return _ScalarResult([self.node])


async def test_window_diagnosis_uses_only_probe_rows_and_stable_tiebreak():
    node_id = uuid.uuid4()
    node = _node(node_id)
    # responsibility 是 window 内最佳；zz_global_best 不在本次 probe 行中，不得归因。
    rows = [
        (node_id, -0.8, "content"),
        (node_id, -0.9, "responsibility"),
        (node_id, -0.9, "name"),
    ]
    session = _ProbeSession(node, rows)

    _, best, nodes, facets = await VectorSearcher(
        None, diagnostics_enabled=True
    )._probe(session, [0.1] * 1024, 100, None, 10)

    assert best[node_id] == 0.9
    assert nodes == [node]
    # responsibility 与 name 同分，按 Facet 名排序取 name；窗口外 facet 不存在。
    assert facets == {node_id: "name"}
    assert "zz_global_best" not in facets.values()


async def test_window_diagnosis_disabled_does_not_collect_facet():
    node_id = uuid.uuid4()
    session = _ProbeSession(_node(node_id), [(node_id, -0.9, "content")])

    _, _, _, facets = await VectorSearcher(None)._probe(
        session, [0.1] * 1024, 100, None, 10
    )

    assert facets == {}


class _ExactSession:
    def __init__(self, node, facet_rows):
        self.node = node
        self.facet_rows = facet_rows
        self.calls = 0

    async def execute(self, *_args, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            return _Rows([(self.node, 0.9)])
        return _Rows(self.facet_rows)


async def test_exact_diagnosis_uses_filtered_evidence_and_no_extra_query_by_default():
    node_id = uuid.uuid4()
    node = _node(node_id)
    facet_rows = [
        (node_id, "content", 0.8),
        (node_id, "responsibility", 0.9),
        (node_id, "name", 0.9),
    ]

    diagnosed_session = _ExactSession(node, facet_rows)
    diagnosed = await VectorSearcher(
        None, diagnostics_enabled=True
    )._exact_results(diagnosed_session, [0.1] * 1024, 10, None)

    assert diagnosed[0].matched_facet == "name"
    assert diagnosed[0].score == 0.9
    assert diagnosed_session.calls == 2

    default_session = _ExactSession(node, facet_rows)
    default = await VectorSearcher(None)._exact_results(
        default_session, [0.1] * 1024, 10, None
    )

    assert default[0].matched_facet is None
    assert default_session.calls == 1
