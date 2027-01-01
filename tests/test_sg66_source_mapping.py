"""SG-66：版本化来源映射、同经济事项防双计、审批/承诺禁直生已付、未映射清单与来源更正待复核测试。"""
from __future__ import annotations

from datetime import date

import pytest

from payment_story import story
from spendguard.app import accounting, gl_reporting, http_models as schema, reconciliation as recon
from spendguard.app.workspace import Database, WorkspaceError
from test_sg62_accounting_setup import seed_standard_ledger


@pytest.fixture
def db():
    inst = Database()
    try:
        yield inst
    finally:
        inst.close()


def seed_standard_mappings(users, ledger_id: str, coa_ver: int) -> tuple[int, int]:
    """补充 6001 收入、1002.01/1002.02 子户科目并保存标准 7 类映射规则与报表/现金流分类。"""
    admin = users[0]
    for code, name, cat, side, parent, dims in [
        ("1002.01", "工行基本户", "asset", "debit", "1002", ()),
        ("1002.02", "招行一般户", "asset", "debit", "1002", ()),
        ("6001", "主营业务收入", "revenue", "credit", None, ()),
    ]:
        accounting.upsert_account(
            admin,
            accounting.AccountUpsertRequest(
                ledger_id=ledger_id, version=coa_ver, code=code, name=name, category=cat,
                normal_side=side, parent_code=parent, required_dims=dims, reference=f"EXT-{code}",
            ),
        )
        coa_ver += 1

    rules = (
        dict(source_kind="payable_invoice", stage_group="accrual", debit_account="6602", credit_account="2202", summary_template="采购发票挂账 {ref}"),
        dict(source_kind="receivable_invoice", stage_group="accrual", debit_account="1122", credit_account="6001", summary_template="销售开票确认 {ref}"),
        dict(source_kind="expense_claim", stage_group="accrual", debit_account="6602", credit_account="2202", summary_template="费用报销计提 {ref}"),
        dict(source_kind="payment_settlement", stage_group="settlement", debit_account="2202", credit_account="1002", summary_template="应付付款结算 {ref}"),
        dict(source_kind="receipt_allocation", stage_group="settlement", debit_account="1002", credit_account="1122", summary_template="应收回款核销 {ref}"),
        dict(source_kind="refund", stage_group="refund", debit_account="1002", credit_account="6602", summary_template="费用/采购退款 {ref}"),
        dict(source_kind="internal_transfer", stage_group="transfer", debit_account="1002.02", credit_account="1002.01", summary_template="内部调拨 {ref}"),
    )
    classifications = (
        dict(account_code="1002", statement_section="current_asset", cashflow_category="cash", line_label="货币资金"),
        dict(account_code="1002.01", statement_section="current_asset", cashflow_category="cash", line_label="工行基本户"),
        dict(account_code="1002.02", statement_section="current_asset", cashflow_category="cash", line_label="招行一般户"),
        dict(account_code="1122", statement_section="current_asset", cashflow_category="operating", line_label="应收账款"),
        dict(account_code="2202", statement_section="current_liability", cashflow_category="operating", line_label="应付账款"),
        dict(account_code="4001", statement_section="equity", cashflow_category="financing", line_label="实收资本"),
        dict(account_code="6001", statement_section="revenue", cashflow_category="operating", line_label="营业收入"),
        dict(account_code="6602", statement_section="cost_and_expense", cashflow_category="operating", line_label="管理费用"),
    )
    res = gl_reporting.save_mapping_rules(
        admin,
        gl_reporting.SaveMappingRulesRequest(
            ledger_id=ledger_id, mapping_version=0, rules=rules, classifications=classifications, reference="MAP-V1",
        ),
    )
    return coa_ver, res["mapping_version"]


