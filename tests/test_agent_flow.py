"""端到端：30 条用例走完整状态图，结论必须与 W1 的期望一致。

W2 的验收标准：
1. 30/30 端到端通过；
2. 每条运行都有审计，且没有失败调用；
3. 无异常用例不进入取证节点（状态图分支正确）；
4. 预算耗尽时抛错，不是静默降级。
"""

from __future__ import annotations

import pytest

from spendguard.agent import Budget, BudgetExceeded, run_case
from spendguard.cases import ALL_CASES
from spendguard.contracts import Disposition, Severity
from spendguard.match.anomaly import AnomalyCode


@pytest.mark.parametrize("case", ALL_CASES, ids=[c.case_id for c in ALL_CASES])
def test_end_to_end_codes_match(case) -> None:
    result = run_case(case.document_set, case.history)
    assert result.codes == {c.value for c in case.expected_codes}, case.case_id


@pytest.mark.parametrize("case", ALL_CASES, ids=[c.case_id for c in ALL_CASES])
def test_end_to_end_blocking_matches(case) -> None:
    result = run_case(case.document_set, case.history)
    assert result.can_pay is (not case.expected_blocking), case.case_id


@pytest.mark.parametrize("case", ALL_CASES, ids=[c.case_id for c in ALL_CASES])
def test_every_run_is_audited(case) -> None:
    result = run_case(case.document_set, case.history)
    assert result.audit, case.case_id
    assert all(row["ok"] for row in result.audit), case.case_id


def test_all_30_pass_end_to_end() -> None:
    failures = []
    for case in ALL_CASES:
        result = run_case(case.document_set, case.history)
        if result.codes != {c.value for c in case.expected_codes}:
            failures.append(case.case_id)
        if result.can_pay is case.expected_blocking:
            failures.append(f"{case.case_id}(blocking)")
    assert not failures, failures


# ---------------------------------------------------------------- 状态图行为


def test_normal_case_skips_collect_node() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-N01")
    result = run_case(case.document_set, case.history)
    assert result.steps == ("intake", "scan", "decide", "commit")
    assert result.evidence == ()


def test_anomaly_case_enters_collect_node() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-S11")
    result = run_case(case.document_set, case.history)
    assert "collect" in result.steps
    assert result.evidence, "付款条件异常应引出合同条款作为依据"


def test_collect_attaches_clause_evidence_with_page() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-S01")
    result = run_case(case.document_set, case.history)
    # 供应商不一致没有条款类型，因此允许无证据；换个有条款类型的用例验证页码
    case2 = next(c for c in ALL_CASES if c.case_id == "W1-C06")
    result2 = run_case(case2.document_set, case2.history)
    assert result2.evidence
    assert any(e.page for e in result2.evidence)


def test_report_contains_verdict_and_blockers() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-C03")
    result = run_case(case.document_set, case.history)
    assert "不可付款" in result.report
    assert "qty_mismatch" in result.report
    assert "amount_mismatch" in result.report


def test_report_keeps_numbers_from_engine() -> None:
    """工具层曾经漏传 expected/actual，导致报告里数字变成破折号。"""
    case = next(c for c in ALL_CASES if c.case_id == "W1-C06")
    result = run_case(case.document_set, case.history)
    assert "0.00" in result.report
    assert "120000.00" in result.report
    term = next(f for f in result.findings if f.code == "payment_term_violation")
    assert term.expected == "0.00"
    assert term.actual == "120000.00"


def test_pass_case_report_says_can_pay() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-N01")
    result = run_case(case.document_set, case.history)
    assert "可付款" in result.report
    assert result.disposition is Disposition.PASS


def test_remediable_case_disposition() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-S06")
    result = run_case(case.document_set, case.history)
    assert result.disposition is Disposition.REMEDIATE


def test_duplicate_case_disposition_is_reject() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-S05")
    result = run_case(case.document_set, case.history)
    assert result.disposition is Disposition.REJECT


def test_warn_only_case_is_payable() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-B01")
    result = run_case(case.document_set, case.history)
    assert result.can_pay
    assert any(f.severity is Severity.WARN for f in result.findings)


# ---------------------------------------------------------------- 治理


def test_budget_exhaustion_raises() -> None:
    # C06 需要 3 次调用（run_match + 两条 get_clause），预算给 1 必然爆
    case = next(c for c in ALL_CASES if c.case_id == "W1-C06")
    with pytest.raises(BudgetExceeded):
        run_case(case.document_set, case.history, budget=Budget(max_calls=1))


def test_restricted_whitelist_blocks_matching() -> None:
    """如果流程里不给 run_match，Agent 就该失败——而不是"换个办法绕过去"。"""
    from spendguard.agent import ToolDenied

    case = next(c for c in ALL_CASES if c.case_id == "W1-N01")
    with pytest.raises(ToolDenied):
        run_case(case.document_set, case.history, allowed=frozenset({"get_clause"}))


def test_run_is_deterministic() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-C04")
    codes = [{f.code for f in run_case(case.document_set, case.history).findings} for _ in range(3)]
    assert codes[0] == codes[1] == codes[2]


def test_normal_finding_uses_info_severity() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-N01")
    result = run_case(case.document_set, case.history)
    only = result.findings[0]
    assert only.code == AnomalyCode.NORMAL.value
    assert only.severity is Severity.INFO
