"""SG-12（V2.2）七日资金预测、匹配歧义双情景、防重扣与可点击明细下钻回归测试。

严格验证 01-产品与版本路线.md 中的核心验收故事：
- 初始银行余额 120,000.00，未来支出 125,000.00（在途 R-0618 30,000 + 工资 70,000 + 租金 25,000）
- 6/24 银行提前扣款 30,000.00 → 当前银行余额 90,000.00
- 客户海岚商贸应收 50,000.00（AR-0610 32,000 + AR-0620 18,000）
- 四种核心期末结余精确命中：
  1. 确认同笔扣款 + 全额回款 50,000 → +45,000.00
  2. 确认同笔扣款 + 部分回款 20,000 → +15,000.00
  3. 确认同笔扣款 + 延期不收 0      → -5,000.00（首次缺口日 2026-06-30）
  4. 扣款无关/拒绝匹配 + 延期不收 0 → -35,000.00（首次缺口日 2026-06-29）
"""
from __future__ import annotations

from datetime import date
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import cashflow, http_models, reconciliation
from spendguard.app.workspace import Database, Workspace

PG = os.getenv("SG_TEST_DATABASE_URL", "")


@pytest.fixture
def company_http(live_app, monkeypatch):
    state, base = live_app
    sessions: dict[str, Workspace] = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def make_client(company: str | None = None):
        token = ""
        if company is not None:
            token = "c." + secrets.token_hex(12)
            sessions[token] = Workspace(state.database, "owner-" + secrets.token_hex(6), company)
        opener = build_opener(ProxyHandler({}))

        def request(path: str, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Cookie"] = f"sg_workspace={token}"
            req = Request(f"{base}/api/" + path, data, headers)
            with opener.open(req, timeout=10) as resp:
                return json.load(resp)

        return request

    return state, make_client


def _http_err(fn):
    with pytest.raises(HTTPError) as exc:
        fn()
    return exc.value.code, json.load(exc.value)["error"]


def _seed_canonical_story(c):
    """构造 01-产品与版本路线.md 中澄海设备有限公司 6/24–6/30 完整验收场景。"""
    # 1. 日初期初余额 120,000.00（2026-06-24）
    c("cashflow/opening-balance", {
        "version": 0, "account_label": "工行基本户", "as_of": "2026-06-24",
        "balance_amount": "120000.00", "balance_timing": "start_of_day",
        "operator": "TREASURY", "reference": "OB-0624",
    })
    # 2. 固定已承诺支出：6/29 工资 70,000 + 6/30 租金 25,000
    c("cashflow/events", {
        "version": 1, "category": "payroll", "direction": "outflow",
        "title": "六月员工工资", "counterparty": "全体员工工资专户",
        "amount": "70000.00", "scheduled_on": "2026-06-29",
        "operator": "HR-FIN", "reference": "PAY-0629",
    })
    c("cashflow/events", {
        "version": 2, "category": "rent", "direction": "outflow",
        "title": "六月厂房与办公租金", "counterparty": "园区物业公司",
        "amount": "25000.00", "scheduled_on": "2026-06-30",
        "operator": "ADMIN", "reference": "RENT-0630",
    })
    # 3. 未结项：在途应付 R-0618（30,000，原计划 6/25）+ 海岚商贸两张应收（32,000 + 18,000 = 50,000）
    oi = c("open-items/import", {
        "batch_id": "STORY-OI",
        "items": [
            {"counterparty": "向远设备", "direction": "payable", "source_type": "payment_request", "source_ref": "R-0618", "contract_no": "C-0621", "original_amount": "30000.00", "issued_on": "2026-06-18", "due_on": "2026-06-25"},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0610", "original_amount": "32000.00", "issued_on": "2026-05-20", "due_on": "2026-06-10"},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0620", "original_amount": "18000.00", "issued_on": "2026-05-30", "due_on": "2026-06-20"},
        ],
    })
    return {x["source_ref"]: x["item_id"] for x in oi["items"]}


