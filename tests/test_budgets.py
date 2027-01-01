"""SG-06 预算准入、企业/部门/项目独立核算、预占/转承诺/释放、幂等与并发控制测试。

全部使用合成数据，金额严格使用 Decimal / Money，不接入外部系统或真实账本。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import os
import secrets
from urllib.error import HTTPError

import pytest
from pydantic import ValidationError

from spendguard.agent import run_case
from spendguard.app import budgets as budget_app, ingest_api, ledger
from spendguard.app.http_models import BudgetAllocationInput, BudgetBundleRef, BudgetMutationInput
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts import History, Money, PaymentTerm, PaymentTrigger
from spendguard.contracts.budgets import BudgetBook, BudgetContext, BudgetEvent, BudgetLine
from spendguard.contracts.obligations import ContractObligationBook, ContractVersionDoc, EvidenceRef, ObligationConfirmation, PaymentObligation
from spendguard.ingest import sample
from spendguard.ingest.types import Extraction
from spendguard.investigation.source import sha256_hex
from spendguard.match.engine import evaluate_with_coverage
from spendguard.testing.factories import make_contract, make_document_set, make_gr, make_payment, make_po

DAY = date(2026, 3, 15)
TODAY = date.today()
PG = os.getenv("SG_TEST_DATABASE_URL")


def _alloc_ev(
    version: int,
    budget_id: str,
    scope_kind: str,
    limit: str,
    *,
    department: str | None = None,
    project: str | None = None,
    period: str = "2026-Q1",
    start: date = date(2026, 1, 1),
    end: date = date(2026, 3, 31),
    occurred: date = date(2026, 1, 1),
    currency: str = "CNY",
) -> BudgetEvent:
    m = Money.of(limit, currency)  # type: ignore[arg-type]
    line = BudgetLine(
        budget_id=budget_id,
        scope_kind=scope_kind,  # type: ignore[arg-type]
        department=department,
        project=project,
        period=period,
        period_start=start,
        period_end=end,
        limit_amount=m,
    )
    return BudgetEvent(
        version=version,
        action="allocate",
        budget_id=budget_id,
        amount=m,
        occurred_on=occurred,
        operator="CFO",
        reference=f"ALLOC-{version}",
        budget_line=line,
    )


def _mut_ev(
    version: int,
    action: str,
    budget_id: str,
    request_no: str,
    amount: str,
    *,
    occurred: date = date(2026, 3, 10),
    contract_no: str | None = "HT-2026-0042",
) -> BudgetEvent:
    return BudgetEvent(
        version=version,
        action=action,  # type: ignore[arg-type]
        budget_id=budget_id,
        contract_no=contract_no,
        request_no=request_no,
        amount=Money.of(amount),
        occurred_on=occurred,
        operator="FIN",
        reference=f"{action.upper()}-{version}",
    )


def _ds(
    *,
    requested: str = "50000.00",
    as_of: date = DAY,
    request_no: str = "PAY-2026-0231",
    cost_center: str = "CC-IT-001",
    contract_terms: tuple[PaymentTerm, ...] | None = None,
):
    contract = make_contract(
        payment_terms=contract_terms
        or (PaymentTerm(seq=1, ratio=Decimal("1.0"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=0),)
    )
    return make_document_set(
        as_of=as_of,
        contract=contract,
        purchase_order=make_po(cost_center=cost_center),
        goods_receipt=make_gr(received_on=date(2026, 3, 5)),
        payment_request=make_payment(
            request_no=request_no,
            cost_center=cost_center,
            requested_amount=Money.of(requested),
        ),
    )


def build_scenarios():
    """SG-06 18 例预算准入、预占、转承诺与释放核对场景（BG01–BG18）。"""
    rows = []

    # BG01: 企业预算充足准入通过
    b01 = BudgetBook(version=1, events=(_alloc_ev(1, "BUD-CORP", "company", "500000.00"),))
    rows.append(("BG01", "企业级预算准入通过", b01, _ds(requested="80000.00"), BudgetContext(), None, True, {"normal"}, "normal"))

    # BG02: 企业 + 部门双层预算均充足
    b02 = BudgetBook(version=2, events=(
        _alloc_ev(1, "BUD-CORP", "company", "500000.00"),
        _alloc_ev(2, "BUD-IT", "department", "100000.00", department="CC-IT-001"),
    ))
    rows.append(("BG02", "企业与部门双层预算通过", b02, _ds(requested="80000.00"), BudgetContext(department="CC-IT-001"), None, True, {"normal"}, "normal"))

    # BG03: 企业 + 部门 + 项目三层预算均充足
    b03 = BudgetBook(version=3, events=(
        _alloc_ev(1, "BUD-CORP", "company", "500000.00"),
        _alloc_ev(2, "BUD-IT", "department", "150000.00", department="CC-IT-001"),
        _alloc_ev(3, "BUD-PRJ", "project", "90000.00", department="CC-IT-001", project="PRJ-SRV"),
    ))
    rows.append(("BG03", "企业/部门/项目三层预算通过", b03, _ds(requested="80000.00"), BudgetContext(department="CC-IT-001", project="PRJ-SRV"), None, True, {"normal"}, "normal"))

    # BG04: 合同额度充足(120,000)但部门预算不足(50,000) → 独立阻断
    b04 = BudgetBook(version=1, events=(_alloc_ev(1, "BUD-IT", "department", "50000.00", department="CC-IT-001"),))
    rows.append(("BG04", "合同够但部门预算不足独立拦截", b04, _ds(requested="80000.00"), BudgetContext(department="CC-IT-001"), None, False, {"data_invalid"}, "超出 30000.00"))

    # BG05: 部门预算充足(200,000)但合同首期到期额仅 36,000 → 合同阻断，预算不替代合同
    b05 = BudgetBook(version=1, events=(_alloc_ev(1, "BUD-IT", "department", "200000.00", department="CC-IT-001"),))
    ds05 = _ds(
        requested="50000.00",
        contract_terms=(
            PaymentTerm(seq=1, ratio=Decimal("0.30"), trigger=PaymentTrigger.ADVANCE),
            PaymentTerm(seq=2, ratio=Decimal("0.70"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=30),
        ),
    )
    rows.append(("BG05", "部门预算充足但合同到期不足仍阻断", b05, ds05, BudgetContext(department="CC-IT-001"), None, False, {"payment_term_violation"}, "累计应付 36000.00"))

    # BG06: 合同到期不足且部门预算亦不足 → 双轨阻断同时报告
    b06 = BudgetBook(version=1, events=(_alloc_ev(1, "BUD-IT", "department", "40000.00", department="CC-IT-001"),))
    rows.append(("BG06", "合同与部门预算双双不足同时拦截", b06, ds05, BudgetContext(department="CC-IT-001"), None, False, {"payment_term_violation", "data_invalid"}, "超出 10000.00"))

    # BG07: 公司与部门预算充足，但项目预算不足 → 按最严层级拦截
    b07 = BudgetBook(version=3, events=(
        _alloc_ev(1, "BUD-CORP", "company", "500000.00"),
        _alloc_ev(2, "BUD-IT", "department", "200000.00", department="CC-IT-001"),
        _alloc_ev(3, "BUD-PRJ", "project", "45000.00", department="CC-IT-001", project="PRJ-SRV"),
    ))
    rows.append(("BG07", "项目预算不足按最严层级拦截", b07, _ds(requested="50000.00"), BudgetContext(department="CC-IT-001", project="PRJ-SRV"), None, False, {"data_invalid"}, "项目预算 BUD-PRJ"))

    # BG08: 部门预算期间已过期
    b08 = BudgetBook(version=1, events=(
        _alloc_ev(1, "BUD-OLD", "department", "200000.00", department="CC-IT-001", period="2026-02", start=date(2026, 2, 1), end=date(2026, 2, 28)),
    ))
    rows.append(("BG08", "预算期间已过期拦截", b08, _ds(requested="30000.00"), BudgetContext(department="CC-IT-001"), None, False, {"data_invalid"}, "无有效预算期间"))

    # BG09: 预算期间尚未开始
    b09 = BudgetBook(version=1, events=(
        _alloc_ev(1, "BUD-Q2", "department", "200000.00", department="CC-IT-001", period="2026-Q2", start=date(2026, 4, 1), end=date(2026, 6, 30)),
    ))
    rows.append(("BG09", "预算期间未开始拦截", b09, _ds(requested="30000.00"), BudgetContext(department="CC-IT-001"), None, False, {"data_invalid"}, "无有效预算期间"))

    # BG10: 本申请已预占 50,000（预算总额 60,000），再次审核不重复占用自己 → 通过
    b10 = BudgetBook(version=2, events=(
        _alloc_ev(1, "BUD-IT", "department", "60000.00", department="CC-IT-001"),
        _mut_ev(2, "reserve", "BUD-IT", "PAY-2026-0231", "50000.00"),
    ))
    rows.append(("BG10", "本申请已预占不重复扣减", b10, _ds(requested="50000.00"), BudgetContext(department="CC-IT-001"), None, True, {"normal"}, "normal"))

    # BG11: 他单已从预占转为承诺 60,000（预算 100,000），总占用仍为 60,000 而非 120,000，新申请 40,000 刚好通过
    b11 = BudgetBook(version=3, events=(
        _alloc_ev(1, "BUD-IT", "department", "100000.00", department="CC-IT-001"),
        _mut_ev(2, "reserve", "BUD-IT", "PAY-OTHER-1", "60000.00"),
        _mut_ev(3, "commit", "BUD-IT", "PAY-OTHER-1", "60000.00"),
    ))
    rows.append(("BG11", "预占转承诺不重复占用（余额精确40000）", b11, _ds(requested="40000.00"), BudgetContext(department="CC-IT-001"), None, True, {"normal"}, "normal"))

    # BG12: 他单预占 70,000 后被拒绝释放，余额恢复 100,000，新申请 80,000 通过
    b12 = BudgetBook(version=3, events=(
        _alloc_ev(1, "BUD-IT", "department", "100000.00", department="CC-IT-001"),
        _mut_ev(2, "reserve", "BUD-IT", "PAY-REJ-1", "70000.00"),
        _mut_ev(3, "release", "BUD-IT", "PAY-REJ-1", "70000.00"),
    ))
    rows.append(("BG12", "预占拒绝释放后余额精确恢复", b12, _ds(requested="80000.00"), BudgetContext(department="CC-IT-001"), None, True, {"normal"}, "normal"))

    # BG13: 他单已承诺 70,000 后被撤销释放，余额恢复 100,000，新申请 80,000 通过
    b13 = BudgetBook(version=4, events=(
        _alloc_ev(1, "BUD-IT", "department", "100000.00", department="CC-IT-001"),
        _mut_ev(2, "reserve", "BUD-IT", "PAY-REV-1", "70000.00"),
        _mut_ev(3, "commit", "BUD-IT", "PAY-REV-1", "70000.00"),
        _mut_ev(4, "release", "BUD-IT", "PAY-REV-1", "70000.00"),
    ))
    rows.append(("BG13", "已承诺撤销释放后余额恢复", b13, _ds(requested="80000.00"), BudgetContext(department="CC-IT-001"), None, True, {"normal"}, "normal"))

    # BG14: 他单预占 70,000 未释放，新申请 40,000 超出剩余 30,000 被拦
    b14 = BudgetBook(version=2, events=(
        _alloc_ev(1, "BUD-IT", "department", "100000.00", department="CC-IT-001"),
        _mut_ev(2, "reserve", "BUD-IT", "PAY-HOLD-1", "70000.00"),
    ))
    rows.append(("BG14", "他单预占未释放时新申请超额拦截", b14, _ds(requested="40000.00"), BudgetContext(department="CC-IT-001"), None, False, {"data_invalid"}, "超出 10000.00"))

    # BG15: 预算币种不符（USD vs CNY）拦截
    b15 = BudgetBook(version=1, events=(_alloc_ev(1, "BUD-USD", "department", "500000.00", department="CC-IT-001", currency="USD"),))
    rows.append(("BG15", "预算与申请币种不一致拦截", b15, _ds(requested="30000.00"), BudgetContext(department="CC-IT-001"), None, False, {"data_invalid"}, "币种 USD"))

    # BG16: 显式指定不存在预算编码拦截
    rows.append(("BG16", "显式指定不存在预算编码拦截", b01, _ds(requested="30000.00"), BudgetContext(budget_ids=("BUD-MISSING",)), None, False, {"data_invalid"}, "不存在"))

    # BG17: 历史审核日期回放（2026-03-20 发生的预占不影响 2026-03-15 回放）
    b17 = BudgetBook(version=2, events=(
        _alloc_ev(1, "BUD-IT", "department", "100000.00", department="CC-IT-001"),
        _mut_ev(2, "reserve", "BUD-IT", "PAY-FUTURE", "80000.00", occurred=date(2026, 3, 20)),
    ))
    rows.append(("BG17", "历史日期回放隔离未来预占", b17, _ds(requested="50000.00", as_of=DAY), BudgetContext(department="CC-IT-001"), None, True, {"normal"}, "normal"))

    # BG18: SG-05 合同义务 + SG-06 预算准入联合核对（合同到期 60,000 充足，但部门预算仅 40,000 仍拦截）
    ev_n1 = EvidenceRef.build(
        source_file="c.txt", source_hash=sha256_hex(b"c"), doc_version="V1.0", doc_role="main",
        clause_no="3.1", page=1, quote="预付款50%", verified=True,
    )
    ev_n2 = EvidenceRef.build(
        source_file="c.txt", source_hash=sha256_hex(b"c"), doc_version="V1.0", doc_role="main",
        clause_no="3.2", page=1, quote="尾款50%", verified=True,
    )
    ob_doc = ContractVersionDoc(
        version=1, contract_no="HT-2026-0042", supplier=make_contract().supplier.name,
        doc_version="V1.0", doc_role="main", source_file="c.txt", source_hash=sha256_hex(b"c"),
        signed_on=date(2026, 1, 15), effective_from=date(2026, 1, 15), total_amount=Money.of("120000.00"),
        obligations=(
            PaymentObligation(node_id="N1", seq=1, stage="advance", label="预付款", ratio=Decimal("0.50"), trigger=PaymentTrigger.ADVANCE, evidence=ev_n1, status="confirmed"),
            PaymentObligation(node_id="N2", seq=2, stage="final", label="尾款", ratio=Decimal("0.50"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=30, evidence=ev_n2, status="confirmed"),
        ),
        status="confirmed", submitted_on=date(2026, 1, 15),
        confirmation=ObligationConfirmation(status="confirmed", reviewer="R1", confirmed_on=date(2026, 1, 15), reference="C-1"),
    )
    ob_book = ContractObligationBook(contract_no="HT-2026-0042", supplier=make_contract().supplier.name, version=1, documents=(ob_doc,))
    b18 = BudgetBook(version=1, events=(_alloc_ev(1, "BUD-IT", "department", "40000.00", department="CC-IT-001"),))
    rows.append(("BG18", "合同义务到期充足但部门预算不足仍独立拦截", b18, _ds(requested="50000.00"), BudgetContext(department="CC-IT-001"), ob_book, False, {"data_invalid"}, "超出 10000.00"))

    return rows


SCENARIOS = build_scenarios()


@pytest.mark.parametrize(
    "case_id,label,book,ds,ctx,ob_book,expected_pay,expected_codes,expected_snippet",
    SCENARIOS,
    ids=[row[0] for row in SCENARIOS],
)
def test_budget_scenarios(case_id, label, book, ds, ctx, ob_book, expected_pay, expected_codes, expected_snippet):
    verdict, checks = evaluate_with_coverage(ds, History(), obligations=ob_book, budgets=book, budget_context=ctx)
    assert len(checks) == 15
    result = run_case(ds, History(), obligations=ob_book, budgets=book, budget_context=ctx)
    assert result.verdict() == verdict and result.coverage == checks
    assert result.can_pay == expected_pay, f"{case_id}({label}): {result.findings}"
    assert result.codes == expected_codes, f"{case_id}({label}): got {result.codes}"
    combined = result.report + "\n" + "\n".join(f.message for f in verdict.findings) + " " + ",".join(result.codes)
    assert expected_snippet in combined, f"{case_id}({label}): missing {expected_snippet!r}"


def test_budget_line_validation_and_decimal_precision():
    with pytest.raises(ValidationError):
        BudgetLine(
            budget_id="B1", scope_kind="department", department=None, period="2026-Q1",
            period_start=date(2026, 1, 1), period_end=date(2026, 3, 31), limit_amount=Money.of("100.00"),
        )
    with pytest.raises(ValidationError):
        BudgetLine(
            budget_id="B2", scope_kind="company", department="D1", period="2026-Q1",
            period_start=date(2026, 1, 1), period_end=date(2026, 3, 31), limit_amount=Money.of("100.00"),
        )
    # 0.01 分币精度测试：100.00 - 33.33 - 66.66 = 0.01，再申请 0.02 精确拦截
    book = BudgetBook(version=3, events=(
        _alloc_ev(1, "B-CENT", "department", "100.00", department="CC-IT-001"),
        _mut_ev(2, "reserve", "B-CENT", "R1", "33.33"),
        _mut_ev(3, "commit", "B-CENT", "R1", "33.33"),
        _mut_ev(4, "reserve", "B-CENT", "R2", "66.66"),
    ))
    bal = book.balance("B-CENT")
    assert bal.reserved_amount == Money.of("66.66")
    assert bal.committed_amount == Money.of("33.33")
    assert bal.available_amount == Money.of("0.01")
    assert book.check_admission(as_of=DAY, amount=Money.of("0.01"), request_no="R3", department="CC-IT-001").passed
    fail = book.check_admission(as_of=DAY, amount=Money.of("0.02"), request_no="R3", department="CC-IT-001")
    assert not fail.passed and "超出 0.01" in fail.issues[0]


# ---------------------------------------------------------------- 应用层：生命周期、幂等、并发、隔离、联动

@pytest.fixture
def space():
    db = Database()
    yield Workspace(db, "owner-bud-a", "预算测试企业甲")
    db.close()


def _alloc_req(version=0, *, budget_id="BUD-IT", limit="100000.00", scope_kind="department",
               department="CC-IT-001", project=None, idem=None) -> BudgetAllocationInput:
    return BudgetAllocationInput(
        version=version, budget_id=budget_id, scope_kind=scope_kind, department=department, project=project,
        period="2026-Q1", period_start=date(2026, 1, 1), period_end=date(2099, 12, 31),
        limit_amount=limit, operator="CFO", reference=f"REF-A-{version}", idempotency_key=idem,
    )


def _mut_req(version: int, *, budget_id="BUD-IT", request_no="REQ-01", amount: str | None = "40000.00",
             idem: str | None = None, ref: str = "REF-M") -> BudgetMutationInput:
    return BudgetMutationInput(
        version=version, budget_id=budget_id, request_no=request_no, contract_no="DEMO-C01",
        amount=amount, operator="FIN", reference=ref, idempotency_key=idem,
    )


def test_full_lifecycle_idempotency_and_no_double_charge(space):
    # 1. 建账（含幂等重放）
    v1 = budget_app.allocate(space, _alloc_req(0, limit="100000.00", idem="idem-alloc-1"), as_of=TODAY)
    assert v1["version"] == 1 and v1["budgets"][0]["available_amount"] == "100000.00"
    dup_alloc = budget_app.allocate(space, _alloc_req(0, limit="100000.00", idem="idem-alloc-1"), as_of=TODAY)
    assert dup_alloc["duplicate"] and dup_alloc["version"] == 1
    with pytest.raises(WorkspaceError, match="幂等键"):
        budget_app.allocate(space, _alloc_req(0, limit="90000.00", idem="idem-alloc-1"), as_of=TODAY)

    # 2. 预占 40,000 + 幂等重放不重复占用 + 换幂等键重复预占同一申请被拒
    v2 = budget_app.mutate(space, _mut_req(1, amount="40000.00", idem="idem-res-1"), action="reserve", as_of=TODAY)
    assert v2["version"] == 2
    assert v2["budgets"][0]["reserved_amount"] == "40000.00"
    assert v2["budgets"][0]["committed_amount"] == "0.00"
    assert v2["budgets"][0]["available_amount"] == "60000.00"
    dup_res = budget_app.mutate(space, _mut_req(1, amount="40000.00", idem="idem-res-1"), action="reserve", as_of=TODAY)
    assert dup_res["duplicate"] and dup_res["version"] == 2
    with pytest.raises(WorkspaceError, match="禁止重复占用"):
        budget_app.mutate(space, _mut_req(2, amount="40000.00", idem="idem-res-2"), action="reserve", as_of=TODAY)

    # 3. 预占转承诺：reserved 40,000 → 0，committed 0 → 40,000，available 仍为 60,000！
    v3 = budget_app.mutate(space, _mut_req(2, amount="40000.00", idem="idem-com-1"), action="commit", as_of=TODAY)
    assert v3["version"] == 3
    assert v3["budgets"][0]["reserved_amount"] == "0.00"
    assert v3["budgets"][0]["committed_amount"] == "40000.00"
    assert v3["budgets"][0]["available_amount"] == "60000.00"
    # 重复转承诺幂等返回，无副作用
    assert budget_app.mutate(space, _mut_req(2, amount="40000.00", idem="idem-com-1"), action="commit", as_of=TODAY)["duplicate"]
    # 换键重复转承诺被拒
    with pytest.raises(WorkspaceError, match="已转承诺"):
        budget_app.mutate(space, _mut_req(3, amount="40000.00", idem="idem-com-2"), action="commit", as_of=TODAY)

    # 4. 撤销释放：committed 40,000 → 0，available 精确恢复 100,000，审计轨迹保留全部 4 条事件
    v4 = budget_app.mutate(space, _mut_req(3, amount=None, idem="idem-rel-1"), action="release", as_of=TODAY)
    assert v4["version"] == 4
    assert v4["budgets"][0]["reserved_amount"] == "0.00"
    assert v4["budgets"][0]["committed_amount"] == "0.00"
    assert v4["budgets"][0]["available_amount"] == "100000.00"
    assert len(v4["events"]) == 4
    # 未预占直接转承诺被拒
    with pytest.raises(WorkspaceError, match="尚未预占"):
        budget_app.mutate(space, _mut_req(4, request_no="REQ-UNRES", amount="10000.00"), action="commit", as_of=TODAY)
    # 已释放再次换键释放被拒
    with pytest.raises(WorkspaceError, match="无有效占用"):
        budget_app.mutate(space, _mut_req(4, amount=None, idem="idem-rel-2"), action="release", as_of=TODAY)


def _race_reserve(space):
    budget_app.allocate(space, _alloc_req(0, limit="100000.00"), as_of=TODAY)

    def worker(idx: int):
        try:
            res = budget_app.mutate(
                space,
                _mut_req(1, request_no=f"REQ-RACE-{idx}", amount="60000.00", ref=f"R-{idx}"),
                action="reserve",
                as_of=TODAY,
            )
            return res["version"]
        except WorkspaceError as exc:
            return exc.status

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(worker, range(2))) == [2, 409]
    # 刷新版本后第二笔 60,000 因可用仅剩 40,000 依然被拦截，绝不超占
    with pytest.raises(WorkspaceError, match="可用余额不足"):
        budget_app.mutate(
            space,
            _mut_req(2, request_no="REQ-RACE-RETRY", amount="60000.00", ref="R-RETRY"),
            action="reserve",
            as_of=TODAY,
        )
    bal = budget_app.read(space).balance("BUD-IT")
    assert bal.reserved_amount == Money.of("60000.00") and bal.available_amount == Money.of("40000.00")


def test_concurrent_reservation_prevents_overspend(space):
    _race_reserve(space)


def _upload_five_docs(space, *, demo=False):
    ids = {}
    for kind, fields in sample.DOCUMENTS.items():
        draft = space.create(
            doc_type=kind, filename="synthetic.txt", source_hash="d" * 64,
            extraction=Extraction(kind, {}, "sample" if demo else "manual"),
        )
        values = dict(fields)
        if "lines" in values:
            values["lines"] = values["lines"].replace('"8"', '"10"')
        if "effective_to" in values:
            values["effective_to"] = "2099-12-31"
        ingest_api.confirm_document(draft.sid, values, store=space, revision=0)
        ids[kind.value] = draft.sid
    return ids


def test_enterprise_audit_isolation_and_ledger_reserve_version_guard(space):
    ledger.import_csv(space, ledger.Import(version=0, as_of=TODAY.isoformat(), csv_text=ledger.HEADER, complete=True))
    budget_app.allocate(space, _alloc_req(0, budget_id="BUD-DEPT", limit="5000.00", department="RD"), as_of=TODAY)
    ids = _upload_five_docs(space)

    # 合同 11,300 充足，但部门 RD 预算仅 5,000 → 阻断
    blocked = ingest_api.audit_bundle(
        ids, store=space, as_of=TODAY, budget_ref=BudgetBundleRef(department="RD")
    )
    assert not blocked["can_pay"] and blocked["budget_review"]["passed"] is False
    assert "data_invalid" in blocked["actual"]

    # 调增部门预算至 20,000 → 审核通过
    budget_app.allocate(space, _alloc_req(1, budget_id="BUD-DEPT", limit="20000.00", department="RD"), as_of=TODAY)
    passed = ingest_api.audit_bundle(
        ids, store=space, as_of=TODAY, budget_ref=BudgetBundleRef(department="RD")
    )
    assert passed["can_pay"] and passed["budget_review"]["passed"] is True
    assert passed["budget_review"]["version"] == 2
    key = space.archive(passed)

    # 审核后预算发生预占变动 → 旧报告登记在途返回 409 要求重审
    budget_app.mutate(space, _mut_req(2, budget_id="BUD-DEPT", request_no="OTHER", amount="15000.00"), action="reserve", as_of=TODAY)
    with pytest.raises(WorkspaceError, match="企业预算台账已更新"):
        ledger.reserve(space, key)

    # 企业隔离与模拟五单隔离
    other = Workspace(space.db, "owner-bud-b", "预算测试企业乙")
    assert budget_app.read(other).version == 0
    demo_ids = _upload_five_docs(space, demo=True)
    demo_report = ingest_api.audit_bundle(demo_ids, store=space, scenario="empty", as_of=TODAY)
    assert "budget_review" not in demo_report


def test_http_guest_denied_and_float_rejected(http):
    _, client = http
    guest = client()
    with pytest.raises(HTTPError) as err:
        guest("budgets")
    assert err.value.code == 403
    bad = _alloc_req(0).model_dump(mode="json")
    bad["limit_amount"] = 100000.5
    with pytest.raises(HTTPError) as err:
        guest("budgets", bad)
    assert err.value.code == 400


@pytest.mark.skipif(not PG, reason="需要独立 PostgreSQL")
def test_postgres_budgets_persistence_and_concurrent_reserve(http):
    state, client = http
    state.database = Database(PG, signup="local")
    a, b = client(), client()
    for browser in (a, b):
        browser("register", dict(company="预算企业", login=secrets.token_hex(8), invite="local",
                                 password=secrets.token_hex(12)))
    v1 = a("budgets", _alloc_req(0, limit="100000.00").model_dump(mode="json"))
    assert v1["version"] == 1
    assert a("budgets")["version"] == 1 and b("budgets")["version"] == 0
    v2 = a("budgets/reserve", _mut_req(1, amount="30000.00").model_dump(mode="json"))
    v3 = a("budgets/commit", _mut_req(2, amount="30000.00").model_dump(mode="json"))
    assert v2["budgets"][0]["available_amount"] == "70000.00"
    assert v3["budgets"][0]["available_amount"] == "70000.00"
    assert v3["budgets"][0]["committed_amount"] == "30000.00"
    _race_reserve(Database(PG).resolve(
        Database(PG, signup="local").authenticate(
            dict(company="预算并发", login=secrets.token_hex(8), invite="local", password=secrets.token_hex(12)),
            create=True,
        )
    ))
