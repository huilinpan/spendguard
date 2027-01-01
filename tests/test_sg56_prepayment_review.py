"""SG-56：供应商变更与付款前复查 + 拆单 20 例基线及边界重放测试。"""
from __future__ import annotations

import csv
from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path

import pytest

from payment_story import TODAY, archive, configure, decision_for, documents, review, story
from spendguard.app import approvals, http_models as schema, ingest_api, ledger, payees, supplier_risk
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.contracts import (
    Contract,
    DocumentSet,
    GoodsReceipt,
    History,
    Invoice,
    LineItem,
    Money,
    PaidRecord,
    Party,
    PaymentRequest,
    PaymentTerm,
    PaymentTrigger,
    PurchaseOrder,
    ReceiptLine,
)
from spendguard.ingest import sample
from spendguard.match.anomaly import AnomalyCode
from spendguard.match.engine import default_config, evaluate_with_coverage
from test_payees import A, B, decision, proposal

H = "c" * 64
BASELINE_CSV = (
    Path(__file__).resolve().parents[3]
    / "126-SpendGuard-新版开发规划"
    / "参考资料"
    / "拆单基线20例.csv"
)


def _split_ds(requested: str, *, contract_no: str = "C1", request_no: str = "REQ-CUR", as_of: date = date(2026, 5, 20)) -> DocumentSet:
    amt = Money.of(requested)
    buyer = Party(name="合成买方公司")
    seller = Party(name="合成供应商甲")
    eff = as_of - timedelta(days=60)
    con = Contract(
        doc_id="C", source_hash=H, issued_on=eff, contract_no=contract_no, supplier=seller, buyer=buyer,
        signed_on=eff, effective_from=eff, total_amount=Money.of("500000.00"), tax_rate=Decimal("0.13"),
        payment_terms=(PaymentTerm(seq=1, ratio=Decimal("1"), trigger=PaymentTrigger.ADVANCE),),
        requires_acceptance=False,
    )
    po = PurchaseOrder(
        doc_id="P", source_hash=H, issued_on=as_of, po_no="PO", contract_no=contract_no, supplier=seller, buyer=buyer,
        created_on=as_of, total_amount=amt,
        line_items=(LineItem(line_no=1, sku="S1", quantity=Decimal("1"), unit_price=amt),),
    )
    gr = GoodsReceipt(
        doc_id="G", source_hash=H, issued_on=as_of, gr_no="GR", po_no="PO", contract_no=contract_no, received_on=as_of,
        lines=(ReceiptLine(line_no=1, sku="S1", qty_ordered=Decimal("1"), qty_received=Decimal("1")),),
    )
    excl = Money.of((amt.amount / Decimal("1.13")).quantize(Decimal("0.01")))
    inv = Invoice(
        doc_id="I", source_hash=H, issued_on=as_of, invoice_no="INV-CUR", po_no="PO", contract_no=contract_no,
        seller=seller, buyer=buyer, amount_excl_tax=excl, tax_amount=amt - excl, amount_incl_tax=amt,
        tax_rate=Decimal("0.13"),
        line_items=(LineItem(line_no=1, sku="S1", quantity=Decimal("1"), unit_price=excl),),
    )
    req = PaymentRequest(
        doc_id="R", source_hash=H, issued_on=as_of, request_no=request_no, po_no="PO", contract_no=contract_no,
        submitted_on=as_of, invoice_nos=("INV-CUR",), requested_amount=amt,
    )
    return DocumentSet(case_id="SP", as_of=as_of, contract=con, purchase_order=po, goods_receipt=gr, invoice=inv, payment_request=req)


def _parse_history(spec_text: str, as_of: date, scenario_id: str) -> History:
    if scenario_id == "SP13":
        return History(available=False)
    if spec_text.strip() == "无":
        return History(available=True, records=())
    records = []
    for idx, chunk in enumerate(spec_text.split("/"), start=1):
        amt_s, days_s, status, sup_tag, req_tag, con_tag = [p.strip() for p in chunk.strip().split("|")]
        paid_on = as_of - timedelta(days=int(days_s))
        sup = {"same": "合成供应商甲", "other": "另一家供应商乙", "missing": ""}[sup_tag]
        req_no = "REQ-CUR" if req_tag == "self" else req_tag
        con_no = "C1" if con_tag in ("self", "c1") else con_tag.upper()
        records.append(
            PaidRecord(
                contract_no=con_no,
                request_no=req_no,
                invoice_no=f"HIST-INV-{con_no}-{req_no}",
                supplier=sup,
                amount=Money.of(amt_s),
                paid_on=paid_on,
                status=status,
            )
        )
    return History(available=True, records=tuple(records))


