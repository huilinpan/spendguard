"""SG-62：合成账套默认关闭、科目防重/防循环/防跨账套/停用拒记、期间防交叠及独立核算授权测试。"""
from __future__ import annotations

from datetime import date

import pytest

from payment_story import TODAY, story
from spendguard.app import accounting, http_models as schema, workpaper
from spendguard.app.workspace import Database, WorkspaceError


@pytest.fixture
def db():
    inst = Database()
    try:
        yield inst
    finally:
        inst.close()


def seed_standard_ledger(users, ledger_id: str = "SYN-GL-1", *, enable: bool = True):
    """辅助函数：在合成企业中初始化一套标准人民币账套、科目、2026-06/07 期间及分权授权。"""
    admin, op, app1, app2, cash, _ = users
    accounting.create_ledger(
        admin,
        accounting.LedgerCreateRequest(ledger_id=ledger_id, name="合成人民币测试账套", reference="CRT-1"),
    )
    ver = 1
    if enable:
        accounting.toggle_ledger(
            admin,
            accounting.LedgerToggleRequest(ledger_id=ledger_id, version=ver, enabled=True, reference="EN-1"),
        )
        ver += 1
    accounts = [
        ("1002", "银行存款", "asset", "debit", None, ()),
        ("1122", "应收账款", "asset", "debit", None, ("counterparty",)),
        ("2202", "应付账款", "liability", "credit", None, ("counterparty",)),
        ("4001", "实收资本", "equity", "credit", None, ()),
        ("6602", "管理费用", "expense", "debit", None, ("department",)),
    ]
    for idx, (code, name, cat, side, parent, dims) in enumerate(accounts, start=1):
        accounting.upsert_account(
            admin,
            accounting.AccountUpsertRequest(
                ledger_id=ledger_id, version=ver, code=code, name=name, category=cat,
                normal_side=side, parent_code=parent, required_dims=dims, reference=f"COA-{idx}",
            ),
        )
        ver += 1
    for idx, (per, s, e) in enumerate(
        [("2026-06", date(2026, 6, 1), date(2026, 6, 30)), ("2026-07", date(2026, 7, 1), date(2026, 7, 31))],
        start=1,
    ):
        accounting.add_period(
            admin,
            accounting.PeriodAddRequest(ledger_id=ledger_id, version=ver, period=per, start_date=s, end_date=e, reference=f"PER-{idx}"),
        )
        ver += 1
    # 分权授权：op=制单，app1=复核+期初确认，cash=过账，app2=关期；admin 本身不授予过账/制单/复核！
    grants = [
        (op.actor, ("prepare_voucher", "confirm_opening")),
        (app1.actor, ("review_voucher", "confirm_opening")),
        (cash.actor, ("post_voucher",)),
        (app2.actor, ("close_period",)),
    ]
    for idx, (actor, caps) in enumerate(grants, start=1):
        accounting.set_grant(
            admin,
            accounting.AccountingGrantRequest(
                ledger_id=ledger_id, version=ver, actor=actor, capabilities=caps, reference=f"GR-{idx}",
            ),
        )
        ver += 1
    return ver


