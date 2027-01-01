"""SG-67：总账/子账/银行与预算对账（100.01 差 0.01 定位至单据与凭证行、正负相反差异绝不抵消、纯只读不改余额）。"""
from __future__ import annotations

from datetime import date

import pytest

from payment_story import TODAY, story
from spendguard.app import (
    accounting,
    budgets,
    gl_reporting,
    http_models as schema,
    reconciliation as recon,
)
from spendguard.app.workspace import Database
from test_sg62_accounting_setup import seed_standard_ledger
from test_sg65_reversal_replay import _draft_review_post


@pytest.fixture
def db():
    inst = Database()
    try:
        yield inst
    finally:
        inst.close()


def test_reconcile_penny_diff_locates_doc_and_line_and_never_nets_opposite_signs(db) -> None:
    """验收核心：100.01 留 0.01 差定位至单据与凭证行；+0.01 与 -0.01 虽净差 0 仍分别列出；预算与总账分口径；只读不改余额。"""
    users = story(db)
    _, op, app1, _, cash, audit = users
    coa_ver = seed_standard_ledger(users, "L-REC")

    # 1. 子账导入两张应付发票：INV-A=100.01、INV-B=100.00，另加一笔未映射单据 INV-UNMAP=50.00
    recon.import_open_items(
        op,
        schema.OpenItemImportRequest(
            batch_id="REC-OI",
            items=[
                dict(counterparty="供应商甲", direction="payable", source_type="invoice", source_ref="INV-A", original_amount="100.01", issued_on=date(2026, 6, 10), due_on=date(2026, 6, 30)),
                dict(counterparty="供应商乙", direction="payable", source_type="invoice", source_ref="INV-B", original_amount="100.00", issued_on=date(2026, 6, 11), due_on=date(2026, 6, 30)),
                dict(counterparty="供应商丙", direction="payable", source_type="invoice", source_ref="INV-UNMAP", original_amount="50.00", issued_on=date(2026, 6, 12), due_on=date(2026, 6, 30)),
            ],
        ),
    )

    # 2. 在合成总账中人为制造相反方向差一分：INV-A 过账 100.00（少 0.01，signed_diff=+0.01），INV-B 过账 100.01（多 0.01，signed_diff=-0.01）
    va, vver = _draft_review_post(
        op, app1, cash, ledger_id="L-REC", vver=0, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 10), src="accrual:payable_invoice:INV-A", ref="VA",
        lines=(
            dict(line_no=1, account_code="6602", debit="100.00", department="RD", summary="INV-A 费用"),
            dict(line_no=2, account_code="2202", credit="100.00", counterparty="供应商甲", summary="INV-A 应付"),
        ),
    )
    vb, vver = _draft_review_post(
        op, app1, cash, ledger_id="L-REC", vver=vver, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 11), src="accrual:payable_invoice:INV-B", ref="VB",
        lines=(
            dict(line_no=1, account_code="6602", debit="100.01", department="RD", summary="INV-B 费用"),
            dict(line_no=2, account_code="2202", credit="100.01", counterparty="供应商乙", summary="INV-B 应付"),
        ),
    )

    # 在预算模块做一笔预占 300.00（未转实际），检验预算与总账分口径显式标注且不阻断
    budgets.mutate(
        op,
        schema.BudgetMutationInput(
            version=2, budget_id="BUD-IT", contract_no="CT-67", request_no="REQ-67",
            amount="300.00", operator="op", reference="RES-67",
        ),
        action="reserve",
        as_of=TODAY,
    )

    tb_before = accounting.get_trial_balance(audit, ledger_id="L-REC", period="2026-06")
    res = gl_reporting.reconcile_gl(audit, ledger_id="L-REC", period="2026-06")
    tb_after = accounting.get_trial_balance(audit, ledger_id="L-REC", period="2026-06")

    # 核对动作纯只读，绝不改变余额
    assert res["mutates_balances"] is False
    assert tb_before == tb_after
    assert res["opposite_offset_hidden_prevented"] is True

    by_ref = {d["source_ref"]: d for d in res["discrepancies"]}
    # 100.01 留 0.01 差精确追溯至单据 INV-A + 凭证号 + 行号 2
    da = by_ref["INV-A"]
    assert da["kind"] == "misattribution" and da["blocking"] is True
    assert da["signed_diff"] == "0.01"
    assert da["voucher_id"] == va["voucher_id"] and da["voucher_no"] == va["voucher_no"] and da["line_no"] == 2

    # 相反方向 -0.01 单独列示（INV-A + INV-B 净差为 0.00，但绝不静默抵消！）
    db_row = by_ref["INV-B"]
    assert db_row["kind"] == "misattribution" and db_row["blocking"] is True
    assert db_row["signed_diff"] == "-0.01"
    assert db_row["voucher_id"] == vb["voucher_id"] and db_row["line_no"] == 2

    # 未映射来源单列
    assert by_ref["INV-UNMAP"]["kind"] == "unmapped_source" and by_ref["INV-UNMAP"]["signed_diff"] == "50.00"
    # 绝对差额 >= 50.02（而非被抵消后的 50.00！）
    assert res["blocking_net_signed_diff"] == "50.00"
    assert res["blocking_gross_abs_diff"] == "50.02"

    # 预算差异单独以允许差异（blocking=False）展示并附口径依据
    bud_disc = next(d for d in res["discrepancies"] if d["domain"] == "budget")
    assert bud_disc["kind"] == "budget_basis_difference" and bud_disc["blocking"] is False
