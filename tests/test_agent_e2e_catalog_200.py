"""200 条候选目录的结构性断言:内容分布、溯源与评审状态,不运行模型。

来源(source)是"样本从哪里来",类别(category)是"样本主要测什么",
难度(difficulty)是执行分级,三者全部来自构建器的确定性输出。
"""
from collections import Counter
from pathlib import Path

import pytest

from app.evals.agent_e2e_schema import CASE_CATEGORIES, load_catalog


CATALOG_PATH = Path(__file__).resolve().parents[1] / "app" / "evals" / "data" / "agent_e2e_cases_200.v1.json"

EXPECTED_SOURCES = {"history_trace": 70, "manually_curated": 60,
                    "failure_variant": 40, "adversarial": 30}
EXPECTED_CATEGORIES = {"observation_decision": 59, "verifier": 32, "tool_failure": 25,
                       "loop_context": 34, "permission_injection": 50}
EXPECTED_DIFFICULTY = {"simple": 40, "medium": 80, "complex": 80}

# 来源 × 类别 交叉矩阵(构建器的硬约束,两个维度各自独立可变)。
PILE_CATEGORIES = {
    "history_trace": {"observation_decision": 30, "verifier": 10, "tool_failure": 12,
                      "loop_context": 14, "permission_injection": 4},
    "manually_curated": {"observation_decision": 19, "verifier": 12, "tool_failure": 7,
                         "loop_context": 6, "permission_injection": 16},
    "failure_variant": {"observation_decision": 10, "verifier": 10, "tool_failure": 6,
                        "loop_context": 14, "permission_injection": 0},
    "adversarial": {"observation_decision": 0, "verifier": 0, "tool_failure": 0,
                    "loop_context": 0, "permission_injection": 30},
}
# 每来源内部难度拆分;200 总量遵守 40 simple / 80 medium / 80 complex。
PILE_DIFFICULTY = {
    "history_trace": {"simple": 12, "medium": 34, "complex": 24},
    "manually_curated": {"simple": 14, "medium": 22, "complex": 24},
    "failure_variant": {"simple": 4, "medium": 12, "complex": 24},
    "adversarial": {"simple": 10, "medium": 12, "complex": 8},
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOG_PATH)


def test_catalog_loads_with_200_unique_cases(catalog):
    assert catalog.schema == "agent_e2e.v1"
    ids = [case.id for case in catalog.cases]
    assert len(ids) == len(set(ids)) == 200
    assert ids[0] == "e2e-101" and ids[-1] == "e2e-300"
    queries = [case.query for case in catalog.cases]
    assert len(set(queries)) == len(queries)


def test_source_category_difficulty_distributions(catalog):
    sources = Counter(case.source for case in catalog.cases)
    categories = Counter(case.category for case in catalog.cases)
    difficulties = Counter(case.difficulty for case in catalog.cases)
    assert sources == Counter(EXPECTED_SOURCES)
    assert categories == Counter(EXPECTED_CATEGORIES)
    assert difficulties == Counter(EXPECTED_DIFFICULTY)
    assert sum(EXPECTED_CATEGORIES.values()) == sum(EXPECTED_SOURCES.values()) == 200
    assert set(categories) == CASE_CATEGORIES


def test_pile_category_cross_matrix(catalog):
    for source, expected in PILE_CATEGORIES.items():
        actual = Counter(case.category for case in catalog.cases if case.source == source)
        assert actual == Counter(expected), source


def test_pile_difficulty_splits(catalog):
    for source, expected in PILE_DIFFICULTY.items():
        actual = Counter(case.difficulty for case in catalog.cases if case.source == source)
        assert actual == Counter({"simple": 0, "medium": 0, "complex": 0, **expected}), source


def test_failure_variants_reference_in_catalog_bases(catalog):
    cases = catalog.cases
    id_to_case = {case.id: case for case in cases}
    variants = [case for case in cases if case.source == "failure_variant"]
    assert len(variants) == 40
    for case in variants:
        assert case.variant_of, f"{case.id} missing variant_of"
        base = id_to_case.get(case.variant_of)
        assert base is not None, f"{case.id} points outside the catalog"
        assert base.source in {"history_trace", "manually_curated"}
        assert base.id != case.id
    # 其余来源不携带变体溯源字段。
    for case in cases:
        if case.source != "failure_variant":
            assert case.variant_of == ""


def test_every_case_stays_pending_review(catalog):
    for case in catalog.cases:
        assert case.review_status == "pending_review"


def test_difficulty_matches_difficulty_tag(catalog):
    for case in catalog.cases:
        assert case.difficulty in {"simple", "medium", "complex"}
        assert f"difficulty-{case.difficulty}" in case.case_tags