def test_replay_all_20_split_baseline_cases() -> None:
    """验收核心：完整重放拆单基线 20 例（SP01..SP20）。"""
    assert BASELINE_CSV.is_file(), f"缺少拆单基线文件：{BASELINE_CSV}"
    as_of = date(2026, 5, 20)
    with BASELINE_CSV.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 20
    for row in rows:
        sid = row["编号"]
        line = Decimal(row["审批线元"])
        ds = _split_ds(row["本次元"], as_of=as_of)
        hist = _parse_history(row["历史 金额|距今天数|状态|供应商|申请|合同"], as_of, sid)
        cfg = default_config().model_copy(update={"split_approval_line": line})
        verdict, checks = evaluate_with_coverage(ds, hist, cfg)
        split_check = next(c for c in checks if c.code == AnomalyCode.SPLIT_PAYMENT.value)
        split_findings = [f for f in verdict.findings if f.code == AnomalyCode.SPLIT_PAYMENT.value]
        assert split_check.status == row["拟验收覆盖"], (sid, split_check)
        assert int(bool(split_findings)) == int(row["拟验收命中"]), (sid, split_findings)
        if sid == "SP06":
            assert "在途 1200.00" in split_findings[0].message and "历史已付 0.00" in split_findings[0].message
        if sid == "SP18":
            assert "2100.00" in split_findings[0].message and "2400" not in split_findings[0].message


@pytest.mark.parametrize(
    "hist_amt,cur_amt,expected_status,expected_hit",
    [
        ("1099.99", "900.00", "checked", False),  # 1999.99 = 阈值 - 0.01
        ("1100.00", "900.00", "checked", True),   # 2000.00 = 阈值
        ("1100.01", "900.00", "checked", True),   # 2000.01 = 阈值 + 0.01
        ("500.00", "1999.99", "checked", True),   # 本笔 阈值 - 0.01 -> 适用且合计 2499.99 >= 2000
        ("500.00", "2000.00", "not_applicable", False),  # 本笔 == 阈值 -> 不适用
        ("500.00", "2000.01", "not_applicable", False),  # 本笔 == 阈值 + 0.01 -> 不适用
    ],
)
def test_split_threshold_plus_minus_one_cent(hist_amt: str, cur_amt: str, expected_status: str, expected_hit: bool) -> None:
    """验收核心：拆单阈值上下 0.01 精确边界。"""
    as_of = date(2026, 5, 20)
    ds = _split_ds(cur_amt, as_of=as_of)
    hist = History(
        available=True,
        records=(
            PaidRecord(
                contract_no="C1", request_no="R-OLD", invoice_no="I-OLD", supplier="合成供应商甲",
                amount=Money.of(hist_amt), paid_on=as_of - timedelta(days=2), status="paid",
            ),
        ),
    )
    verdict, checks = evaluate_with_coverage(ds, hist, default_config())
    sc = next(c for c in checks if c.code == AnomalyCode.SPLIT_PAYMENT.value)
    hit = any(f.code == AnomalyCode.SPLIT_PAYMENT.value for f in verdict.findings)
    assert sc.status == expected_status
    assert hit is expected_hit


