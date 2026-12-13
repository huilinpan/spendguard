"""半真实 holdout 的回归测试。

真实合同侧只保留"人工核定过的字段"，所以这些测试是**数据契约**级别的：
一旦有人改了标注或构造逻辑，检出率和证据页码会立刻红。
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from spendguard.agent import run_case
from spendguard.cases.realhold import build_base, build_cases, load
from spendguard.match.anomaly import AnomalyCode
from spendguard.match.engine import evaluate

CASES = build_cases()
CONTRACTS = {c.id: c for c in load()}


def test_three_real_contracts() -> None:
    assert len(CONTRACTS) == 3
    assert {c.source_pdf for c in CONTRACTS.values()} == {
        "fujian_frame_goods.pdf",
        "sichuan_chengdu_lease.pdf",
        "sichuan_scgov_lease.pdf",
    }


def test_case_count_is_45() -> None:
    # 3 份合同 ×（1 基线 + 14 类注入），税率类跳过
    assert len(CASES) == 45


def test_injected_history_is_known_at_review_time() -> None:
    for case in CASES:
        for record in case.history.records:
            assert case.ds.contract.signed_on <= record.paid_on <= case.ds.as_of, case.case_id


def test_real_amounts_are_preserved() -> None:
    """真实金额必须原样进入单据，不能被四舍五入成整数。"""
    rc = CONTRACTS["RC-02"]
    ds, _ = build_base(rc, "X")
    assert ds.contract.total_amount.amount == Decimal("4687000.00")
    assert ds.invoice.amount_incl_tax.amount == Decimal("4687000.00")
    rc3 = CONTRACTS["RC-03"]
    ds3, _ = build_base(rc3, "Y")
    assert ds3.contract.total_amount.amount == Decimal("1020000.00")  # 2026-12-12 修正：997,000 是明细行单价


def test_clause_text_and_page_come_from_real_pdf() -> None:
    rc = CONTRACTS["RC-01"]
    ds, _ = build_base(rc, "X")
    clause = ds.contract.clause("3.2")
    assert clause is not None
    assert clause.page == 3
    assert "按项目实际勾选填写" in clause.text


@pytest.mark.parametrize("case", CASES, ids=[c.case_id for c in CASES])
def test_detection_matches_ground_truth(case) -> None:
    got = {f.code for f in evaluate(case.ds, case.history).findings}
    expected = {c.value for c in case.codes} or {"normal"}
    assert got == expected, case.case_id


def test_baselines_have_no_findings() -> None:
    for case in CASES:
        if case.codes:
            continue
        got = {f.code for f in evaluate(case.ds, case.history).findings} - {"normal"}
        assert not got, case.case_id


CLAUSE_CASES = [
    c
    for c in CASES
    if c.codes
    and c.codes[0]
    in {
        AnomalyCode.AMOUNT_MISMATCH,
        AnomalyCode.CUMULATIVE_OVER_CONTRACT,
        AnomalyCode.PAYMENT_TERM_VIOLATION,
        AnomalyCode.MISSING_ACCEPTANCE,
    }
]


@pytest.mark.parametrize("case", CLAUSE_CASES, ids=[c.case_id for c in CLAUSE_CASES])
def test_evidence_points_to_real_clause_page(case) -> None:
    rc = CONTRACTS[case.case_id.split("-")[0] + "-" + case.case_id.split("-")[1]]
    result = run_case(case.ds, case.history)
    want = rc.payment_page
    if case.codes[0] is AnomalyCode.MISSING_ACCEPTANCE:
        want = next(c.page for c in rc.clauses if c.kind.value == "acceptance")
    assert any(e.page == want for e in result.evidence), [
        (e.ref, e.page) for e in result.evidence
    ]