def test_default_off_isolated_from_legacy_ledger_and_workpapers(db) -> None:
    """边界核心：新增核算默认关闭，旧付款台账与月结底稿绝不自动成为总账。"""
    users = story(db)
    admin, cash, audit = users[0], users[4], users[5]
    # 即使企业已有旧付款台账与月结工作底稿，合成账套列表仍为空且默认关闭
    workpaper.generate_workpaper(
        cash, schema.CloseWorkpaperRequest(period=TODAY.strftime("%Y-%m"), as_of=TODAY, operator="cash", reference="WP-LEG"),
    )
    empty = accounting.list_ledgers(audit)
    assert empty["synthetic_accounting_default_enabled"] is False
    assert empty["ledgers"] == []

    # 新建账套默认 enabled=False，无法直接提交期初或制单
    res = accounting.create_ledger(
        admin, accounting.LedgerCreateRequest(ledger_id="L-OFF", name="默认关闭账套", reference="L1"),
    )
    assert res["ledger"]["enabled"] is False
    accounting.upsert_account(
        admin, accounting.AccountUpsertRequest(ledger_id="L-OFF", version=1, code="1002", name="银行存款", category="asset", normal_side="debit", reference="A1"),
    )
    accounting.upsert_account(
        admin, accounting.AccountUpsertRequest(ledger_id="L-OFF", version=2, code="4001", name="实收资本", category="equity", normal_side="credit", reference="A2"),
    )
    accounting.add_period(
        admin, accounting.PeriodAddRequest(ledger_id="L-OFF", version=3, period="2026-06", start_date=date(2026, 6, 1), end_date=date(2026, 6, 30), reference="P1"),
    )
    accounting.set_grant(
        admin, accounting.AccountingGrantRequest(ledger_id="L-OFF", version=4, actor=users[1].actor, capabilities=("prepare_voucher",), reference="G1"),
    )
    with pytest.raises(WorkspaceError) as exc:
        accounting.create_draft(
            users[1],
            accounting.VoucherDraftRequest(
                ledger_id="L-OFF", voucher_version=0, coa_version=5, period="2026-06", voucher_date=date(2026, 6, 10),
                source_event_key="EV-OFF", source_version="v1", reference="D-OFF",
                lines=(
                    dict(line_no=1, account_code="1002", debit="100.00", summary="借"),
                    dict(line_no=2, account_code="4001", credit="100.00", summary="贷"),
                ),
            ),
        )
    assert exc.value.status == 409


