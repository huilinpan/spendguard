"""SG-69：资产负债、损益与权益变动、现金流三张内部管理样表复算、逐行追溯、缺期初/分类不可计算与版本回退测试。"""
from __future__ import annotations

from datetime import date

import pytest

from payment_story import story
from spendguard.app import accounting, gl_reporting
from spendguard.app.workspace import Database
from test_sg62_accounting_setup import seed_standard_ledger
from test_sg65_reversal_replay import _draft_review_post
from test_sg66_source_mapping import seed_standard_mappings


@pytest.fixture
def db():
    inst = Database()
    try:
        yield inst
    finally:
        inst.close()


def test_statements_uncomputable_when_missing_opening_or_classification_and_full_three_statement_recompute(db) -> None:
    """验收核心：缺期初或分类明确不可计算；完整样本三表逐笔复算平衡、逐行追溯至已过账凭证、版本归档与回退。"""
    users = story(db)
    admin, op, app1, app2, cash, audit = users
    coa_ver = seed_standard_ledger(users, "L-STMT")

    # 1. 缺期初与缺分类时明确不可计算（绝不编造报表）
    s_empty = gl_reporting.get_management_statements(audit, ledger_id="L-STMT", period="2026-06")["statements"]
    assert s_empty["synthetic_internal_only"] is True
    assert s_empty["statutory_report"] is False and s_empty["audit_opinion"] is False and s_empty["tax_filing_material"] is False
    assert s_empty["balance_sheet"]["computable"] is False
    assert s_empty["balance_sheet"]["status"] == "uncomputable_missing_opening"
    assert s_empty["cashflow_statement"]["computable"] is False

    # 双人确认期初（1002.01 银行 1000.00 / 4001 实收资本 1000.00），先不配分类 -> 检出缺分类不可计算
    accounting.upsert_account(
        admin,
        accounting.AccountUpsertRequest(
            ledger_id="L-STMT", version=coa_ver, code="1002.01", name="工行基本户", category="asset",
            normal_side="debit", parent_code="1002", reference="A-01",
        ),
    )
    coa_ver += 1
    sub = accounting.submit_opening(
        op,
        accounting.OpeningSubmitRequest(
            ledger_id="L-STMT", opening_version=0, period="2026-06", as_of=date(2026, 6, 1),
            batch_id="STMT-OB", reference="OB-S",
            lines=(
                dict(account_code="1002.01", side="debit", amount="1000.00"),
                dict(account_code="4001", side="credit", amount="1000.00"),
            ),
        ),
    )
    accounting.confirm_opening(
        app1,
        accounting.OpeningConfirmRequest(
            ledger_id="L-STMT", opening_version=1, opening_id=sub["event"]["opening_id"],
            expected_digest=sub["event"]["digest"], reference="OB-C",
        ),
    )
    s_nocls = gl_reporting.get_management_statements(audit, ledger_id="L-STMT", period="2026-06")["statements"]
    assert s_nocls["balance_sheet"]["status"] == "uncomputable_missing_classification"
    assert set(s_nocls["balance_sheet"]["uncovered_accounts"]) == {"1002.01", "4001"}
    assert s_nocls["income_statement"]["computable"] is False

    # 2. 补齐科目与分类映射
    for code, name, cat, side, parent, dims in [
        ("1002.02", "招行一般户", "asset", "debit", "1002", ()),
        ("6001", "主营业务收入", "revenue", "credit", None, ()),
    ]:
        accounting.upsert_account(
            admin,
            accounting.AccountUpsertRequest(
                ledger_id="L-STMT", version=coa_ver, code=code, name=name, category=cat,
                normal_side=side, parent_code=parent, required_dims=dims, reference=f"EXT-{code}",
            ),
        )
        coa_ver += 1
    gl_reporting.save_mapping_rules(
        admin,
        gl_reporting.SaveMappingRulesRequest(
            ledger_id="L-STMT", mapping_version=0, reference="CLS-V1",
            classifications=(
                dict(account_code="1002", statement_section="current_asset", cashflow_category="cash", line_label="货币资金"),
                dict(account_code="1002.01", statement_section="current_asset", cashflow_category="cash", line_label="工行基本户"),
                dict(account_code="1002.02", statement_section="current_asset", cashflow_category="cash", line_label="招行一般户"),
                dict(account_code="1122", statement_section="current_asset", cashflow_category="operating", line_label="应收账款"),
                dict(account_code="2202", statement_section="current_liability", cashflow_category="operating", line_label="应付账款"),
                dict(account_code="4001", statement_section="equity", cashflow_category="financing", line_label="实收资本"),
                dict(account_code="6001", statement_section="revenue", cashflow_category="operating", line_label="营业收入"),
                dict(account_code="6602", statement_section="cost_and_expense", cashflow_category="operating", line_label="管理费用"),
            ),
        ),
    )

    # 3. 过账四笔经典业务：收入收现 500、赊购费用 200、付应付 120、现金户间内部调拨 300（现金净变动 0）
    v1, vver = _draft_review_post(
        op, app1, cash, ledger_id="L-STMT", vver=0, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 5), src="SALE-500", ref="S1",
        lines=(
            dict(line_no=1, account_code="1002.01", debit="500.00", summary="现销收款"),
            dict(line_no=2, account_code="6001", credit="500.00", summary="主营业务收入"),
        ),
    )
    v2, vver = _draft_review_post(
        op, app1, cash, ledger_id="L-STMT", vver=vver, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 10), src="EXP-200", ref="S2",
        lines=(
            dict(line_no=1, account_code="6602", debit="200.00", department="RD", summary="管理费用"),
            dict(line_no=2, account_code="2202", credit="200.00", counterparty="供应商甲", summary="应付账款"),
        ),
    )
    v3, vver = _draft_review_post(
        op, app1, cash, ledger_id="L-STMT", vver=vver, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 15), src="PAY-120", ref="S3",
        lines=(
            dict(line_no=1, account_code="2202", debit="120.00", counterparty="供应商甲", summary="付部分应付"),
            dict(line_no=2, account_code="1002.01", credit="120.00", summary="银行付款"),
        ),
    )
    _, vver = _draft_review_post(
        op, app1, cash, ledger_id="L-STMT", vver=vver, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 20), src="TR-300", ref="S4",
        lines=(
            dict(line_no=1, account_code="1002.02", debit="300.00", summary="内部调拨转入"),
            dict(line_no=2, account_code="1002.01", credit="300.00", summary="内部调拨转出"),
        ),
    )

    # 4. 归档样表 v1 并逐表精确复算与逐行追溯
    arch1 = gl_reporting.archive_management_statements(
        app2, gl_reporting.StatementArchiveRequest(ledger_id="L-STMT", lock_book_version=0, period="2026-06", reference="STMT-V1"),
    )
    assert arch1["statement_version"] == 1
    st = arch1["statements"]

    # 损益与权益变动：收入 500 - 费用 200 = 净损益 300；期初权益 1000 + 300 = 期末权益 1300
    inc = st["income_statement"]
    assert inc["computable"] is True
    assert inc["revenue_total"] == "500.00" and inc["cost_and_expense_total"] == "200.00" and inc["net_profit"] == "300.00"
    assert inc["equity_movement"]["opening_equity"] == "1000.00" and inc["equity_movement"]["ending_equity"] == "1300.00"

    # 资产负债表：资产(1002.01 1080 + 1002.02 300 = 1380) == 负债(2202 80) + 权益(4001 1000 + 未分配损益 300 = 1300)
    bs = st["balance_sheet"]
    assert bs["computable"] is True and bs["equation_balanced"] is True
    assert bs["total_assets"] == "1380.00" and bs["total_liabilities"] == "80.00" and bs["total_equity"] == "1300.00"
    # 逐行可追至已过账凭证和原来源键
    ap_line = next(l for l in bs["liabilities"] if l["account_code"] == "2202")
    ap_sources = {t["source_event_key"] for t in ap_line["traces"]}
    assert {"EXP-200", "PAY-120"} == ap_sources

    # 现金流表：期初 1000 + 经营(+500 - 120 = +380) = 期末 1380（内部调拨 300 净影响 0 不计入）
    cf = st["cashflow_statement"]
    assert cf["computable"] is True and cf["reconciled"] is True
    assert cf["opening_cash"] == "1000.00" and cf["operating_net"] == "380.00"
    assert cf["net_cash_change"] == "380.00" and cf["ending_cash"] == "1380.00"
    assert {l["source_event_key"] for l in cf["lines"]} == {"SALE-500", "PAY-120"}

    # 5. 新增一笔增资 200 并归档 v2 -> 回退读取 v1 依然毫发无损！
    _draft_review_post(
        op, app1, cash, ledger_id="L-STMT", vver=vver, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 25), src="CAP-200", ref="S5",
        lines=(
            dict(line_no=1, account_code="1002.01", debit="200.00", summary="追加投资"),
            dict(line_no=2, account_code="4001", credit="200.00", summary="实收资本增加"),
        ),
    )
    arch2 = gl_reporting.archive_management_statements(
        app2, gl_reporting.StatementArchiveRequest(ledger_id="L-STMT", lock_book_version=1, period="2026-06", reference="STMT-V2"),
    )
    assert arch2["statement_version"] == 2
    assert arch2["statements"]["cashflow_statement"]["financing_net"] == "200.00"
    assert arch2["statements"]["balance_sheet"]["total_assets"] == "1580.00"

    # 回退切回 v1：金额与摘要完整保留不变
    v1_back = gl_reporting.get_management_statements(audit, ledger_id="L-STMT", period="2026-06", version=1)
    assert v1_back["saved"] is True and v1_back["statement_version"] == 1
    assert v1_back["statements"] == st
