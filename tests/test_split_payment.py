"""独立合成单据。只对拆单一行及其证据判分，其他风险可同时成立。"""
from datetime import timedelta
from decimal import Decimal

import pytest

from spendguard.agent import narrate, run_case
from spendguard.agent.narrate import build_prompt
from spendguard.contracts import History, Money, PaidRecord
from spendguard.ingest.compose import audit_composed
from spendguard.match.engine import default_config, evaluate_with_coverage
from spendguard.testing.factories import make_document_set, make_payment, replace


def documents(amount="900"):
    return make_document_set(payment_request=make_payment(requested_amount=Money.of(amount)))


BASE = documents()
SELF = BASE.payment_request


def record(amount="1200", *, days=3, status="paid", request="r1", contract="c1",
           supplier="北京云启科技有限公司", currency="CNY"):
    return PaidRecord(
        paid_on=BASE.as_of - timedelta(days=days), status=status, amount=Money.of(amount, currency),
        invoice_no=f"INV-{contract or SELF.contract_no}-{request}",
        supplier=supplier, request_no=request, contract_no=contract,
    )


def check(ds, history, config=None):
    verdict, checks = evaluate_with_coverage(ds, history, config)
    row, = [c for c in checks if c.code == "split_payment"]
    findings = [f for f in verdict.findings if f.code == row.code]
    assert len(findings) == int(row.hit)
    return row, findings[0] if row.hit else None


CASES = [
    # 当前、历史、覆盖、预期命中合计（None 表示无拆单发现）
    ("900", [record("500")], "checked", None),
    ("900", [record("1100")], "checked", "2000"),
    ("900", [record()], "checked", "2100"),
    ("900", [record("2500")], "checked", None),
    ("900", [record("2000")], "checked", None),
    ("900", [record(status="in_flight")], "checked", "2100"),
    ("900", [record(days=30)], "checked", "2100"),
    ("900", [record(days=31)], "checked", None),
    ("900", [record(days=-1)], "checked", None),
    ("2000", [record("500")], "not_applicable", None),
    ("900", [record(supplier="另一供应商")], "checked", None),
    ("900", [record(supplier=None)], "partial", None),
    ("900", None, "needs_data", None),
    ("900", [], "checked", None),
    ("900", [record("600", days=5, status="in_flight"), record("600")], "checked", None),
    ("900", [record("600"), record("600", contract="c2")], "checked", "2100"),
    ("1200", [record(request=SELF.request_no, contract=SELF.contract_no)], "checked", None),
    ("900", [record("2400"), record(request="r2")], "checked", "2100"),
    ("40000", [record("40000"), record("40000", request="r2")], "checked", "120000"),
    ("40000", [record("40000"), record("40000", request="r2")], "not_applicable", None),
]


@pytest.mark.parametrize("case,amount,records,status,total", [
    (f"SP{i:02}", *args) for i, args in enumerate(CASES, 1)
], ids=[f"SP{i:02}" for i in range(1, 21)])
def test_split_scenarios(case, amount, records, status, total):
    cfg = default_config()
    assert cfg.split_approval_line == Decimal("2000") and cfg.split_window_days == 30
    if case == "SP19":
        cfg = replace(cfg, split_approval_line=Decimal("50000"))
    row, finding = check(documents(amount), History(records=records or (), available=records is not None), cfg)
    assert (row.status, row.hit) == (status, total is not None)
    if total is None:
        return
    assert Decimal(finding.actual) == Decimal(total)
    assert Decimal(finding.delta) == Decimal(total) - cfg.split_approval_line
    assert finding.expected == f"< {cfg.split_approval_line}"
    assert finding.severity.value == "block" and finding.disposition.value == "manual"
    if case == "SP06":
        assert "已付 0" in finding.message and "在途 1200" in finding.message
    if case == "SP16":
        assert len(set(finding.evidence)) == 2
    if case == "SP18":
        assert len(finding.evidence) == 1 and "r2" in finding.evidence[0]


