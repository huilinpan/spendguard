"""批次 4：软校验、数据质量标注、复核留痕、措辞词表加固。"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest

from spendguard.agent import ScriptedLLM, narrate, run_case
from spendguard.cases import BY_ID
from spendguard.contracts import Approval, ApprovalLog, Disposition, DocumentSet
from spendguard.match.anomaly import AnomalyCode, Severity
from spendguard.match.softcheck import (
    assess,
    business_findings,
    incomplete_findings,
    quality_findings,
    safe_load,
)
from spendguard.testing.factories import (
    invoice_amounts,
    make_contract,
    make_document_set,
    make_gr,
    make_invoice,
    make_payment,
)


# ---------------------------------------------------------------- 软校验


def test_safe_load_accepts_valid_payload() -> None:
    ds = make_document_set()
    parsed, err = safe_load(ds.model_dump(mode="json"))
    assert parsed is not None and err is None


def test_safe_load_turns_error_into_finding() -> None:
    """引用断裂（收货单订单号对不上）不该抛异常，应该变成一条可读发现。"""
    payload = make_document_set().model_dump(mode="json")
    payload["goods_receipt"]["po_no"] = "PO-WRONG"
    parsed, err = safe_load(payload)
    assert parsed is None
    assert err is not None
    assert err.code == AnomalyCode.DATA_INVALID.value
    assert err.severity is Severity.BLOCK
    assert "收货单" in err.message or "订单" in err.message


def test_safe_load_reports_field_location() -> None:
    payload = make_document_set().model_dump(mode="json")
    del payload["invoice"]["invoice_no"]
    parsed, err = safe_load(payload)
    assert parsed is None
    assert "invoice_no" in err.field_path


# ---------------------------------------------------------------- 数据质量


def test_incomplete_when_tax_rate_missing() -> None:
    ds = make_document_set(contract=make_contract(tax_rate=None))
    fields = {f.field_path for f in incomplete_findings(ds)}
    assert "contract.tax_rate" in fields


def test_incomplete_when_payee_missing() -> None:
    ds = make_document_set()
    fields = {f.field_path for f in incomplete_findings(ds)}
    assert "contract.payee_account" in fields


def test_incomplete_does_not_block() -> None:
    ds = make_document_set(contract=make_contract(tax_rate=None))
    verdict = assess(ds)
    assert verdict.can_pay is True
    assert all(f.severity is Severity.INFO for f in quality_findings(verdict))


def test_assess_keeps_business_findings() -> None:
    ds = make_document_set(invoice=make_invoice(**invoice_amounts("100000.00")))
    verdict = assess(ds)
    codes = {f.code for f in business_findings(verdict)}
    assert "amount_mismatch" in codes
    # 数据质量的提示同时存在，但不影响业务结论
    assert quality_findings(verdict)


def test_no_quality_findings_when_data_complete() -> None:
    from spendguard.contracts import PayeeAccount

    acc = PayeeAccount(bank_name="工商银行", account_no="6222020000000001", account_name="北京云启科技有限公司")
    ds = make_document_set(
        contract=make_contract(payee_account=acc),
        payment_request=make_payment(payee_account=acc),
    )
    assert incomplete_findings(ds) == []


# ---------------------------------------------------------------- 复核留痕


def _approval() -> Approval:
    return Approval(
        decided_by="张敏（财务经理）",
        decided_at=datetime.datetime(2026, 3, 16, 10, 30),
        decision=Disposition.MANUAL,
        finding_keys=("payment_term_violation@payment_request.requested_amount",),
        note="已电话核实供应商",
    )


def test_approval_log_is_append_only() -> None:
    log = ApprovalLog(case_id="W3-N001")
    newer = log.append(_approval())
    assert log.count == 0, "原对象不能被修改"
    assert newer.count == 1
    assert newer.latest().decided_by == "张敏（财务经理）"


def test_approval_summary_contains_who_and_when() -> None:
    s = _approval().summary()
    assert "张敏" in s and "2026-03-16" in s and "manual" in s


# ---------------------------------------------------------------- 措辞词表


def _blocked_result():
    case = BY_ID["W1-C06"]
    return run_case(case.document_set, case.history)


def test_synonym_affirmative_rejected() -> None:
    bad = (
        "结论：本次申请建议放行，可按正常流程处理。原因：合同要求验收，但系统中没有验收记录，"
        "付款条件也未满足，金额为 0.00，申请 120000.00。建议：转人工复核后放行。"
    )
    n = narrate(_blocked_result(), ScriptedLLM(bad))
    assert n.status == "fallback"
    assert "肯定措辞" in (n.reason or "")


def test_negated_synonym_allowed() -> None:
    good = (
        "结论：本次申请不可付款，不建议放行，需转人工复核。"
        "原因：合同要求验收，但无有效验收记录；按付款条件计算，截至审核时点应付 0.00，本次申请 120000.00。"
        "建议：补齐验收单后再提交。"
    )
    n = narrate(_blocked_result(), ScriptedLLM(good))
    assert n.status == "ok", n.reason


def test_agent_result_carries_quality_notes() -> None:
    case = BY_ID["W1-N01"]
    result = run_case(case.document_set, case.history)
    assert result.quality, "正常单子也应标出未执行的检查"
    assert all(q.code == AnomalyCode.DATA_INCOMPLETE.value for q in result.quality)
    assert "数据质量" in result.report
