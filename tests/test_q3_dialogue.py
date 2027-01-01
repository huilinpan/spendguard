"""Q3. Compare the scoped assistant to the local dashboard and its original rows."""
from decimal import Decimal

import pytest

from spendguard.app.studio_data import DEPTS
from test_l_studio import ROOT, boot
from test_m_copilot import answer, base, c, facts, proof, run


@pytest.mark.parametrize("dept", ("", *DEPTS))
def test_ask_from_chart_across_calendar(c, dept):
    snapshot = c.get(ROOT, params={"dept": dept}).json()
    for cell in snapshot["months"]:
        key = cell["month"]
        query = f"{dept or '全公司'} {int(key)} 月收支"
        result = answer(c, query, dept=dept)
        assert result["scope"] == f"{dept or '全公司'} · 2026-{key}"
        assert not result["followup"] and result["calls"] == 1
        assert facts(result) == {"income": cell["income"], "cost": cell["cost"],
            "net": str(Decimal(cell["income"]) - Decimal(cell["cost"]))}
        rows = c.get(ROOT+"/rows", params=dict(revision=snapshot["revision"], dept=dept,
                                              kind="flows", month=key)).json()
        evidence = proof(c, result, "net")
        assert evidence["value"] == rows["total"] and evidence["count"] == rows["count"]
        assert evidence["rows"] == rows["rows"]


@pytest.mark.parametrize(("question", "keys"), [
    ("这个月的净流入是多少？", {"income", "cost", "net"}),
    ("应付和在途分别是多少？", {"ap", "pending"}),
    ("近三个月单笔达线的申请有哪些？", {"risks", "flagged"}),
    ("近三个月有哪些超发票余额的申请？", {"risks", "flagged"}),
    ("12月末应收款是多少？", {"ar"}),
    ("近三个月的实付支出是多少？", {"income", "cost", "net"}),
])
def test_alternate_examples_are_traceable(c, question, keys):
    result = answer(c, question)
    assert set(facts(result)) == keys
    for item in result["facts"]:
        row = proof(c, result, item["metric_key"])
        assert row["digest"] == item["evidence_digest"]
        assert row["count"] == item["count"] and row["value"] == item["value"]
        if item["metric_key"] == "risks":
            category = "large" if "单笔" in question else "excess"
            assert row["count"] == 10 and all(r["category"] == category for r in row["rows"])


def test_branch_after_unrelated_question(c):
    first = answer(c, "最近三个月有哪些疑似拆单？")
    second = answer(c, "本月收支", first["run"])
    branch = answer(c, "那技术研发部呢？", first["run"])
    assert branch["followup"] and branch["scope"] == "技术研发 · 2026-10 至 12 月"
    assert set(facts(branch)) == {"risks", "flagged"}
    assert set(facts(answer(c, "那技术研发部呢？", second["run"]))) == {"income", "cost", "net"}
    original = answer(c, "那全公司呢？", branch["run"])
    assert facts(original) == facts(first)
    empty = answer(c, "那11月呢？", branch["run"])
    assert facts(empty)["risks"] == "0" and proof(c, empty, "risks")["rows"] == []
    isolated = answer(c, "本月收支")
    assert isolated["scope"] == "全公司 · 2026-12" and not isolated["followup"]
    assert boot(c) == c.snap


def test_current_filter_applies_to_old_runs(c):
    first = answer(c, "本月收支", dept="市场营销")
    for dept in ("", "技术研发"):
        stop, = run(c, "那11月呢？", first["run"], dept=dept)
        assert stop["event"] == "refused" and stop["calls"] == 0 and "facts" not in stop
    valid = answer(c, "那11月呢？", first["run"], dept="市场营销")
    assert valid["scope"] == "市场营销 · 2026-11"
    assert all(r["dept"] == "市场营销" for r in proof(c, valid, "income")["rows"])


def test_forecast_source_and_scenario_remain_distinct(c):
    base_result = answer(c, "未来30天基准预测")
    scenario = answer(c, "如果回款下降30%呢？", base_result["run"])
    for event in [base_result, scenario]:
        values = facts(event)
        assert {f["metric_key"] for f in event["facts"] if f["estimate"]} == {
            "expected_in", "expected_out", "projected"}
        assert Decimal(values["projected"]) == (Decimal(values["cash"]) +
            Decimal(values["expected_in"]) - Decimal(values["expected_out"]))
        assert event["assumptions"] and proof(c, event, "projected")["value"] == values["projected"]
    assert Decimal(facts(scenario)["projected"]) < Decimal(facts(base_result)["projected"])
    assert facts(scenario)["cash"] == facts(base_result)["cash"]