@pytest.mark.parametrize("amount,hit", [("1099.99", False), ("1100.00", True), ("1100.01", True)])
def test_no_tolerance_at_approval_line(amount, hit):
    row, finding = check(documents(), History(records=[record(amount, days=0)]))
    assert row.hit is hit
    if hit:
        assert Decimal(finding.delta) == Decimal(amount) - Decimal("1100")


def test_exact_cents_normalized_name_and_configured_window():
    cfg = replace(default_config(), split_window_days=2, split_approval_line=Decimal("2000.01"))
    eligible = record("0.02", supplier="北京 云启（科技）有限责任公司", days=2)
    outside = record("700", request="old", days=3)
    row, f = check(documents("1999.99"), History(records=[eligible, outside]), cfg)
    assert row.hit and f.actual == "2000.01" and Decimal(f.delta) == 0
    assert len(f.evidence) == 1 and "0.02" in f.evidence[0] and "近 2 天" in f.message


def test_as_of_precedes_dedup_and_effective_date_precedes_window():
    pending = record(status="in_flight", days=1)
    future = record("999", days=-1)
    old_paid = record(days=31)
    row, f = check(documents(), History(records=[future, pending]))
    assert row.status == "checked" and "在途 1200.00" in f.message
    for records in ([old_paid, pending], [pending, old_paid]):
        row, f = check(documents(), History(records=records))
        assert row.status == "checked" and f is None


def test_paid_priority_latest_same_state_and_legacy_contract():
    pending = record(days=0, status="in_flight", contract=None)
    paid = record(days=2, contract=SELF.contract_no)
    old = replace(paid, paid_on=paid.paid_on - timedelta(days=40))
    for records in ([pending, old, paid, paid], [paid, old, pending]):
        row, f = check(documents(), History(records=records))
        assert row.status == "checked" and Decimal(f.actual) == Decimal("2100")
        line, = f.evidence
        assert str(paid.paid_on) in line and "已付 1200.00" in line and SELF.contract_no in line
        assert "在途 0.00" in f.message


def test_skip_self_but_preserve_other_contract_and_retry_block():
    this = record(request=SELF.request_no, contract=None)
    other = record(request=SELF.request_no, contract="other", status="in_flight")
    result = run_case(documents(), History(records=[this, other]))
    assert "duplicate_payment" in result.codes
    f, = [f for f in result.findings if f.code == "split_payment"]
    assert Decimal(f.actual) == Decimal("2100")
    assert len(f.evidence) == 1 and "合同 other" in f.evidence[0] and "在途" in f.evidence[0]


@pytest.mark.parametrize("contract", ["other", SELF.contract_no])
@pytest.mark.parametrize("changes", [
    {"amount": Money.of("2500")}, {"amount": Money.of("1200", "USD")},
    {"invoice_no": "changed"}, {"supplier": "另一家公司"},
])
def test_conflict_quarantines_whole_identity_but_not_others(contract, changes):
    original = record(contract=contract)
    conflict = replace(original, **changes)
    ds = documents()
    for records in ([original, conflict], [conflict, original]):
        history = History(records=records)
        row, f = check(ds, history)
        assert row.status == "partial" and "冲突" in row.reason and f is None
        if contract == SELF.contract_no and "supplier" not in changes:
            assert "data_invalid" in run_case(ds, history).codes
        valid = record("1100", contract=contract, request="ok")
        row, f = check(ds, History(records=[*records, valid]))
        assert row.status == "partial" and row.hit and Decimal(f.actual) == Decimal("2000")
        assert len(f.evidence) == 1 and "申请 ok" in f.evidence[0]


