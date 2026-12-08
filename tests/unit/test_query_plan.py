"""确定性查询计划：保留语义原文，仅提取高置信代码标识符。"""

from mem_lake.search.query_plan import build_query_plan


def test_query_plan_preserves_original_queries_and_identifier_order():
    plan = build_query_plan(
        "排查 MedicalSettlementService 的 mdtrt_id 与 medical/settlement/service.py",
        "排查 MedicalSettlementService 的 mdtrt_id 与 medical/settlement/service.py",
    )

    assert plan.semantic_query == plan.keyword_query
    assert plan.exact_terms == (
        "MedicalSettlementService",
        "mdtrt_id",
        "medical/settlement/service.py",
    )


def test_query_plan_ignores_plain_chinese_and_low_confidence_words():
    plan = build_query_plan("医保结算失败如何处理 service login", "医保 结算 失败")

    assert plan.semantic_query == "医保结算失败如何处理 service login"
    assert plan.keyword_query == "医保 结算 失败"
    assert plan.exact_terms == ()


def test_query_plan_deduplicates_and_limits_terms_without_mutating_them():
    query = "LoginService LoginService " + " ".join(
        f"ServiceName{i}Zz" for i in range(8)
    )
    plan = build_query_plan(query, query)

    assert plan.exact_terms[0] == "LoginService"
    assert len(plan.exact_terms) == 5
    assert all(term in query for term in plan.exact_terms)