def test_cf01_to_cf06_four_canonical_balances_ambiguity_confirm_reject_and_drilldown(company_http):
    """CF01-CF06: 验证 45000 / 15000 / -5000 / -35000 四种结余、未确认双情景、确认防重扣、拒绝留原计划及逐日下钻。"""
    _, make_client = company_http
    c = make_client("澄海设备有限公司")
    _seed_canonical_story(c)

    # CF01: 导入银行扣款前：余额 120,000，未来流出 125,000（30k + 70k + 25k），延期回款结余 = -5,000
    pre = c("cashflow/forecast?as_of=2026-06-24&horizon_days=7&ar_collection_on=2026-06-26&partial_ar_amount=20000.00")
    assert pre["current_bank_balance"] == "120000.00"
    assert pre["has_unconfirmed_match_ambiguity"] is False
    pre_map = {s["scenario_id"]: s for s in pre["scenarios"]}
    assert pre_map["full_confirmed"]["ending_balance"] == "45000.00"
    assert pre_map["partial_confirmed"]["ending_balance"] == "15000.00"
    assert pre_map["delayed_confirmed"]["ending_balance"] == "-5000.00"
    assert pre_map["delayed_confirmed"]["total_outflow"] == "125000.00"

    # CF02: 导入 6/24 提前银行扣款 B-0624（30,000）——尚未人工确认匹配！
    # 当前余额自动变为 90,000.00，且系统并排输出「假设匹配」与「假设无关」双情景（含 45000 / 15000 / -5000 / -35000）
    c("bank-entries/import", {
        "batch_id": "STORY-BK",
        "entries": [{
            "account_label": "工行基本户", "bank_txn_id": "B-0624", "direction": "outflow",
            "booked_on": "2026-06-24", "amount": "30000.00", "counterparty": "向远设备", "memo": "R-0618 首期款",
        }],
    })
    amb = c("cashflow/forecast?as_of=2026-06-24&horizon_days=7&ar_collection_on=2026-06-26&partial_ar_amount=20000.00")
    assert amb["current_bank_balance"] == "90000.00"
    assert amb["actual_booked_debits_reflected"] == "30000.00"
    assert amb["has_unconfirmed_match_ambiguity"] is True
    assert len(amb["unconfirmed_match_pairs"]) == 1
    assert amb["mutates_real_ledger"] is False
    amb_map = {s["scenario_id"]: s for s in amb["scenarios"]}
    # 四大核心结余全部精确命中
    assert amb_map["full_assume_matched"]["ending_balance"] == "45000.00"
    assert amb_map["partial_assume_matched"]["ending_balance"] == "15000.00"
    assert amb_map["delayed_assume_matched"]["ending_balance"] == "-5000.00"
    assert amb_map["delayed_assume_matched"]["total_outflow"] == "95000.00"
    assert amb_map["delayed_assume_matched"]["first_gap_day"] == "2026-06-30"
    assert amb_map["delayed_assume_unrelated"]["ending_balance"] == "-35000.00"
    assert amb_map["delayed_assume_unrelated"]["total_outflow"] == "125000.00"
    assert amb_map["delayed_assume_unrelated"]["first_gap_day"] == "2026-06-29"

    # CF03: 逐日可点击下钻明细（验证 6/24 已含扣款标不重扣、6/26 回款假设、6/29 工资、6/30 房租）
    daily_by_day = {d["day"]: d for d in amb_map["full_assume_matched"]["daily"]}
    assert len(daily_by_day) == 7
    assert any(e["source_ref"] == "B-0624" and e["already_reflected_in_opening"] is True for e in daily_by_day["2026-06-24"]["events"])
    assert any(e["source_kind"] == "receivable_scenario" and e["signed_delta"] == "50000.00" for e in daily_by_day["2026-06-26"]["events"])
    assert any(e["source_ref"] == "PAY-0629" and e["signed_delta"] == "-70000.00" for e in daily_by_day["2026-06-29"]["events"])
    assert any(e["source_ref"] == "RENT-0630" and e["signed_delta"] == "-25000.00" for e in daily_by_day["2026-06-30"]["events"])

    # CF04: 情景测算绝不改写真实应收或未结项余额
    assert c("receivables/aging?as_of=2026-06-24")["total_remaining"]["amount"] == "50000.00"

    # CF05: 人工确认匹配 B-0624 ↔ R-0618 → 歧义消除，R-0618 不再重复扣减，仅余 95,000 未来待付，结余 45k / 15k / -5k
    cid = c("reconciliation/candidates")["candidates"][0]["candidate_id"]
    c("reconciliation/decide", {
        "version": 0, "candidate_id": cid, "action": "confirm",
        "reviewer": "CFO", "reference": "CF-CONF-1", "decided_on": "2026-06-24",
    })
    confirmed = c("cashflow/forecast?as_of=2026-06-24&horizon_days=7&ar_collection_on=2026-06-26&partial_ar_amount=20000.00")
    assert confirmed["current_bank_balance"] == "90000.00"
    assert confirmed["has_unconfirmed_match_ambiguity"] is False
    assert confirmed["confirmed_payables_removed"] == "30000.00"
    conf_map = {s["scenario_id"]: s for s in confirmed["scenarios"]}
    assert conf_map["full_confirmed"]["ending_balance"] == "45000.00"
    assert conf_map["partial_confirmed"]["ending_balance"] == "15000.00"
    assert conf_map["delayed_confirmed"]["ending_balance"] == "-5000.00"
    assert conf_map["delayed_confirmed"]["total_outflow"] == "95000.00"


