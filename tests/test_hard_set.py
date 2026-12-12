"""难取证数据集测试：数据完整性 + 区分度。

这套数据的存在意义是"让取证指标有区分度"，
所以最重要的一条测试是：**简单基线必须明显低于满分**。
如果哪天它也变成 100%，说明数据退化了。
"""

from __future__ import annotations

import hashlib
import json

import pytest

from spendguard.agents.auditor import RuleAuditor, list_clauses
from spendguard.agents.pipeline import Pipeline
from spendguard.app import api
from spendguard.cases.hard_contracts import TEMPLATES, build_hard_cases, verify

HARD = api.HARD_CASES
MANIFEST = api.ROOT / "data" / "eval" / "hard_cases.manifest.json"


def _rows() -> list[dict]:
    return [json.loads(line) for line in HARD.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------- 数据完整性


def test_hard_dataset_is_frozen() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["count"] == len(_rows()) == 36
    assert hashlib.sha256(HARD.read_bytes()).hexdigest() == manifest["sha256"], "数据集被改过"


def test_every_case_triggers_its_anomaly() -> None:
    verify(build_hard_cases())  # 不抛异常即通过


def test_each_template_has_12_clauses_and_duplicates() -> None:
    for template in TEMPLATES:
        assert len(template.clauses) == 12
        kinds = [c.kind.value for c in template.clauses]
        for kind in ("payment", "delivery", "acceptance", "invoice"):
            assert kinds.count(kind) >= 2, f"{template.name} 的 {kind} 只有一条，取证会退化成查表"


def test_templates_have_different_clause_numbers() -> None:
    """三套模板的条款编号必须不同——否则模型会背编号而不是理解条款。"""
    def numbers(template) -> set[str]:
        return {c.clause_no for c in template.clauses}

    assert numbers(TEMPLATES[0]) != numbers(TEMPLATES[1])
    assert numbers(TEMPLATES[0]) != numbers(TEMPLATES[2])


def test_gold_clause_exists_in_each_template() -> None:
    for row in _rows():
        ds, _ = api.load_documents(row["case_id"])
        numbers = {c.clause_no for c in ds.contract.clauses}
        assert row["gold_clause"] in numbers, f"{row['case_id']} 的 gold 条款不在合同里"


def test_gold_rationale_present() -> None:
    for row in _rows():
        assert row["rationale"], "gold 必须写明为什么是这一条"


def test_case_distribution_is_balanced() -> None:
    rows = _rows()
    by_code: dict[str, int] = {}
    by_template: dict[str, int] = {}
    for row in rows:
        by_code[row["codes"][0]] = by_code.get(row["codes"][0], 0) + 1
        by_template[row["template"]] = by_template.get(row["template"], 0) + 1
    assert set(by_code.values()) == {9}
    assert set(by_template.values()) == {12}


# ---------------------------------------------------------------- 可加载


def test_api_can_load_hard_case() -> None:
    ds, _ = api.load_documents("HC-001")
    assert ds.case_id == "HC-001"
    case = api.get_case("HC-001")
    assert case["can_pay"] is False


def test_w3_case_list_unchanged() -> None:
    """难取证数据不能污染审核台列出的 150 条。"""
    assert len(api.list_cases()) == 150


# ---------------------------------------------------------------- 区分度


def test_simple_baseline_is_not_perfect() -> None:
    """规则 Auditor 只会取"该类型第一条"，在这套数据上必须明显低于满分。"""
    rows = _rows()
    hits = sum(1 for row in rows if row["gold_clause"] in RuleAuditor().audit(row["case_id"]).cited_clauses)
    rate = hits / len(rows)
    assert rate == pytest.approx(15 / 36), f"基线精确命中率变了：{rate:.1%}，数据集可能退化"
    assert rate < 0.6, "如果基线也能过 60%，说明这套数据不够难"


def test_baseline_varies_by_template() -> None:
    """T2 里正确条款排在前面，基线应该明显更好——这证明"顺序"确实被模型/规则利用了。"""
    rows = _rows()
    by_template: dict[str, list[int]] = {}
    for row in rows:
        hit = row["gold_clause"] in RuleAuditor().audit(row["case_id"]).cited_clauses
        slot = by_template.setdefault(row["template"], [0, 0])
        slot[1] += 1
        slot[0] += 1 if hit else 0
    assert by_template["T2"][0] > by_template["T1"][0]
    assert by_template["T2"][0] > by_template["T3"][0]


def test_kind_coverage_stays_high() -> None:
    """宽松口径（类型对不对）基线仍然满分——难度在"选哪一条"，不在"选哪类"。"""
    rows = _rows()
    ok = 0
    for row in rows:
        kinds = {o.clause_no: o.kind for o in list_clauses(row["case_id"])}
        report = RuleAuditor().audit(row["case_id"])
        ok += 1 if kinds[row["gold_clause"]] in {kinds.get(no) for no in report.cited_clauses} else 0
    assert ok / len(rows) == 1.0


def test_pipeline_reaches_audit_for_hard_cases() -> None:
    result = Pipeline().run("HC-001")
    assert result.report is not None, "规则 Planner 不该把这类用例分流掉"
