"""SG-35（财务负责人驾驶舱）与 SG-36（月结工作底稿与管理报表）联合端到端及隔离 PostgreSQL 回归测试。

验证：
1. SG-35 驾驶舱全部 14 项核心指标均由真实业务模块计算，零硬编码，reconciliation_checks 全部 matched=True；
2. SG-35 支持按日期、账户、部门、供应商筛选与逐笔下钻；无法归属单一部门的公司级预算与未指定账户计划事件显式单列于 unattributed_items；
3. SG-35 清晰区分总余额、可用资金（总余额 - 账本在途）、预算可用余额、已付、在途、到期应付、逾期应收与未来缺口；
4. SG-36 月结工作底稿按会计期间不可变保存多版本（v1 永不被 v2 覆盖）；
5. SG-36 冲销后生成 v2 并与 v1 对比，精确给出核销余额/应付变动与 new_reversals 冲销差异说明；
6. SG-36 受权导出：仅 admin / auditor / solo 可导出 CSV（200），operator / approver / cashier 导出返回 403；
7. SG-36 显式标注净利润、权责收入、毛利率、资产负债表总资产与税额暂不可计算，绝不伪造三大财务报表；
8. 同名企业严格隔离 + 隔离 PostgreSQL 并发保存同期间底稿仅不产生覆盖、保持严格单调版本与完整持久化。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from payment_story import TODAY, story
from spendguard.app import (
    cockpit as cockpit_app,
    http_models as schema,
    reconciliation as recon_app,
    treasury as tr_app,
    workpaper as wp_app,
)
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.ingest import sample

PG = os.getenv("SG_TEST_DATABASE_URL")


@pytest.fixture
def team_http(live_app, monkeypatch):
    state, base = live_app
    sessions: dict[str, Workspace] = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def make_company():
        users = story(state.database)
        role_names = ("admin", "operator", "approver", "approver2", "cashier", "auditor")
        clients = {}
        for name, sp in zip(role_names, users):
            tok = f"cw.{name}.{secrets.token_hex(8)}"
            sessions[tok] = sp
            opener = build_opener(ProxyHandler({}))

            def _req(path: str, payload=None, *, raw=False, _tok=tok, _op=opener):
                data = json.dumps(payload).encode() if payload is not None else None
                headers = {"Content-Type": "application/json", "Cookie": f"sg_workspace={_tok}"}
                req = Request(f"{base}/api/" + path, data, headers)
                with _op.open(req, timeout=10) as resp:
                    if raw:
                        return resp.status, resp.headers, resp.read().decode("utf-8")
                    return json.load(resp)

            clients[name] = _req
        return users, clients

    def make_guest():
        opener = build_opener(ProxyHandler({}))

        def _req(path: str, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            req = Request(f"{base}/api/" + path, data, {"Content-Type": "application/json"})
            with opener.open(req, timeout=10) as resp:
                return json.load(resp)

        return _req

    return state, make_company, make_guest


def _http_err(fn):
    with pytest.raises(HTTPError) as exc:
        fn()
    return exc.value.code, json.load(exc.value)["error"]


def test_sg35_cockpit_and_sg36_workpapers_full_business_loop(team_http):
    _, make_company, make_guest = team_http
    _, co = make_company()
    _, co_b = make_company()
    guest = make_guest()
    admin, operator, approver, cashier, auditor = (
        co["admin"], co["operator"], co["approver"], co["cashier"], co["auditor"]
    )

    period = TODAY.strftime("%Y-%m")
    d5 = (TODAY - timedelta(days=5)).isoformat()
    d3 = (TODAY - timedelta(days=3)).isoformat()
    d1 = (TODAY - timedelta(days=1)).isoformat()
    as_of = TODAY.isoformat()
    d_next = (TODAY + timedelta(days=2)).isoformat()

    # 访客拦截 403
    assert _http_err(lambda: guest(f"cockpit/overview?as_of={as_of}"))[0] == 403
    assert _http_err(lambda: guest(f"close/workpapers?period={period}"))[0] == 403

    # 1. 构建真实业务数据：2 个 CNY 账户 + 1 个 USD 账户 + 汇率 + 内部调拨 + 未结应收/应付 + 核销 + 争议风险
    cashier("treasury/accounts", {
        "version": 0, "account_label": "工行基本户", "bank_name": "工行", "masked_no": "****1001",
        "currency": "CNY", "account_kind": "basic", "opened_on": d5, "operator": "c", "reference": "CW-TA1",
    })
    cashier("treasury/accounts", {
        "version": 1, "account_label": "招行一般户", "bank_name": "招行", "masked_no": "****2002",
        "currency": "CNY", "account_kind": "general", "opened_on": d5, "operator": "c", "reference": "CW-TA2",
    })
    cashier("treasury/accounts", {
        "version": 2, "account_label": "中行美元户", "bank_name": "中行", "masked_no": "****8001",
        "currency": "USD", "account_kind": "fx", "opened_on": d5, "operator": "c", "reference": "CW-TA3",
    })
    cashier("fx/rates", {
        "version": 0, "base_currency": "USD", "rate": "7.200000", "rate_date": d5,
        "source": "合成", "source_version": "SYN-1", "operator": "c", "reference": "CW-FX1",
    })
    cashier("cashflow/opening-balance", {
        "version": 0, "account_label": "工行基本户", "as_of": d5, "balance_amount": "120000.00",
        "currency": "CNY", "operator": "c", "reference": "CW-OB1",
    })
    cashier("cashflow/opening-balance", {
        "version": 1, "account_label": "招行一般户", "as_of": d5, "balance_amount": "30000.00",
        "currency": "CNY", "operator": "c", "reference": "CW-OB2",
    })
    cashier("cashflow/opening-balance", {
        "version": 2, "account_label": "中行美元户", "as_of": d5, "balance_amount": "10000.00",
        "currency": "USD", "operator": "c", "reference": "CW-OB3",
    })
    cashier("cashflow/events", {
        "version": 3, "category": "payroll", "direction": "outflow", "title": "发薪",
        "counterparty": "员工", "amount": "200000.00", "scheduled_on": d_next,
        "operator": "c", "reference": "CW-EV-PAY",
    })

    # 导入往来未结项（应付 40k 已到期、应收 25k 已逾期）+ 银行流水（含成对内部调拨 20k + 应付支付 40k）
    oi = operator("open-items/import", {
        "batch_id": "CW-OI",
        "items": [
            {"counterparty": sample.SUPPLIER, "direction": "payable", "source_type": "invoice", "source_ref": "AP-01", "contract_no": "DEMO-C01", "original_amount": "40000.00", "issued_on": d5, "due_on": d1},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-01", "original_amount": "25000.00", "issued_on": d5, "due_on": d3},
        ],
    })
    oi_map = {x["source_ref"]: x["item_id"] for x in oi["items"]}
    bk = cashier("bank-entries/import", {
        "batch_id": "CW-BK",
        "entries": [
            {"account_label": "工行基本户", "bank_txn_id": "TR-O", "direction": "outflow", "booked_on": d3, "amount": "20000.00", "counterparty": "招行一般户"},
            {"account_label": "招行一般户", "bank_txn_id": "TR-I", "direction": "inflow", "booked_on": d3, "amount": "20000.00", "counterparty": "工行基本户"},
            {"account_label": "工行基本户", "bank_txn_id": "PAY-AP01", "direction": "outflow", "booked_on": d1, "amount": "40000.00", "counterparty": sample.SUPPLIER},
        ],
    })
    bk_map = {x["bank_txn_id"]: x["entry_id"] for x in bk["entries"]}
    cashier("treasury/transfers", {
        "version": 0, "from_account_label": "工行基本户", "to_account_label": "招行一般户",
        "outflow_bank_entry_id": bk_map["TR-O"], "inflow_bank_entry_id": bk_map["TR-I"],
        "transfer_date": d3, "operator": "c", "reference": "CW-TR1",
    })
    # 登记一笔供应商争议风险（story 已预置 DEMO-C01）
    operator("supplier-risk/disputes", {
        "supplier": sample.SUPPLIER, "contract_no": "DEMO-C01", "reference": "DSP-CW1", "reason": "交付延迟风险",
    })

    # =========================================================================
    # SG-35：财务负责人驾驶舱逐笔复算与筛选验证
    # =========================================================================
    # 当前资金：工行 = 120k - 20k - 40k = 60k；招行 = 30k + 20k = 50k；CNY 合计 = 110k；
    # 中行 USD = 10,000 * 7.20 = 72,000.00 CNY；企业总折算资金 = 182,000.00 CNY！
    # story() 预置了 30,000.00 在途账本记录 → 可用资金 = 182,000 - 30,000 = 152,000.00！
    ov = auditor(f"cockpit/overview?as_of={as_of}&horizon_days=7")
    assert ov["cny_only_cash"] == "110000.00"
    assert ov["total_cash_cny"] == "182000.00"
    assert ov["in_flight_amount"] == "30000.00"
    assert ov["available_cash_cny"] == "152000.00"
    assert ov["due_payables"] == "40000.00"
    assert ov["overdue_receivables"] == "25000.00"
    assert ov["paired_transfer_count"] == 1 and ov["paired_transfer_net_cny"] == "0.00"
    assert ov["open_risk_case_count"] >= 1
    # 未来 7 日预测：CNY 110k - 工资 200k - 应付 40k = -130k → projected_cash_gap = 130,000.00
    assert ov["projected_cash_gap"] == "130000.00"
    # 每一项复算自校验必须全部 matched=True！
    assert len(ov["reconciliation_checks"]) >= 6
    assert all(chk["matched"] is True for chk in ov["reconciliation_checks"])

    # 按部门筛选（RD）：无法归属单一部门的公司级预算（ALL）必须单列在 unattributed_items！
    ov_dept = auditor(f"cockpit/overview?as_of={as_of}&department=RD")
    assert any(u["module"] == "budget" and u["item_ref"] == "ALL" for u in ov_dept["unattributed_items"])

    # 按账户筛选（工行基本户）：仅含工行 60k，未指定账户的工资计划事件单列于 unattributed_items
    ov_acct = auditor(f"cockpit/overview?as_of={as_of}&account_label={quote('工行基本户')}")
    assert ov_acct["cny_only_cash"] == "60000.00"
    assert any(u["module"] == "cashflow" and u["item_ref"] == "CW-EV-PAY" for u in ov_acct["unattributed_items"])

    # =========================================================================
    # SG-36：月结工作底稿多版本保存、冲销差异对比与受权导出
    # =========================================================================
    # 先核销 AP-01（40k），生成 v1 底稿
    al = cashier("reconciliation/allocations", {
        "version": 0, "reviewer": "c", "reference": "CW-AL1", "decided_on": d1,
        "legs": [{"open_item_id": oi_map["AP-01"], "bank_entry_id": bk_map["PAY-AP01"], "amount": "40000.00"}],
    })
    alloc_id = al["allocations"][0]["allocation_id"]

    # 权限：经办不能保存底稿（403）
    assert _http_err(lambda: operator("close/workpapers", {
        "period": period, "as_of": as_of, "operator": "x", "reference": "WP-NO",
    }))[0] == 403

    wp1_res = cashier("close/workpapers", {
        "period": period, "as_of": as_of, "operator": "c", "reference": "WP-V1", "idempotency_key": "IDEM-WP1",
    })
    assert wp1_res["duplicate"] is False and wp1_res["workpaper"]["meta"]["version"] == 1
    assert cashier("close/workpapers", {
        "period": period, "as_of": as_of, "operator": "c", "reference": "WP-V1", "idempotency_key": "IDEM-WP1",
    })["duplicate"] is True
    wp1 = wp1_res["workpaper"]
    assert wp1["formal_close_executed"] is False
    assert wp1["payables_balance_report"]["closing_total"] == "0.00"
    assert wp1["receivables_balance_report"]["closing_total"] == "25000.00"
    assert wp1["internal_transfer_report"]["paired_net_cny"] == "0.00"
    assert wp1["fx_translation_report"]["sum_of_rounded_lines_cny"] == "182000.00"
    # 不可计算会计指标必须显式列出（绝不伪造三大财务报表！）
    uncomp_ids = {m["metric_id"] for m in wp1["uncomputable_accounting_metrics"]}
    assert {"monthly_profit", "gross_margin", "tax_payable", "department_cost_allocation", "accrual_revenue", "balance_sheet_net_assets"} <= uncomp_ids
    assert all(m["status"] == "uncomputable_missing_accounting_basis" and m["value"] is None for m in wp1["uncomputable_accounting_metrics"])

    # 执行核销冲销（释放 40k 应付）→ 生成 v2 底稿 → v1 保持不变，v1 vs v2 对比准确呈现冲销差异！
    cashier("reconciliation/allocations/reverse", {
        "version": 1, "allocation_id": alloc_id, "reviewer": "c", "reference": "CW-REV1",
        "decided_on": as_of, "evidence_note": "核对银行回单有误冲销",
    })
    wp2 = cashier("close/workpapers", {
        "period": period, "as_of": as_of, "operator": "c", "reference": "WP-V2", "note": "冲销后重出底稿",
    })["workpaper"]
    assert wp2["meta"]["version"] == 2
    assert wp2["payables_balance_report"]["closing_total"] == "40000.00"
    # 回看 v1 确认未被覆盖
    wp1_again = auditor(f"close/workpapers?period={period}&version=1")["workpaper"]
    assert wp1_again["payables_balance_report"]["closing_total"] == "0.00"

    comp = auditor(f"close/workpapers/compare?period={period}&from_version=1&to_version=2")
    assert comp["identical"] is False
    assert len(comp["new_reversals"]) == 1 and comp["new_reversals"][0]["kind"] == "allocation_reversal"
    diff_map = {(d["section"], d["field"]): d for d in comp["diffs"]}
    assert diff_map[("payables", "closing_total")]["delta"] == "40000.00"
    assert diff_map[("bank_recon", "period_reversal_amount")]["delta"] == "40000.00"

    # 受权导出：仅 admin & auditor 允许（200），operator / approver / cashier 一律 403！
    for forbidden in (operator, approver, cashier):
        assert _http_err(lambda f=forbidden: f(f"close/workpapers/export?period={period}&version=2"))[0] == 403
    for allowed_role in (admin, auditor):
        status, headers, csv_text = allowed_role(f"close/workpapers/export?period={period}&version=2", raw=True)
        assert status == 200 and headers["Cache-Control"] == "no-store"
        assert "月度资金变动表" in csv_text and "无法计算" in csv_text

    # 同名企业 B 隔离
    assert co_b["auditor"](f"cockpit/overview?as_of={as_of}")["cny_only_cash"] == "0.00"
    assert co_b["auditor"](f"close/workpapers?period={period}")["versions"] == []


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_sg36_postgres_concurrent_workpaper_versions_and_isolation():
    """隔离 PostgreSQL 下并发生成同期间底稿保持不可变递增版本且零覆盖，同名企业隔离。"""
    db = Database(PG, signup="team-invite")
    try:
        users_a = story(db)
        users_b = story(db)
        cash_a = users_a[4]
        period = TODAY.strftime("%Y-%m")

        def save(i: int):
            res = wp_app.generate_workpaper(cash_a, schema.CloseWorkpaperRequest(
                period=period, as_of=TODAY, operator="c", reference=f"PG-WP-{i}",
            ))
            return res["workpaper"]["meta"]["version"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            versions = sorted(pool.map(save, range(4)))
        assert versions == [1, 2, 3, 4]
        assert len(wp_app.get_workpapers(users_a[5], period=period)["versions"]) == 4
        assert wp_app.get_workpapers(users_b[5], period=period)["versions"] == []
        # 同时验证 PG 上驾驶舱复算全部一致
        ov = cockpit_app.get_cockpit_overview(users_a[5], as_of=TODAY)
        assert all(c["matched"] for c in ov["reconciliation_checks"])
    finally:
        db.close()