def test_source_mapping_no_double_counting_blocks_approval_and_handles_revisions(db) -> None:
    """验收核心：同经济事项仅在对应环节生一次草稿、拒双计、禁审批/承诺生已付、未映射清单与来源更正待复核/走冲销。"""
    users = story(db)
    _, op, app1, _, cash, audit = users
    coa_ver = seed_standard_ledger(users, "L-MAP")
    coa_ver, map_ver = seed_standard_mappings(users, "L-MAP", coa_ver)

    # 导入一笔业务未结项，验证 get_mapping_view 列出未映射来源
    recon.import_open_items(
        op,
        schema.OpenItemImportRequest(
            batch_id="M66-OI",
            items=[dict(counterparty="供应商甲", direction="payable", source_type="invoice", source_ref="INV-66", original_amount="500.00", issued_on=date(2026, 6, 10), due_on=date(2026, 6, 30))],
        ),
    )
    view0 = gl_reporting.get_mapping_view(audit, ledger_id="L-MAP", period="2026-06")
    assert any(u["economic_event_id"] == "INV-66" for u in view0["unmapped_sources"])

    # 1. 审批/预算承诺阶段尝试生成已付凭证 -> 409 严拒
    for bad_stage in ("approval", "budget_reserve", "budget_commit", "payment_in_flight"):
        with pytest.raises(WorkspaceError) as e_stage:
            gl_reporting.generate_mapped_draft(
                op,
                gl_reporting.MapSourceToDraftRequest(
                    ledger_id="L-MAP", mapping_version=map_ver, voucher_version=0, coa_version=coa_ver,
                    period="2026-06", voucher_date=date(2026, 6, 10), economic_event_id="INV-66",
                    source_kind="payment_settlement", business_stage=bad_stage, source_version="v1",
                    amount="500.00", counterparty="供应商甲", reference=f"BAD-{bad_stage}",
                ),
            )
        assert e_stage.value.status == 409

    # 2. 环节一（发票挂账 accrual）：生成待核对草稿，不自动过账
    d1 = gl_reporting.generate_mapped_draft(
        op,
        gl_reporting.MapSourceToDraftRequest(
            ledger_id="L-MAP", mapping_version=map_ver, voucher_version=0, coa_version=coa_ver,
            period="2026-06", voucher_date=date(2026, 6, 10), economic_event_id="INV-66",
            source_kind="payable_invoice", source_version="v1", amount="500.00",
            counterparty="供应商甲", department="RD", reference="M-ACC-1", idempotency_key="IDEM-M1",
        ),
    )
    assert d1["auto_posted"] is False and d1["voucher"]["status"] == "draft"
    map_ver, v_ver = d1["mapping_version"], d1["voucher_version"]
    vid1 = d1["voucher"]["voucher_id"]

    # 同一经济事项同一环节（accrual）再次进入（如费用/发票重复进入）-> 409 拒绝双计！
    with pytest.raises(WorkspaceError) as dup_accrual:
        gl_reporting.generate_mapped_draft(
            op,
            gl_reporting.MapSourceToDraftRequest(
                ledger_id="L-MAP", mapping_version=map_ver, voucher_version=v_ver, coa_version=coa_ver,
                period="2026-06", voucher_date=date(2026, 6, 10), economic_event_id="INV-66",
                source_kind="expense_claim", source_version="v1", amount="500.00",
                counterparty="供应商甲", department="RD", reference="M-ACC-DUP",
            ),
        )
    assert dup_accrual.value.status == 409

    # 3. 环节二（付款结算 settlement）：允许在结算环节生成一次结算草稿；同一事项再次进入结算/核销环节拒绝双计
    d2 = gl_reporting.generate_mapped_draft(
        op,
        gl_reporting.MapSourceToDraftRequest(
            ledger_id="L-MAP", mapping_version=map_ver, voucher_version=v_ver, coa_version=coa_ver,
            period="2026-06", voucher_date=date(2026, 6, 15), economic_event_id="INV-66",
            source_kind="payment_settlement", source_version="s1", amount="500.00",
            counterparty="供应商甲", reference="M-SET-1",
        ),
    )
    map_ver, v_ver = d2["mapping_version"], d2["voucher_version"]
    vid2 = d2["voucher"]["voucher_id"]
    with pytest.raises(WorkspaceError) as dup_settle:
        gl_reporting.generate_mapped_draft(
            op,
            gl_reporting.MapSourceToDraftRequest(
                ledger_id="L-MAP", mapping_version=map_ver, voucher_version=v_ver, coa_version=coa_ver,
                period="2026-06", voucher_date=date(2026, 6, 15), economic_event_id="INV-66",
                source_kind="payment_settlement", source_version="s1", amount="500.00",
                counterparty="供应商甲", reference="M-SET-DUP",
            ),
        )
    assert dup_settle.value.status == 409

    # 4. 来源更正处理：
    # 4A. 未过账草稿 vid2 已复核但尚未过账 -> 来源更正置为待复核，直接过账被 409 拦截！
    accounting.review_voucher(
        app1, accounting.VoucherReviewRequest(ledger_id="L-MAP", voucher_version=v_ver, voucher_id=vid2, action="approve", reference="R-V2"),
    )
    v_ver += 1
    rev_unposted = gl_reporting.record_source_revision(
        op,
        gl_reporting.SourceRevisionSyncRequest(
            ledger_id="L-MAP", mapping_version=map_ver,
            source_event_key=d2["voucher"]["source_event_key"], new_source_version="s2",
            reference="SRC-CHG-1", note="银行结算金额更正需重新复核",
        ),
    )
    map_ver = rev_unposted["mapping_version"]
    assert rev_unposted["action_required"] == "re_review_required"
    assert vid2 in rev_unposted["marked_stale_draft_ids"]
    with pytest.raises(WorkspaceError) as stale_post:
        accounting.post_voucher(
            cash, accounting.VoucherPostRequest(ledger_id="L-MAP", voucher_version=v_ver, voucher_id=vid2, reference="TRY-STALE"),
        )
    assert stale_post.value.status == 409 and "待复核" in str(stale_post.value)

    # 4B. 已过账凭证 vid1 -> 来源更正不修改原凭证，指示走冲销流程（reversal_required）
    accounting.review_voucher(
        app1, accounting.VoucherReviewRequest(ledger_id="L-MAP", voucher_version=v_ver, voucher_id=vid1, action="approve", reference="R-V1"),
    )
    accounting.post_voucher(
        cash, accounting.VoucherPostRequest(ledger_id="L-MAP", voucher_version=v_ver + 1, voucher_id=vid1, reference="P-V1"),
    )
    rev_posted = gl_reporting.record_source_revision(
        op,
        gl_reporting.SourceRevisionSyncRequest(
            ledger_id="L-MAP", mapping_version=map_ver,
            source_event_key=d1["voucher"]["source_event_key"], new_source_version="v2",
            reference="SRC-CHG-2", note="已过账发票金额更正须走红冲",
        ),
    )
    assert rev_posted["action_required"] == "reversal_required"
    assert vid1 in rev_posted["posted_reversal_required_ids"]