def test_payee_change_between_approval_and_registration_stops_and_reaudit_succeeds() -> None:
    """验收核心：换号发生在审批与登记之间时停止登记，更新证据后可重审；不记录完整银行账号；风险线索不独自改变硬阻断。"""
    db = Database()
    try:
        users = story(db)
        configure(users, threshold="5000.00")
        op, app1, app2, cashier = users[1], users[2], users[3], users[4]

        # 登记一条供应商风险线索（仅作人工参考，不得独自制造不可解释硬阻断）
        supplier_risk.dispute(op, supplier_risk.Dispute(
            supplier=sample.SUPPLIER, contract_no="DEMO-C01", reference="DISP-56", reason="交期争议待跟进"
        ))

        key1, _, ids1 = archive(op, "6000.00")
        submitted = approvals.submit(op, approvals.Submit(report_id=key1))
        pe = submitted["prepayment_evidence"]
        assert pe["payee"]["masked"] == A.masked
        assert pe["risk_clues"]["advisory_only"] is True
        assert pe["risk_clues"]["auto_blocks_payment"] is False
        assert pe["risk_clues"]["open_count"] >= 1
        assert pe["contract_changes"]["confirmed_versions"] == ["V1.0"]
        # 绝不泄露完整银行账号
        assert A.account_no not in json.dumps(submitted, ensure_ascii=False)

        # 完成二级审批
        step1 = decision_for(app1, submitted)
        approved = decision_for(app2, step1)
        assert approved["status"] == "approved"

        # 审批通过后、登记在途前发生供应商换号并获批（A -> B）
        change_req = payees.append(op, proposal(version=2, acc=B, contract_no="DEMO-C01"))
        payees.append(app1, decision(change_req), decision=True)

        # 1. 出纳登记在途必须被停止（HTTP 409），且不写入账本
        before_ver, _, before_hist = ledger.read(cashier)
        with pytest.raises(WorkspaceError) as exc:
            ledger.reserve(cashier, key1)
        assert exc.value.status == 409
        after_ver, _, after_hist = ledger.read(cashier)
        assert (after_ver, len(after_hist.records)) == (before_ver, len(before_hist.records))

        # 2. 审批看板明确提示换号变化，且全程无完整账号泄露
        dash = approvals.dashboard(op)
        row = dash["requests"][0]
        assert row["stale_reason"]
        assert any(B.masked in msg for msg in row["prepayment_changes"])
        dumped_dash = json.dumps(dash, ensure_ascii=False)
        assert A.account_no not in dumped_dash and B.account_no not in dumped_dash

        # 3. 更新付款申请收款账户证据至新账号 B 并重审 -> 放行、重审、复批、登记成功
        ids2 = documents(op, "6000.00")
        report2 = ingest_api.audit_bundle(
            ids2, store=op, as_of=TODAY,
            payee_documents=schema.PayeeDocuments(contract=A.model_dump(), payment_request=B.model_dump()),
            budget_ref=schema.BudgetBundleRef(department="RD"),
        )
        assert report2["can_pay"] is True
        key2 = op.archive(report2, sessions=ids2)
        resub = approvals.submit(op, approvals.Submit(report_id=key2, version=approved["version"], note="已核验换号授权并更新付款账户"))
        assert resub["prepayment_evidence"]["payee"]["account_changed"] is True
        assert resub["prepayment_evidence"]["payee"]["masked"] == B.masked
        assert resub["prepayment_evidence"]["payee"]["previous_masked"] == A.masked
        assert B.account_no not in json.dumps(resub, ensure_ascii=False)

        ok2 = decision_for(app2, decision_for(app1, resub))
        assert ok2["status"] == "approved"
        reserved = ledger.reserve(cashier, key2)
        assert reserved["version"] == before_ver + 1
    finally:
        db.close()


def test_risk_clues_cannot_override_hard_payee_block() -> None:
    """边界：无风险线索或关闭线索也不能独自解除确定性收款账户阻断。"""
    db = Database()
    try:
        users = story(db)
        op = users[1]
        ids = documents(op, "6000.00")
        # 供应商仅有备案 A，付款申请使用未备案账号 B -> 确定性阻断，即使 0 条风险线索也必须阻断
        assert supplier_risk.profile(op, sample.SUPPLIER)["outstanding"] == 0
        report = ingest_api.audit_bundle(
            ids, store=op, as_of=TODAY,
            payee_documents=schema.PayeeDocuments(contract=A.model_dump(), payment_request=B.model_dump()),
            budget_ref=schema.BudgetBundleRef(department="RD"),
        )
        assert report["can_pay"] is False
        assert AnomalyCode.PAYEE_MISMATCH.value in report["actual"]
    finally:
        db.close()