@pytest.mark.parametrize("invalid", [
    record(currency="USD"), record("-1"), record("0"), record(supplier="  "),
    record(contract=" "), replace(record(), invoice_no=" "),
])
def test_invalid_cross_contract_rows_never_contribute(invalid):
    row, f = check(documents(), History(records=[invalid, record("1100", request="ok")]))
    assert row.status == "partial" and row.reason and Decimal(f.actual) == Decimal("2000")
    assert len(f.evidence) == 1 and "申请 ok" in f.evidence[0]


def test_mixed_current_currency_preserves_independent_block():
    ds = make_document_set(payment_request=make_payment(requested_amount=Money.of("900", "USD")))
    history = History(records=[record(currency="USD")])
    row, f = check(ds, history)
    assert row.status == "partial" and "币种" in row.reason and f is None
    assert "currency_mismatch" in run_case(ds, history).codes


@pytest.mark.parametrize("amount", ["0", "-1"])
def test_nonpositive_current_request_cannot_create_a_split(amount):
    hist = History(records=[record(), record(request="r2")])
    row, f = check(documents(amount), hist)
    assert row.status == "partial" and "非正" in row.reason and f is None


def test_effective_snapshot_supplies_missing_name_without_reviving_older_names():
    pending = record(days=5, supplier=None, status="in_flight")
    settled = record()
    row, f = check(documents(), History(records=[pending, settled]))
    assert row.status == "checked" and "已付 1200" in f.message
    unknown = replace(settled, supplier=None)
    row, f = check(documents(), History(records=[replace(pending, supplier=settled.supplier), unknown]))
    assert row.status == "partial" and f is None


def test_unidentified_rows_are_not_merged_or_added_to_confirmed_total():
    unknown = record("600", request="", contract=None)
    hist = History(records=[unknown, replace(unknown, status="in_flight")])
    row, f = check(documents(), hist)
    assert row.status == "partial" and "申请号" in row.reason
    assert f.actual == "900" and f.delta is None
    assert "待核实" in f.message and "可能达到" in f.message and "2100.00" in f.message
    assert len(f.evidence) == 2 and all("缺申请号" in e for e in f.evidence)
    row, f = check(documents(), History(records=[unknown, record("1100")]))
    assert row.status == "partial" and len(f.evidence) == 1 and "缺申请号" not in f.evidence[0]
    assert Decimal(f.actual) == Decimal("2000")


def test_partial_history_can_still_support_a_hit():
    hist = History(available=False, records=[record()])
    row, f = check(documents(), hist)
    assert row.status == "partial" and "未接入" in row.reason and f is not None


def test_no_hit_keeps_only_effective_paid_snapshot():
    # 仅此项读取新版快照。20 个场景可单独在旧引擎运行。
    from spendguard.match.split import split_window

    pending = record("600", days=5, status="in_flight")
    settled = record("600")
    window = split_window(documents(), History(records=[pending, settled]), default_config())
    assert window.records == (settled,)
    assert window.subtotal("paid") == Decimal("600") and window.subtotal("in_flight") == 0


def test_mixed_status_evidence_survives_report_and_api():
    ds = documents()
    hist = History(records=[
        record("500.01"), record("599.99", contract="c2", status="in_flight"),
        record("2400", request="large"), record("900", request="old", days=31),
    ])
    audit = audit_composed(ds, hist)
    f, = [f for f in audit["findings"] if f["code"] == "split_payment"]
    assert "已付 500.01 + 在途 599.99 + 本次 900.00 = 2000.00" in f["message"]
    assert "人工复核" in f["message"] and f["message"] in audit["report"]
    details = [e["text"] for e in audit["evidence"] if e["kind"] == "history"]
    assert len(details) == 2 and all(line in audit["report"] for line in details)
    assert "合同 c1 · 申请 r1" in details[0] and "已付 500.01" in details[0]
    assert "合同 c2 · 申请 r1" in details[1] and "在途 599.99" in details[1]
    result = run_case(ds, hist)
    assert "合同条款" not in narrate(result).text
    assert "申请 r1" not in build_prompt(result)[1]