def test_duplicate_code_cycle_overlap_cross_ledger_inactive_and_ungranted_admin_rejected(db) -> None:
    """验收核心：重码、科目循环、交叠期间、跨账套引用、停用科目新记账与无授权管理员过账全部拒绝。"""
    users = story(db)
    admin, op, app1, app2, cash, _ = users
    ver = seed_standard_ledger(users, "L1")

    # 1. 重复科目编码拒绝
    with pytest.raises(WorkspaceError) as dup_code:
        accounting.upsert_account(
            admin,
            accounting.AccountUpsertRequest(
                ledger_id="L1", version=ver, code="1002", name="重复银行", category="asset", normal_side="debit", reference="DUP",
            ),
        )
    assert dup_code.value.status == 409

    # 2. 科目自环与多跳环路拒绝
    with pytest.raises(WorkspaceError) as self_cyc:
        accounting.upsert_account(
            admin,
            accounting.AccountUpsertRequest(
                ledger_id="L1", version=ver, code="1002", name="银行存款", category="asset",
                normal_side="debit", parent_code="1002", is_update=True, reference="CYC-SELF",
            ),
        )
    assert self_cyc.value.status == 400
    # 构造 1002 -> 1002.01 -> 1002.02，再尝试将 1002 的父级改为 1002.02 形成环路 -> 拒绝
    accounting.upsert_account(
        admin,
        accounting.AccountUpsertRequest(
            ledger_id="L1", version=ver, code="1002.01", name="工行户", category="asset",
            normal_side="debit", parent_code="1002", reference="SUB-1",
        ),
    )
    ver += 1
    accounting.upsert_account(
        admin,
        accounting.AccountUpsertRequest(
            ledger_id="L1", version=ver, code="1002.02", name="工行子户", category="asset",
            normal_side="debit", parent_code="1002.01", reference="SUB-2",
        ),
    )
    ver += 1
    with pytest.raises(WorkspaceError) as loop_cyc:
        accounting.upsert_account(
            admin,
            accounting.AccountUpsertRequest(
                ledger_id="L1", version=ver, code="1002", name="银行存款", category="asset",
                normal_side="debit", parent_code="1002.02", is_update=True, reference="CYC-LOOP",
            ),
        )
    assert loop_cyc.value.status == 400 and "循环" in str(loop_cyc.value)

    # 3. 交叠会计期间拒绝
    with pytest.raises(WorkspaceError) as ov:
        accounting.add_period(
            admin,
            accounting.PeriodAddRequest(
                ledger_id="L1", version=ver, period="2026-08",
                start_date=date(2026, 7, 15), end_date=date(2026, 8, 15), reference="OV-1",
            ),
        )
    assert ov.value.status == 409

    # 4. 跨账套引用拒绝（L2 中新建 9999，L1 尝试引用 9999 作上级或凭证科目均拒绝）
    accounting.create_ledger(admin, accounting.LedgerCreateRequest(ledger_id="L2", name="第二账套", enabled=True, reference="L2-C"))
    accounting.upsert_account(
        admin,
        accounting.AccountUpsertRequest(ledger_id="L2", version=1, code="9999", name="L2专用科目", category="asset", normal_side="debit", reference="L2-A"),
    )
    with pytest.raises(WorkspaceError) as cross_parent:
        accounting.upsert_account(
            admin,
            accounting.AccountUpsertRequest(
                ledger_id="L1", version=ver, code="9999.01", name="跨账套子科目", category="asset",
                normal_side="debit", parent_code="9999", reference="X-PAR",
            ),
        )
    assert cross_parent.value.status == 404
    with pytest.raises(WorkspaceError) as cross_voucher:
        accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L1", voucher_version=0, coa_version=ver, period="2026-06", voucher_date=date(2026, 6, 10),
                source_event_key="X-REF", source_version="v1", reference="X-V",
                lines=(
                    dict(line_no=1, account_code="9999", debit="50.00", summary="跨账套借"),
                    dict(line_no=2, account_code="4001", credit="50.00", summary="贷"),
                ),
            ),
        )
    assert cross_voucher.value.status == 400

    # 5. 停用科目新记账拒绝
    accounting.upsert_account(
        admin,
        accounting.AccountUpsertRequest(
            ledger_id="L1", version=ver, code="1002.02", name="工行子户", category="asset",
            normal_side="debit", parent_code="1002.01", active=False, is_update=True, reference="DIS-1",
        ),
    )
    ver += 1
    with pytest.raises(WorkspaceError) as inactive_err:
        accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L1", voucher_version=0, coa_version=ver, period="2026-06", voucher_date=date(2026, 6, 10),
                source_event_key="INACT-1", source_version="v1", reference="V-INACT",
                lines=(
                    dict(line_no=1, account_code="1002.02", debit="10.00", summary="停用科目"),
                    dict(line_no=2, account_code="4001", credit="10.00", summary="贷"),
                ),
            ),
        )
    assert inactive_err.value.status == 409

    # 6. 无核算授权的管理员不得制单/复核/过账/关期；非管理员不得配置账套；跨企业成员不得授权
    d = accounting.create_draft(
        op,
        accounting.VoucherDraftRequest(
            ledger_id="L1", voucher_version=0, coa_version=ver, period="2026-06", voucher_date=date(2026, 6, 10),
            source_event_key="AUTH-1", source_version="v1", reference="V-AUTH",
            lines=(
                dict(line_no=1, account_code="1002", debit="100.00", summary="收款"),
                dict(line_no=2, account_code="4001", credit="100.00", summary="实收"),
            ),
        ),
    )
    vid = d["voucher"]["voucher_id"]
    accounting.review_voucher(
        app1, accounting.VoucherReviewRequest(ledger_id="L1", voucher_version=1, voucher_id=vid, action="approve", reference="R-AUTH"),
    )
    with pytest.raises(WorkspaceError) as admin_post:
        accounting.post_voucher(
            admin, accounting.VoucherPostRequest(ledger_id="L1", voucher_version=2, voucher_id=vid, reference="ADM-POST"),
        )
    assert admin_post.value.status == 403
    with pytest.raises(WorkspaceError) as admin_close:
        accounting.set_period_status(
            admin, accounting.PeriodStatusRequest(ledger_id="L1", version=ver, period="2026-06", status="closed", reference="ADM-CLS"),
        )
    assert admin_close.value.status == 403
    with pytest.raises(WorkspaceError) as op_grant:
        accounting.set_grant(
            op, accounting.AccountingGrantRequest(ledger_id="L1", version=ver, actor=op.actor, capabilities=("post_voucher",), reference="SELF-GR"),
        )
    assert op_grant.value.status == 403
    other = story(db)
    with pytest.raises(WorkspaceError) as cross_actor:
        accounting.set_grant(
            admin, accounting.AccountingGrantRequest(ledger_id="L1", version=ver, actor=other[1].actor, capabilities=("post_voucher",), reference="X-ACT"),
        )
    assert cross_actor.value.status == 404
    # 跨企业完全不可见 L1
    assert accounting.list_ledgers(other[5])["ledgers"] == []
