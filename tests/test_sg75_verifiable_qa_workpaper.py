"""SG-75：可回算问答与证据工作底稿（资金/预算/账龄/授权样表四类可回查、四层分离、缺汇率/未过账/条款冲突/证据变化/无权拒绝与过期引文屏蔽）。"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from payment_story import TODAY, story
from spendguard.app import (
    accounting,
    assistant_v53,
    budgets,
    cashflow,
    gl_reporting,
    http_models as schema,
    policy_kb,
    reconciliation,
    treasury,
)
from spendguard.app.workspace import Database


@pytest.fixture
def env():
    db = Database()
    try:
        users = story(db)
        yield db, users
    finally:
        db.close()


def _seed_enabled_ledger_and_statements(users, ledger_id: str, period: str, *, post_voucher: bool = True):
    import calendar as pycal
    admin, op, app1, _, cash, _ = users
    p_start = TODAY.replace(day=1)
    p_end = TODAY.replace(day=pycal.monthrange(TODAY.year, TODAY.month)[1])
    accounting.create_ledger(admin, accounting.LedgerCreateRequest(ledger_id=ledger_id, name="助手样表合成账套", reference=f"C-{ledger_id}"))
    accounting.toggle_ledger(admin, accounting.LedgerToggleRequest(ledger_id=ledger_id, version=1, enabled=True, reference=f"E-{ledger_id}"))
    accounting.upsert_account(admin, accounting.AccountUpsertRequest(ledger_id=ledger_id, version=2, code="1002", name="银行存款", category="asset", normal_side="debit", reference=f"A1-{ledger_id}"))
    accounting.upsert_account(admin, accounting.AccountUpsertRequest(ledger_id=ledger_id, version=3, code="4001", name="实收资本", category="equity", normal_side="credit", reference=f"A2-{ledger_id}"))
    accounting.upsert_account(admin, accounting.AccountUpsertRequest(ledger_id=ledger_id, version=4, code="6001", name="主营业务收入", category="revenue", normal_side="credit", reference=f"A3-{ledger_id}"))
    accounting.add_period(admin, accounting.PeriodAddRequest(ledger_id=ledger_id, version=5, period=period, start_date=p_start, end_date=p_end, reference=f"P-{ledger_id}"))
    accounting.set_grant(admin, accounting.AccountingGrantRequest(ledger_id=ledger_id, version=6, actor=op.actor, capabilities=("prepare_voucher", "confirm_opening"), reference=f"G1-{ledger_id}"))
    accounting.set_grant(admin, accounting.AccountingGrantRequest(ledger_id=ledger_id, version=7, actor=app1.actor, capabilities=("review_voucher", "confirm_opening"), reference=f"G2-{ledger_id}"))
    accounting.set_grant(admin, accounting.AccountingGrantRequest(ledger_id=ledger_id, version=8, actor=cash.actor, capabilities=("post_voucher",), reference=f"G3-{ledger_id}"))
    sub = accounting.submit_opening(
        op,
        accounting.OpeningSubmitRequest(
            ledger_id=ledger_id, opening_version=0, period=period, as_of=TODAY, batch_id=f"OB-{ledger_id}", reference=f"OBS-{ledger_id}",
            lines=(dict(account_code="1002", side="debit", amount="1000.00"), dict(account_code="4001", side="credit", amount="1000.00")),
        ),
    )
    accounting.confirm_opening(
        app1,
        accounting.OpeningConfirmRequest(
            ledger_id=ledger_id, opening_version=1, opening_id=sub["event"]["opening_id"],
            expected_digest=sub["event"]["digest"], reference=f"OBC-{ledger_id}",
        ),
    )
    gl_reporting.save_mapping_rules(
        admin,
        gl_reporting.SaveMappingRulesRequest(
            ledger_id=ledger_id, mapping_version=0, reference=f"M-{ledger_id}",
            classifications=(
                dict(account_code="1002", statement_section="current_asset", cashflow_category="cash", line_label="银行存款"),
                dict(account_code="4001", statement_section="equity", cashflow_category="financing", line_label="实收资本"),
                dict(account_code="6001", statement_section="revenue", cashflow_category="operating", line_label="收入"),
            ),
        ),
    )
    dr = accounting.create_draft(
        op,
        accounting.VoucherDraftRequest(
            ledger_id=ledger_id, voucher_version=0, coa_version=9, period=period, voucher_date=TODAY,
            source_event_key=f"EV-{ledger_id}", source_version="v1", reference=f"VD-{ledger_id}",
            lines=(
                dict(line_no=1, account_code="1002", debit="300.00", summary="收款"),
                dict(line_no=2, account_code="6001", credit="300.00", summary="收入"),
            ),
        ),
    )
    vid = dr["voucher"]["voucher_id"]
    if post_voucher:
        accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id=ledger_id, voucher_version=1, voucher_id=vid, action="approve", reference=f"VR-{ledger_id}"))
        accounting.post_voucher(cash, accounting.VoucherPostRequest(ledger_id=ledger_id, voucher_version=2, voucher_id=vid, reference=f"VP-{ledger_id}"))
    return vid


def test_four_verifiable_topics_and_refusal_gates(env) -> None:
    """验收：资金/预算/账龄/已授权样表四类均具可回查四层工作底稿；缺汇率/未过账/条款冲突/证据变化/未启用账套/无权全部拒绝。"""
    _, users = env
    admin, op, app1, _, cash, auditor = users
    period = TODAY.strftime("%Y-%m")

    # 准备基础资金账户与应收未结项
    treasury.register_account(
        cash,
        schema.TreasuryAccountRequest(
            version=0, account_label="工行基本户", bank_name="合成工行", masked_no="6222****0001",
            currency="CNY", account_kind="basic", operator="cashier", reference="ACCT-75-1",
        ),
    )
    cashflow.set_opening_balance(
        cash,
        schema.OpeningBalanceRequest(
            version=0, account_label="工行基本户", as_of=TODAY, balance_amount="80000.00",
            balance_timing="start_of_day", operator="cashier", reference="OB-75-1",
        ),
    )
    reconciliation.import_open_items(
        op,
        schema.OpenItemImportRequest(
            batch_id="AR-75",
            items=[
                schema.OpenItemInput(
                    counterparty="客户甲", direction="receivable", source_type="invoice",
                    source_ref="AR-75-01", original_amount="15000.00",
                    issued_on=TODAY - timedelta(days=20), due_on=TODAY - timedelta(days=5),
                ),
            ],
        ),
    )

    # 1. 资金可回查示例（含原始事实 / 规则 / 预测假设 / 人工批注四层分离）
    qa_cash = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(
            topic="cash", question="核查企业当前资金余额与可用资金", as_of=TODAY,
            human_annotations=("财务总监复核：预留工资备用金",),
        ),
    )
    assert qa_cash["refused"] is False
    assert qa_cash["assistant_decides_payment"] is False
    assert qa_cash["assistant_computes_amounts_independently"] is False
    assert len(qa_cash["raw_facts"]) == 2
    assert qa_cash["raw_facts"][0]["value"] == "80000.00"
    assert qa_cash["applied_rules"] and qa_cash["forecast_assumptions"]
    assert qa_cash["human_annotations"] == ["财务总监复核：预留工资备用金"]

    # 未启用账套时继续拒绝利润推断
    qa_profit_refuse = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(topic="cash", question="根据资金余额推算本月净利润", as_of=TODAY),
    )
    assert qa_profit_refuse["refused"] is True and qa_profit_refuse["refusal_code"] == "profit_inference_forbidden"

    qa_no_ledger = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(topic="statements", question="查本月利润表", as_of=TODAY),
    )
    assert qa_no_ledger["refused"] is True and qa_no_ledger["refusal_code"] == "ledger_not_enabled"

    # 2. 预算可回查示例 + 证据变化拒绝
    qa_bud = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(topic="budget", question="核查本企业当前滚动预算执行", as_of=TODAY),
    )
    assert qa_bud["refused"] is False and len(qa_bud["raw_facts"]) == 2
    old_digest = qa_bud["evidence_digests"]["rolling_budget"]
    # 预算发生新预占导致证据变化 -> 携带旧摘要提问被拒绝
    budgets.mutate(
        op,
        schema.BudgetMutationInput(
            version=budgets.read(op).version, budget_id="BUD-IT", request_no="REQ-75-CHG",
            amount="100.00", operator="op", reference="RES-75", occurred_on=TODAY,
        ),
        action="reserve",
        as_of=TODAY,
    )
    qa_changed = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(
            topic="budget", question="按原证据复核预算", as_of=TODAY,
            expected_evidence_digests={"rolling_budget": old_digest},
        ),
    )
    assert qa_changed["refused"] is True and qa_changed["refusal_code"] == "evidence_changed"

    # 3. 账龄可回查示例
    qa_aging = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(topic="aging", question="核查当前应收账龄与逾期", as_of=TODAY),
    )
    assert qa_aging["refused"] is False
    assert any(f["metric_key"] == "overdue_total" and f["value"] == "15000.00" for f in qa_aging["raw_facts"])

    # 4. 已授权样表：未过账草稿拒绝 -> 过账后可回查；无权岗位（经办 op）拒绝
    _seed_enabled_ledger_and_statements(users, "GL-UNPOST", period, post_voucher=False)
    qa_unpost = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(topic="statements", question="查管理样表", as_of=TODAY, ledger_id="GL-UNPOST", period=period),
    )
    assert qa_unpost["refused"] is True and qa_unpost["refusal_code"] == "unposted_vouchers_present"

    _seed_enabled_ledger_and_statements(users, "GL-OK", period, post_voucher=True)
    qa_unauth_role = assistant_v53.ask_verifiable_qa(
        op,
        assistant_v53.VerifiableQaRequest(topic="statements", question="经办查样表", as_of=TODAY, ledger_id="GL-OK", period=period),
    )
    assert qa_unauth_role["refused"] is True and qa_unauth_role["refusal_code"] == "unauthorized_scope"

    qa_st_ok = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(topic="statements", question="审计查已授权合成管理样表", as_of=TODAY, ledger_id="GL-OK", period=period),
    )
    assert qa_st_ok["refused"] is False
    assert any(f["metric_key"] == "total_assets" and f["value"] == "1300.00" for f in qa_st_ok["raw_facts"])
    assert any(f["metric_key"] == "net_surplus" and f["value"] == "300.00" for f in qa_st_ok["raw_facts"])

    # 5. 缺汇率拒绝合并资金结论
    treasury.register_account(
        cash,
        schema.TreasuryAccountRequest(
            version=1, account_label="中行USD户", bank_name="合成中行", masked_no="4563****8801",
            currency="USD", account_kind="fx", operator="cashier", reference="ACCT-75-USD",
        ),
    )
    cashflow.set_opening_balance(
        cash,
        schema.OpeningBalanceRequest(
            version=1, account_label="中行USD户", as_of=TODAY, balance_amount="100.00",
            currency="USD", balance_timing="start_of_day", operator="cashier", reference="OB-75-USD",
        ),
    )
    qa_no_fx = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(topic="cash", question="查合并人民币总资金", as_of=TODAY),
    )
    assert qa_no_fx["refused"] is True and qa_no_fx["refusal_code"] == "missing_fx_rate"

    # 6. 制度条款冲突拒绝
    policy_kb.publish_policy_doc(
        admin,
        schema.PolicyDocPublishRequest(
            version=0, doc_id="POL-CONFLICT", title="差旅标准A", doc_version="v1.0",
            effective_from=TODAY - timedelta(days=10), source_text="[[PAGE 1]]\n1.1 差旅住宿标准上限为 500 元。",
            operator="admin", reference="POL-C1",
        ),
    )
    policy_kb.publish_policy_doc(
        admin,
        schema.PolicyDocPublishRequest(
            version=1, doc_id="POL-CONFLICT", title="差旅标准B", doc_version="v2.0",
            effective_from=TODAY - timedelta(days=5), source_text="[[PAGE 1]]\n1.1 差旅住宿标准上限为 800 元。",
            operator="admin", reference="POL-C2",
        ),
    )
    qa_conflict = assistant_v53.ask_verifiable_qa(
        auditor,
        assistant_v53.VerifiableQaRequest(topic="budget", question="核查预算及差旅标准", as_of=TODAY, policy_query="差旅住宿标准"),
    )
    assert qa_conflict["refused"] is True and qa_conflict["refusal_code"] == "policy_clause_conflict"


def test_expired_or_superseded_policy_citation_never_echoes_original_text(env) -> None:
    """验收：已归档工作底稿在引用条款过期、被新版本替代或角色无权后，绝不回显原引文正文。"""
    _, users = env
    admin, op, _, _, _, auditor = users
    secret_phrase = "单笔审批限额五千元机密条款"
    eff_start = TODAY - timedelta(days=30)
    eff_end = TODAY + timedelta(days=2)

    policy_kb.publish_policy_doc(
        admin,
        schema.PolicyDocPublishRequest(
            version=0, doc_id="POL-EXP", title="审批限额制度", doc_version="v1.0",
            effective_from=eff_start, effective_to=eff_end,
            allowed_roles=["admin", "operator", "approver", "auditor"],
            source_text=f"[[PAGE 2]]\n2.1 {secret_phrase}。",
            operator="admin", reference="POL-EXP-1",
        ),
    )

    saved = assistant_v53.save_qa_workpaper(
        op,
        assistant_v53.QaWorkpaperSaveRequest(
            version=0,
            qa=assistant_v53.VerifiableQaRequest(
                topic="budget", question="按制度核查预算审批限额", as_of=TODAY, policy_query="单笔审批限额",
            ),
            reference="QAWP-EXP-1",
            idempotency_key="idem-qawp-1",
        ),
    )
    assert saved["version"] == 1
    assert secret_phrase in saved["workpaper"]["policy_citations"][0]["quote"]

    # 有效期内读取：正常可见原引文
    active_read = assistant_v53.list_qa_workpapers(auditor, version=1, read_as_of=TODAY)
    cit_ok = active_read["workpaper"]["policy_citations"][0]
    assert cit_ok["redacted"] is False
    assert secret_phrase in cit_ok["quote"]

    # 超过 effective_to 过期读取：严禁回显原引文正文！
    expired_read = assistant_v53.list_qa_workpapers(auditor, version=1, read_as_of=eff_end + timedelta(days=1))
    cit_exp = expired_read["workpaper"]["policy_citations"][0]
    assert cit_exp["redacted"] is True
    assert cit_exp["expired_or_revoked"] is True
    assert secret_phrase not in cit_exp["quote"]

    # 未过 effective_to 但已被 v2.0 替代后读取：同样屏蔽旧版正文！
    policy_kb.publish_policy_doc(
        admin,
        schema.PolicyDocPublishRequest(
            version=1, doc_id="POL-EXP", title="审批限额制度", doc_version="v2.0",
            effective_from=TODAY, supersedes_version="v1.0",
            allowed_roles=["admin", "operator", "approver", "auditor"],
            source_text="[[PAGE 2]]\n2.1 新版审批限额调整为三千元。",
            operator="admin", reference="POL-EXP-2",
        ),
    )
    superseded_read = assistant_v53.list_qa_workpapers(auditor, version=1, read_as_of=TODAY)
    cit_sup = superseded_read["workpaper"]["policy_citations"][0]
    assert cit_sup["redacted"] is True
    assert cit_sup["expired_or_revoked"] is True
    assert secret_phrase not in cit_sup["quote"]

    # 无权岗位（cashier 不在 allowed_roles）读取：同样屏蔽原正文！
    cash_read = assistant_v53.list_qa_workpapers(users[4], version=1, read_as_of=TODAY)
    assert secret_phrase not in cash_read["workpaper"]["policy_citations"][0]["quote"]
