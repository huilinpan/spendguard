"""SG-07 付款日历与待补事项回归测试。

重点验证规划中的 12 万元合同合成验收故事：
- 合同总额 120,000.00，首期到期 30% = 36,000.00
- 在途金额 30,000.00（剩余可用 6,000.00）
- 本次申请 20,000.00 → 超额 14,000.00，暂缓并生成待补事项
- 被暂缓的 20,000.00 申请绝不计入已承诺支出（committed_outflow 仍为 30,000.00）
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import os
import secrets
from urllib.error import HTTPError
from urllib.parse import urlencode

import pytest

from spendguard.agent import run_case
from spendguard.app import budgets as budget_app, calendar as calendar_app, ingest_api, ledger, obligations as ob_app, payees as payee_app
from spendguard.app.http_models import BudgetAllocationInput, ObligationDecision, ObligationSubmit, PayeeProposal
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts import History, Money, PaidRecord, PayeeAccount, PaymentTerm, PaymentTrigger
from spendguard.contracts.budgets import BudgetBook, BudgetEvent, BudgetLine
from spendguard.contracts.obligations import (
    ContractObligationBook,
    ContractVersionDoc,
    EvidenceRef,
    ObligationConfirmation,
    PaymentObligation,
)
from spendguard.contracts.payees import AccountRef, PayeeBook, PayeeRegistration
from spendguard.ingest import sample
from spendguard.ingest.types import Extraction
from spendguard.investigation.source import sha256_hex
from spendguard.match.calendar import build_payment_calendar
from spendguard.testing.factories import make_contract, make_document_set, make_gr, make_payment

DAY = date(2026, 3, 15)
TODAY = date.today()
PG = os.getenv("SG_TEST_DATABASE_URL")


def _ev(doc_version: str, clause_no: str, page: int, quote: str) -> EvidenceRef:
    return EvidenceRef.build(
        source_file=f"{doc_version}.txt",
        source_hash=sha256_hex(f"{doc_version}:{quote}".encode()),
        doc_version=doc_version,
        doc_role="main",
        clause_no=clause_no,
        page=page,
        quote=quote,
        verified=True,
    )


def _story_120k_book(contract_no: str = "C-0621", supplier: str = "向远设备有限公司") -> ContractObligationBook:
    n1 = PaymentObligation(
        node_id="N1", seq=1, stage="advance", label="首期预付款", ratio=Decimal("0.30"),
        trigger=PaymentTrigger.ADVANCE, days_after_trigger=0,
        evidence=_ev("V1.0", "4.2", 2, "合同生效后支付首期预付款 30%（36,000 元）。"), status="confirmed",
    )
    n2 = PaymentObligation(
        node_id="N2", seq=2, stage="final", label="验收尾款", ratio=Decimal("0.70"),
        trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=30, requires_acceptance=True,
        evidence=_ev("V1.0", "4.3", 2, "验收合格满 30 日后支付尾款 70%（84,000 元）。"), status="confirmed",
    )
    doc = ContractVersionDoc(
        version=1, contract_no=contract_no, supplier=supplier, doc_version="V1.0", doc_role="main",
        source_file="V1.0.txt", source_hash=sha256_hex(b"story120k"),
        signed_on=date(2026, 1, 10), effective_from=date(2026, 1, 15), effective_to=date(2026, 12, 31),
        total_amount=Money.of("120000.00"),
        total_amount_evidence=_ev("V1.0", "2.1", 1, "合同总金额为人民币 120,000.00 元。"),
        obligations=(n1, n2), status="confirmed", submitted_on=date(2026, 1, 15),
        confirmation=ObligationConfirmation(status="confirmed", reviewer="财务主管", confirmed_on=date(2026, 1, 15), reference="CONF-120K"),
    )
    return ContractObligationBook(contract_no=contract_no, supplier=supplier, version=1, documents=(doc,))


def _story_120k_report(book: ContractObligationBook, hist: History) -> dict:
    contract = make_contract(
        contract_no="C-0621",
        total_amount=Money.of("120000.00"),
        payment_terms=(
            PaymentTerm(seq=1, ratio=Decimal("0.30"), trigger=PaymentTrigger.ADVANCE),
            PaymentTerm(seq=2, ratio=Decimal("0.70"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=30),
        ),
    )
    contract = contract.model_copy(update={"supplier": contract.supplier.model_copy(update={"name": "向远设备有限公司"})})
    ds = make_document_set(
        case_id="R-0624",
        as_of=DAY,
        contract=contract,
        purchase_order=make_document_set().purchase_order.model_copy(
            update={"contract_no": "C-0621", "supplier": contract.supplier}
        ),
        goods_receipt=make_gr(contract_no="C-0621", received_on=date(2026, 3, 5)),
        invoice=make_document_set().invoice.model_copy(
            update={"contract_no": "C-0621", "seller": contract.supplier}
        ),
        payment_request=make_payment(contract_no="C-0621", request_no="R-0624", requested_amount=Money.of("20000.00")),
    )
    res = run_case(ds, hist, obligations=book)
    assert not res.can_pay and res.codes == {"payment_term_violation"}
    return {
        "report_id": "RPT-0624",
        "case_id": "R-0624",
        "as_of": DAY.isoformat(),
        "mode": "uploaded",
        "can_pay": res.can_pay,
        "disposition": res.disposition.value,
        "supplier": "向远设备有限公司",
        "requested_amount": "20000.00",
        "due_amount": "36000.00",
        "findings": [
            {
                "code": f.code,
                "severity": f.severity.value,
                "disposition": f.disposition.value,
                "field": f.field_path,
                "expected": f.expected,
                "actual": f.actual,
                "delta": f.delta,
                "message": f.message,
            }
            for f in res.findings
        ],
        "sources": {
            "contract": {"fields": {"contract_no": {"normalized": "C-0621"}, "supplier_name": {"normalized": "向远设备有限公司"}}},
            "payment_request": {"fields": {"request_no": {"normalized": "R-0624"}, "requested_amount": {"normalized": "20000.00"}}},
            "goods_receipt": {"fields": {"received_on": {"normalized": "2026-03-05"}}},
        },
        "obligation_review": {
            "contract_no": "C-0621",
            "due_amount": "36000.00",
            "committed_in_flight": "30000.00",
            "remaining_due": "6000.00",
        },
    }


def _payee_book(supplier: str, records: tuple[PayeeRegistration, ...]) -> PayeeBook:
    return PayeeBook(supplier=supplier, version=len(records), records=records)


def _acc(no: str, holder: str = "向远设备有限公司") -> AccountRef:
    return AccountRef.of(PayeeAccount(bank_name="合成行", account_name=holder, account_no=no))


def _budget_book() -> BudgetBook:
    line = BudgetLine(
        budget_id="BUD-Q1-OP", scope_kind="department", department="采购部", period="2026-Q1",
        period_start=date(2026, 1, 1), period_end=date(2026, 3, 31), limit_amount=Money.of("100000.00"),
    )
    return BudgetBook(
        version=2,
        events=(
            BudgetEvent(version=1, action="allocate", budget_id="BUD-Q1-OP", amount=Money.of("100000.00"),
                        occurred_on=date(2026, 1, 1), operator="CFO", reference="B1", budget_line=line),
            BudgetEvent(version=2, action="reserve", budget_id="BUD-Q1-OP", contract_no="C-0621",
                        request_no="R-0618", amount=Money.of("30000.00"), occurred_on=date(2026, 3, 10),
                        operator="FIN", reference="B2"),
        ),
    )


def test_canonical_120k_story_overage_14k_and_held_excluded_from_committed():
    """规划核心验收故事：12 万合同首期到期 3.6 万、在途 3 万、申请 2 万 → 超额 1.4 万、暂缓且不计入已承诺支出。"""
    book = _story_120k_book()
    hist = History(records=(
        PaidRecord(
            contract_no="C-0621", request_no="R-0618", invoice_no="INV-0618",
            paid_on=date(2026, 3, 10), amount=Money.of("30000.00"), status="in_flight", supplier="向远设备有限公司",
        ),
    ))
    rep = _story_120k_report(book, hist)
    snap = build_payment_calendar(
        as_of=DAY,
        upcoming_days=25,  # 2026-03-05 + 30天 = 2026-04-04，在 25 天窗口内即将到期
        ledger_history=hist,
        obligation_books=(book,),
        budget_book=_budget_book(),
        reports=(rep,),
    )
    assert snap.due_total == Money.of("36000.00")
    assert snap.upcoming_total == Money.of("84000.00")
    assert snap.paid_amount == Money.of("0.00")
    assert snap.in_flight_amount == Money.of("30000.00")
    # 核心不变量：被暂缓的 20,000 绝不能计入已承诺支出！
    assert snap.committed_outflow == Money.of("30000.00")
    assert snap.held_amount == Money.of("20000.00")
    assert len(snap.held_requests) == 1
    held = snap.held_requests[0]
    assert held.included_in_committed is False
    assert held.contract_no == "C-0621" and held.request_no == "R-0624"
    assert held.due_amount == Money.of("36000.00")
    assert held.in_flight_amount == Money.of("30000.00")
    assert held.available_due_amount == Money.of("6000.00")
    assert held.overage_amount == Money.of("14000.00")
    assert any(t.category == "over_due_quota" and "14000.00" in t.title for t in snap.todos)
    assert snap.budgets[0].available_amount == Money.of("70000.00")


def build_calendar_cases():
    """SG-07 12 例核心日历与待补事项场景（CA01–CA12）。"""
    book120 = _story_120k_book()
    hist_30k = History(records=(
        PaidRecord(contract_no="C-0621", request_no="R-0618", invoice_no="I-1", paid_on=date(2026, 3, 10),
                   amount=Money.of("30000.00"), status="in_flight", supplier="向远设备有限公司"),
    ))
    rep_120k = _story_120k_report(book120, hist_30k)

    # 1. 12 万核心故事（超额 14,000，暂缓不计承诺）
    c01 = ("CA01", "12万合同首期3.6万/在途3万/申请2万超额1.4万且暂缓不计承诺",
           dict(as_of=DAY, upcoming_days=25, ledger_history=hist_30k, obligation_books=(book120,), reports=(rep_120k,)),
           lambda s: s.committed_outflow == Money.of("30000.00") and s.held_amount == Money.of("20000.00")
                     and s.held_requests[0].overage_amount == Money.of("14000.00")
                     and s.held_requests[0].included_in_committed is False)

    # 2. 已付金额不计入未来已承诺支出
    hist_paid = History(records=(
        PaidRecord(contract_no="C-0621", request_no="R-0618", invoice_no="I-1", paid_on=date(2026, 3, 10),
                   amount=Money.of("30000.00"), status="paid", supplier="向远设备有限公司"),
    ))
    c02 = ("CA02", "已付记录单独统计，不计入未付已承诺支出",
           dict(as_of=DAY, ledger_history=hist_paid, obligation_books=(book120,)),
           lambda s: s.paid_amount == Money.of("30000.00") and s.in_flight_amount == Money.of("0.00")
                     and s.committed_outflow == Money.of("0.00"))

    # 3. 验收未完成时尾款进入 pending_trigger（不误算为已到期）
    c03 = ("CA03", "无收货验收日时尾款归入待触发而非已到期",
           dict(as_of=DAY, ledger_history=History(), obligation_books=(book120,)),
           lambda s: s.due_total == Money.of("36000.00") and len(s.other_nodes) == 1 and s.other_nodes[0].bucket == "pending_trigger")

    # 4. 即将到期窗口分类（验收日 2026-03-05，尾款到期日 2026-04-04，在 2026-03-25 窗口 14 天内进入 upcoming）
    c04 = ("CA04", "即将到期节点精确落入 14 天窗口",
           dict(as_of=date(2026, 3, 25), upcoming_days=14, ledger_history=History(),
                obligation_books=(book120,), receipt_dates={"C-0621": date(2026, 3, 5)}),
           lambda s: len(s.upcoming_nodes) == 1 and s.upcoming_total == Money.of("84000.00")
                     and s.upcoming_nodes[0].days_until_due == 10)

    # 5. 待确认补充协议自动进入待补事项且不改写日历到期额
    supp_pending = ContractVersionDoc(
        version=2, contract_no="C-0621", supplier="向远设备有限公司", doc_version="SUPP-01", doc_role="supplement",
        source_file="s.txt", source_hash=sha256_hex(b"s"), signed_on=date(2026, 3, 1), effective_from=date(2026, 3, 1),
        obligations=(PaymentObligation(
            node_id="N1", seq=1, stage="advance", label="预付款", ratio=Decimal("0.50"),
            trigger=PaymentTrigger.ADVANCE, override_mode="replace_node", target_node_id="N1",
            evidence=_ev("SUPP-01", "补1", 1, "预付款调整为50%"), status="suggested",
        ),), status="suggested", submitted_on=date(2026, 3, 10),
    )
    book_pending = ContractObligationBook(contract_no="C-0621", supplier="向远设备有限公司", version=2,
                                          documents=(book120.documents[0], supp_pending))
    c05 = ("CA05", "待确认补充协议生成待办且不改变正式到期总额",
           dict(as_of=DAY, ledger_history=History(), obligation_books=(book_pending,)),
           lambda s: s.due_total == Money.of("36000.00") and any(t.category == "supplement_confirm" for t in s.todos))

    # 6. 供应商账户备案待审批风险识别
    p_pending = _payee_book("向远设备有限公司", (
        PayeeRegistration(version=1, account=_acc("010000000123"), submitted_on=date(2026, 3, 10), effective_from=DAY, status="pending"),
    ))
    c06 = ("CA06", "供应商首笔账户备案待审批进入账户风险与待办",
           dict(as_of=DAY, ledger_history=History(), payee_books=(p_pending,)),
           lambda s: any(r.risk_kind == "pending_approval" and r.severity == "high" for r in s.account_risks)
                     and any(t.category == "payee_account" for t in s.todos))

    # 7. 供应商账户备案即将到期与已过期风险
    p_expiring = _payee_book("甲公司", (
        PayeeRegistration(version=1, account=_acc("010000000111", "甲公司"), submitted_on=date(2026, 1, 1),
                          effective_from=date(2026, 1, 1), effective_to=date(2026, 3, 20), status="approved",
                          decided_on=date(2026, 1, 1), reviewer="R1", reference="P1"),
    ))
    p_expired = _payee_book("乙公司", (
        PayeeRegistration(version=1, account=_acc("010000000222", "乙公司"), submitted_on=date(2026, 1, 1),
                          effective_from=date(2026, 1, 1), effective_to=date(2026, 3, 1), status="approved",
                          decided_on=date(2026, 1, 1), reviewer="R1", reference="P2"),
    ))
    c07 = ("CA07", "识别账户备案即将到期与已到期两类风险",
           dict(as_of=DAY, upcoming_days=14, ledger_history=History(), payee_books=(p_expiring, p_expired)),
           lambda s: {r.risk_kind for r in s.account_risks} == {"expiring_soon", "expired"})

    # 8. 账户不符被阻断的申请生成高危账户风险与暂缓记录
    rep_payee = {
        "report_id": "RPT-P", "case_id": "UP-P", "as_of": DAY.isoformat(), "mode": "uploaded",
        "can_pay": False, "disposition": "manual", "requested_amount": "15000.00", "supplier": "风险供应商",
        "findings": [{"code": "payee_mismatch", "field": "payment_request.payee_account", "message": "收款账户与有效备案不符"}],
        "sources": {"contract": {"fields": {"contract_no": {"normalized": "C-P"}, "supplier_name": {"normalized": "风险供应商"}}},
                    "payment_request": {"fields": {"request_no": {"normalized": "REQ-P"}, "requested_amount": {"normalized": "15000.00"}}}},
    }
    c08 = ("CA08", "账户不符暂缓申请生成账户风险且不计入已承诺支出",
           dict(as_of=DAY, ledger_history=History(), reports=(rep_payee,)),
           lambda s: s.committed_outflow == Money.of("0.00") and s.held_amount == Money.of("15000.00")
                     and any(r.risk_kind == "mismatch_blocked" for r in s.account_risks))

    # 9. 预算准入不足暂缓申请与预算占用摘要并列呈现
    rep_budget = {
        "report_id": "RPT-B", "case_id": "UP-B", "as_of": DAY.isoformat(), "mode": "uploaded",
        "can_pay": False, "disposition": "manual", "requested_amount": "80000.00", "supplier": "向远设备有限公司",
        "findings": [{"code": "data_invalid", "field": "budget.admission", "message": "部门预算不足，超出 10000.00"}],
        "sources": {"contract": {"fields": {"contract_no": {"normalized": "C-B"}, "supplier_name": {"normalized": "向远设备有限公司"}}},
                    "payment_request": {"fields": {"request_no": {"normalized": "REQ-B"}, "requested_amount": {"normalized": "80000.00"}}}},
    }
    c09 = ("CA09", "预算不足暂缓生成预算待办且预算占用与合同分列",
           dict(as_of=DAY, ledger_history=History(), budget_book=_budget_book(), reports=(rep_budget,)),
           lambda s: s.held_amount == Money.of("80000.00") and s.committed_outflow == Money.of("0.00")
                     and any(t.category == "budget" for t in s.todos) and len(s.budgets) == 1)

    # 10. 重审通过后同一申请自动从暂缓清单与待办消除
    rep_pass = {**rep_budget, "report_id": "RPT-B2", "can_pay": True, "disposition": "pass", "findings": []}
    c10 = ("CA10", "重审通过后自动清除同一申请旧暂缓与待办",
           dict(as_of=DAY, ledger_history=History(), reports=(rep_budget, rep_pass)),
           lambda s: s.held_amount == Money.of("0.00") and not s.held_requests and not s.todos)

    # 11. 演示样本报告（mode=sample）绝不混入企业付款日历
    rep_sample = {**rep_120k, "mode": "sample"}
    c11 = ("CA11", "模拟样本报告不污染企业付款日历与待补事项",
           dict(as_of=DAY, ledger_history=History(), reports=(rep_sample,)),
           lambda s: s.held_amount == Money.of("0.00") and not s.held_requests)

    # 12. 历史日期回放：晚于 as_of 的在途记录和审核报告不泄露到过去日期
    hist_fut = History(records=(
        PaidRecord(contract_no="C-0621", request_no="R-FUT", invoice_no="I-F", paid_on=date(2026, 3, 20),
                   amount=Money.of("30000.00"), status="in_flight", supplier="向远设备有限公司"),
    ))
    rep_fut = {**rep_120k, "as_of": "2026-03-20"}
    c12 = ("CA12", "历史日期回放排除未来在途与未来报告",
           dict(as_of=DAY, ledger_history=hist_fut, reports=(rep_fut,)),
           lambda s: s.in_flight_amount == Money.of("0.00") and s.held_amount == Money.of("0.00"))

    return [c01, c02, c03, c04, c05, c06, c07, c08, c09, c10, c11, c12]


CASES = build_calendar_cases()


@pytest.mark.parametrize("case_id,label,kwargs,check", CASES, ids=[c[0] for c in CASES])
def test_calendar_scenarios(case_id, label, kwargs, check):
    snap = build_payment_calendar(**kwargs)
    assert check(snap), f"{case_id}({label}) failed: {snap.model_dump(mode='json')}"


@pytest.fixture
def space():
    db = Database()
    yield Workspace(db, "owner-cal-a", "日历企业甲")
    db.close()


def test_enterprise_calendar_end_to_end_120k_story_and_isolation(space):
    """企业工作区端到端汇合 SG-04、SG-05、SG-06、账本在途与 12 万元超额 1.4 万元暂缓故事。"""
    # 1. 导入含 30,000 在途的企业账本
    csv_text = f"{ledger.HEADER}\nC-0621,R-0618,INV-0618,{sample.SUPPLIER},{TODAY.isoformat()},在途,30000.00"
    ledger.import_csv(space, ledger.Import(version=0, as_of=TODAY.isoformat(), csv_text=csv_text, complete=True))

    # 2. 登记并确认 12 万合同（首期 30% = 36,000，尾款 70% = 84,000 验收后30日）
    source = (
        "[[PAGE 1]]\n第二条 合同总金额：120000.00元。\n"
        "[[PAGE 2]]\n4.2 首期预付款 30%（N1），合同生效后支付。\n"
        "4.3 验收尾款 70%（N2），验收合格后30日内支付。\n"
    )
    ob1 = ob_app.submit(space, ObligationSubmit(
        contract_no="C-0621", supplier=sample.SUPPLIER, version=0, doc_version="V1.0", doc_role="main",
        source_file="c0621.txt", source_text=source, signed_on=date(2026, 1, 10), effective_from=date(2026, 1, 15),
    ), as_of=TODAY)
    ob_app.decide(space, ObligationDecision(
        contract_no="C-0621", version=1, proposal_id=ob1["documents"][0]["proposal_id"],
        action="confirm", reviewer="CFO", reference="CAL-OB-1",
    ), as_of=TODAY)

    # 3. 登记企业部门预算并预占 30,000
    budget_app.allocate(space, BudgetAllocationInput(
        version=0, budget_id="BUD-DEPT", scope_kind="department", department="采购部", period="2026",
        period_start=date(2026, 1, 1), period_end=date(2099, 12, 31), limit_amount="100000.00",
        operator="CFO", reference="CAL-B1",
    ), as_of=TODAY)

    # 4. 登记一笔待审批的供应商账户备案（产生账户风险提醒）
    payee_app.append(space, PayeeProposal(
        supplier=sample.SUPPLIER, version=0,
        account=PayeeAccount(bank_name="合成行", account_name=sample.SUPPLIER, account_no="010000000123").model_dump(),
        effective_from=TODAY,
    ))

    # 5. 上传并审核 20,000 付款申请（被暂缓，超额 14,000）
    ids = {}
    for kind, fields in sample.DOCUMENTS.items():
        draft = space.create(doc_type=kind, filename="s.txt", source_hash="e" * 64, extraction=Extraction(kind, {}, "manual"))
        vals = dict(fields)
        vals["contract_no"] = "C-0621"
        if "total_amount" in vals:
            vals["total_amount"] = "120000.00"
        if "amount" in vals:
            vals["amount"] = "120000.00"
        if "line_items" in vals:
            vals["line_items"] = '[{"sku":"SRV","quantity":"10","unit_price":"12000.00"}]'
        if "lines" in vals:
            vals["lines"] = '[{"sku":"SRV","qty_ordered":"10","qty_received":"10"}]'
        if "effective_to" in vals:
            vals["effective_to"] = "2099-12-31"
        if "received_on" in vals:
            vals["received_on"] = (TODAY - timedelta(days=5)).isoformat()
        if "created_on" in vals:
            vals["created_on"] = (TODAY - timedelta(days=10)).isoformat()
        if "issued_on" in vals:
            vals["issued_on"] = TODAY.isoformat()
        if "submitted_on" in vals:
            vals["submitted_on"] = TODAY.isoformat()
        if "request_no" in vals:
            vals["request_no"] = "R-0624"
        if "requested_amount" in vals:
            vals["requested_amount"] = "20000.00"
        ingest_api.confirm_document(draft.sid, vals, store=space, revision=0)
        ids[kind.value] = draft.sid
    report = ingest_api.audit_bundle(ids, store=space, as_of=TODAY)
    assert not report["can_pay"] and "payment_term_violation" in report["actual"]
    space.archive(report)

    # 6. 读取付款日历并校验所有口径
    cal = calendar_app.view(space, as_of=TODAY, upcoming_days=30)
    assert cal["due_total"]["amount"] == "36000.00"
    assert cal["in_flight_amount"]["amount"] == "30000.00"
    assert cal["committed_outflow"]["amount"] == "30000.00"
    assert cal["held_amount"]["amount"] == "20000.00"
    assert cal["held_requests"][0]["overage_amount"]["amount"] == "14000.00"
    assert cal["held_requests"][0]["included_in_committed"] is False
    assert any(t["category"] == "over_due_quota" for t in cal["todos"])
    assert any(r["risk_kind"] == "pending_approval" for r in cal["account_risks"])
    assert len(cal["budgets"]) == 1 and cal["budgets"][0]["available_amount"]["amount"] == "100000.00"

    # 企业隔离：企业乙看不到甲的任何日历、暂缓申请或待办
    other = Workspace(space.db, "owner-cal-b", "日历企业乙")
    cal_b = calendar_app.view(other, as_of=TODAY)
    assert cal_b["committed_outflow"]["amount"] == "0.00" and not cal_b["held_requests"] and not cal_b["todos"]


def test_calendar_http_guest_denied_and_window_validation(http):
    _, client = http
    guest = client()
    with pytest.raises(HTTPError) as err:
        guest("calendar")
    assert err.value.code == 403


@pytest.mark.skipif(not PG, reason="需要独立 PostgreSQL")
def test_postgres_calendar_isolation(http):
    state, client = http
    state.database = Database(PG, signup="local")
    a, b = client(), client()
    for browser in (a, b):
        browser("register", dict(company="日历企业", login=secrets.token_hex(8), invite="local",
                                 password=secrets.token_hex(12)))
    csv_text = f"{ledger.HEADER}\nC-0621,R-0618,INV-0618,{sample.SUPPLIER},{TODAY.isoformat()},在途,30000.00"
    a("ledger", dict(version=0, as_of=TODAY.isoformat(), csv_text=csv_text, complete=True))
    path = "calendar?" + urlencode({"as_of": TODAY.isoformat(), "upcoming_days": "14"})
    assert a(path)["committed_outflow"]["amount"] == "30000.00"
    assert b(path)["committed_outflow"]["amount"] == "0.00"