def test_cf07_rejected_match_keeps_actual_debit_and_original_planned_outflow(company_http):
    """CF07: 人工拒绝匹配后，银行实际扣款（余额 90k）与原计划应付（30k）同时保留，延期结余为 -35,000.00。"""
    _, make_client = company_http
    c = make_client("拒绝匹配情景公司")
    _seed_canonical_story(c)
    c("bank-entries/import", {
        "batch_id": "B1",
        "entries": [{
            "account_label": "工行基本户", "bank_txn_id": "B-0624", "direction": "outflow",
            "booked_on": "2026-06-24", "amount": "30000.00", "counterparty": "向远设备", "memo": "其他保证金扣款",
        }],
    })
    cid = c("reconciliation/candidates")["candidates"][0]["candidate_id"]
    c("reconciliation/decide", {
        "version": 0, "candidate_id": cid, "action": "reject",
        "reviewer": "CFO", "reference": "CF-REJ-1", "decided_on": "2026-06-24",
    })
    after = c("cashflow/forecast?as_of=2026-06-24&horizon_days=7&ar_collection_on=2026-06-26&partial_ar_amount=20000.00")
    assert after["current_bank_balance"] == "90000.00"
    assert after["has_unconfirmed_match_ambiguity"] is False
    m = {s["scenario_id"]: s for s in after["scenarios"]}
    assert m["delayed_confirmed"]["ending_balance"] == "-35000.00"
    assert m["delayed_confirmed"]["total_outflow"] == "125000.00"


def test_cf08_after_booked_entries_opening_balance_no_double_deduction(company_http):
    """CF08: 若期初余额登记口径为 after_booked_entries（已含当日 3 万扣款，余额 90,000），绝不再扣一次 3 万。"""
    _, make_client = company_http
    c = make_client("已含扣款口径公司")
    c("cashflow/opening-balance", {
        "version": 0, "account_label": "工行基本户", "as_of": "2026-06-24",
        "balance_amount": "90000.00", "balance_timing": "after_booked_entries",
        "operator": "TREASURY", "reference": "OB-AFTER",
    })
    c("bank-entries/import", {
        "batch_id": "B1",
        "entries": [{"account_label": "工行基本户", "bank_txn_id": "B-0624", "direction": "outflow", "booked_on": "2026-06-24", "amount": "30000.00", "counterparty": "向远设备"}],
    })
    snap = c("cashflow/forecast?as_of=2026-06-24&horizon_days=7")
    assert snap["current_bank_balance"] == "90000.00"
    assert snap["actual_booked_debits_reflected"] == "0.00"


def test_cf09_cf10_guards_float_guest_isolation_and_idempotency(company_http):
    """CF09-CF10: 拒绝 float、访客 403、企业 A/B 资金预测完全隔离、幂等键防重。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("cashflow/forecast"))[0] == 403
    assert _http_err(lambda: guest("cashflow/events"))[0] == 403
    assert _http_err(lambda: guest("cashflow/opening-balance", {
        "version": 0, "account_label": "工行", "as_of": "2026-06-24", "balance_amount": "100.00", "operator": "A", "reference": "R1",
    }))[0] == 403

    a = make_client("企业A")
    b = make_client("企业B")
    # float 拒绝
    assert _http_err(lambda: a("cashflow/opening-balance", {
        "version": 0, "account_label": "工行", "as_of": "2026-06-24", "balance_amount": 120000.5, "operator": "A", "reference": "R-FLT",
    }))[0] == 400
    # 窗口天数越界 400
    assert _http_err(lambda: a("cashflow/forecast?as_of=2026-06-24&horizon_days=120"))[0] == 400

    # 幂等重放
    r1 = a("cashflow/opening-balance", {
        "version": 0, "account_label": "工行", "as_of": "2026-06-24", "balance_amount": "120000.00",
        "operator": "A", "reference": "R1", "idempotency_key": "K-OB-1",
    })
    r2 = a("cashflow/opening-balance", {
        "version": 0, "account_label": "工行", "as_of": "2026-06-24", "balance_amount": "120000.00",
        "operator": "A", "reference": "R1", "idempotency_key": "K-OB-1",
    })
    assert r1["version"] == 1 and r2["duplicate"] is True and r2["version"] == 1

    # 企业 B 隔离
    assert b("cashflow/forecast?as_of=2026-06-24")["current_bank_balance"] == "0.00"


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_cf11_postgres_cashflow_persistence():
    db = Database(PG, signup="team-invite")
    try:
        tok = db.authenticate(
            {"login": f"cf_pg_{secrets.token_hex(6)}", "company": "PG资金企业", "password": secrets.token_hex(12), "invite": "team-invite"},
            create=True,
        )
        space = db.resolve(tok)
        cashflow.set_opening_balance(space, http_models.OpeningBalanceRequest(
            version=0, account_label="工行", as_of=date(2026, 6, 24), balance_amount="120000.00",
            operator="T", reference="PG-OB-1",
        ))
        snap = cashflow.get_forecast_view(space, as_of=date(2026, 6, 24), horizon_days=7)
        assert snap["current_bank_balance"] == "120000.00"
    finally:
        db.close()
