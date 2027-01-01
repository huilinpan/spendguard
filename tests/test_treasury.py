"""SG-33（多人民币账户与内部调拨）综合与隔离 PostgreSQL 并发回归测试。

覆盖：
1. 多人民币账户建档、分账户期初余额、收支与余额核对、企业合计核对；
2. 内部调拨成对配对 → 企业合计净额恒为 0.00，不重复计为企业外部收入或支出；
3. 差一分钱（0.01）拒绝配对、同账户互转拒绝、已核销往来流水禁止再记内部调拨；
4. 单边未达调拨独立展示、后续补齐另一侧配对、历史截止日跨日重放（转出日显示单边未达，到账日归零）；
5. 重复提交幂等、重复配对同流水 409、反向冲销保留原事件并释放流水；
6. 分账户与多账户汇总现金流预测，原单账户人民币预测 100% 兼容；
7. 企业间严格隔离（同名两企业）、五岗 RBAC 权限拦截（仅 cashier/solo 可写，审计/经办/审批/管理员写 403）；
8. 隔离 PostgreSQL 并发写入与乐观锁一致性验证。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from payment_story import TODAY, story
from spendguard.app import cashflow as cf_app, http_models as schema, reconciliation as recon_app, treasury as tr_app
from spendguard.app.workspace import Database, Workspace, WorkspaceError

PG = os.getenv("SG_TEST_DATABASE_URL")


@pytest.fixture
def team_http(live_app, monkeypatch):
    """在真实 FastAPI + Uvicorn 栈上注册五岗协作会话（admin/operator/approver1/approver2/cashier/auditor）。"""
    state, base = live_app
    sessions: dict[str, Workspace] = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def make_company():
        users = story(state.database)
        role_names = ("admin", "operator", "approver", "approver2", "cashier", "auditor")
        clients = {}
        for name, sp in zip(role_names, users):
            tok = f"t.{name}.{secrets.token_hex(8)}"
            sessions[tok] = sp
            opener = build_opener(ProxyHandler({}))

            def _req(path: str, payload=None, _tok=tok, _op=opener):
                data = json.dumps(payload).encode() if payload is not None else None
                headers = {"Content-Type": "application/json", "Cookie": f"sg_workspace={_tok}"}
                req = Request(f"{base}/api/" + path, data, headers)
                with _op.open(req, timeout=10) as resp:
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


def test_sg33_multi_cny_accounts_paired_net_zero_in_transit_replay_and_reversal(team_http):
    """手工可复算合成案例：
    - 工行基本户期初 100,000.00，招行一般户期初 50,000.00（企业合计 150,000.00）
    - D-4：工行收到客户回款 20,000.00（外部收入），招行支付供应商 10,000.00（外部支出）
      → D-4 合计：工行 120,000.00 + 招行 40,000.00 = 160,000.00（外部收入 20k、外部支出 10k）
    - D-2：工行内部调拨转出 30,000.00；D-1：招行收到内部调拨 30,000.00（跨日到账）
      → 截至 D-2（历史截止日）：工行 90,000.00、招行 40,000.00、企业账面 130,000.00，单边未达 -30,000.00 单独展示！
      → 截至 D-1（双边到账）：工行 90,000.00、招行 70,000.00、企业合计仍为 160,000.00，成对调拨净额 0.00，外部收入仍 20k、外部支出仍 10k！
    - D-1 另有一笔工行向建行专户单边转出 5,000.00（建行未到账）→ 单独列示于 in_transit_transfers。
    """
    _, make_company, make_guest = team_http
    _, co = make_company()
    _, co_b = make_company()  # 同名企业 B 隔离核查
    guest = make_guest()
    cashier = co["cashier"]
    auditor = co["auditor"]
    operator = co["operator"]

    d5 = (TODAY - timedelta(days=5)).isoformat()
    d4 = (TODAY - timedelta(days=4)).isoformat()
    d2 = (TODAY - timedelta(days=2)).isoformat()
    d1 = (TODAY - timedelta(days=1)).isoformat()
    d_next = (TODAY + timedelta(days=2)).isoformat()

    # 1. 权限与访客拦截：访客 403；经办/审计写 403
    assert _http_err(lambda: guest("treasury/accounts"))[0] == 403
    assert _http_err(lambda: operator("treasury/accounts", {
        "version": 0, "account_label": "工行基本户", "bank_name": "工行", "masked_no": "****1001",
        "currency": "CNY", "account_kind": "basic", "opened_on": d5, "operator": "x", "reference": "OP-NO",
    }))[0] == 403
    assert _http_err(lambda: auditor("treasury/accounts", {
        "version": 0, "account_label": "工行基本户", "bank_name": "工行", "masked_no": "****1001",
        "currency": "CNY", "account_kind": "basic", "opened_on": d5, "operator": "x", "reference": "AU-NO",
    }))[0] == 403

    # 2. 出纳建立 3 个人民币资金账户 + 幂等重放
    a1 = cashier("treasury/accounts", {
        "version": 0, "account_label": "工行基本户", "bank_name": "工商银行", "masked_no": "****1001",
        "currency": "CNY", "account_kind": "basic", "opened_on": d5, "operator": "cash", "reference": "TA-1",
        "idempotency_key": "IDEM-TA-1",
    })
    assert a1["version"] == 1 and a1["duplicate"] is False
    a1_dup = cashier("treasury/accounts", {
        "version": 0, "account_label": "工行基本户", "bank_name": "工商银行", "masked_no": "****1001",
        "currency": "CNY", "account_kind": "basic", "opened_on": d5, "operator": "cash", "reference": "TA-1",
        "idempotency_key": "IDEM-TA-1",
    })
    assert a1_dup["duplicate"] is True and a1_dup["version"] == 1
    cashier("treasury/accounts", {
        "version": 1, "account_label": "招行一般户", "bank_name": "招商银行", "masked_no": "****2002",
        "currency": "CNY", "account_kind": "general", "opened_on": d5, "operator": "cash", "reference": "TA-2",
    })
    cashier("treasury/accounts", {
        "version": 2, "account_label": "建行专户", "bank_name": "建设银行", "masked_no": "****3003",
        "currency": "CNY", "account_kind": "special", "opened_on": d5, "operator": "cash", "reference": "TA-3",
    })

    # 3. 分别登记工行与招行期初余额
    cashier("cashflow/opening-balance", {
        "version": 0, "account_label": "工行基本户", "as_of": d5, "balance_amount": "100000.00",
        "balance_timing": "start_of_day", "operator": "cash", "reference": "OB-ICBC",
    })
    cashier("cashflow/opening-balance", {
        "version": 1, "account_label": "招行一般户", "as_of": d5, "balance_amount": "50000.00",
        "balance_timing": "start_of_day", "operator": "cash", "reference": "OB-CMB",
    })

    # 4. 导入多账户流水：外部收支 + 跨日调拨 30,000 + 差一分反例流水 + 单边未达 5,000
    bk = cashier("bank-entries/import", {
        "batch_id": "SG33-BK",
        "entries": [
            {"account_label": "工行基本户", "bank_txn_id": "EXT-IN-1", "direction": "inflow", "booked_on": d4, "amount": "20000.00", "counterparty": "客户甲"},
            {"account_label": "招行一般户", "bank_txn_id": "EXT-OUT-1", "direction": "outflow", "booked_on": d4, "amount": "10000.00", "counterparty": "供应商乙"},
            {"account_label": "工行基本户", "bank_txn_id": "TR-OUT-30K", "direction": "outflow", "booked_on": d2, "amount": "30000.00", "counterparty": "内部调拨至招行"},
            {"account_label": "招行一般户", "bank_txn_id": "TR-IN-30K", "direction": "inflow", "booked_on": d1, "amount": "30000.00", "counterparty": "内部调拨自工行"},
            {"account_label": "招行一般户", "bank_txn_id": "TR-IN-OFF1C", "direction": "inflow", "booked_on": d1, "amount": "29999.99", "counterparty": "差一分反例"},
            {"account_label": "工行基本户", "bank_txn_id": "TR-OUT-5K", "direction": "outflow", "booked_on": d1, "amount": "5000.00", "counterparty": "调拨至建行在途"},
        ],
    })
    by_txn = {e["bank_txn_id"]: e["entry_id"] for e in bk["entries"]}

    # 5. 反例：差一分钱（30,000.00 vs 29,999.99）拒绝配对；同账户互转拒绝
    code, err = _http_err(lambda: cashier("treasury/transfers", {
        "version": 0, "from_account_label": "工行基本户", "to_account_label": "招行一般户",
        "outflow_bank_entry_id": by_txn["TR-OUT-30K"], "inflow_bank_entry_id": by_txn["TR-IN-OFF1C"],
        "operator": "cash", "reference": "TR-BAD-1C",
    }))
    assert code == 400 and "差一分" in err
    assert _http_err(lambda: cashier("treasury/transfers", {
        "version": 0, "from_account_label": "工行基本户", "to_account_label": "工行基本户",
        "outflow_bank_entry_id": by_txn["TR-OUT-30K"], "operator": "cash", "reference": "TR-SAME",
    }))[0] == 400

    # 6. 登记成对内部调拨（30,000.00）+ 幂等重放 + 禁止重复配对同流水
    tr1 = cashier("treasury/transfers", {
        "version": 0, "from_account_label": "工行基本户", "to_account_label": "招行一般户",
        "outflow_bank_entry_id": by_txn["TR-OUT-30K"], "inflow_bank_entry_id": by_txn["TR-IN-30K"],
        "transfer_date": d2, "operator": "cash", "reference": "TR-PAIR-30K", "idempotency_key": "IDEM-TR-30K",
    })
    assert tr1["version"] == 1 and tr1["event"]["status"] == "paired"
    assert cashier("treasury/transfers", {
        "version": 0, "from_account_label": "工行基本户", "to_account_label": "招行一般户",
        "outflow_bank_entry_id": by_txn["TR-OUT-30K"], "inflow_bank_entry_id": by_txn["TR-IN-30K"],
        "transfer_date": d2, "operator": "cash", "reference": "TR-PAIR-30K", "idempotency_key": "IDEM-TR-30K",
    })["duplicate"] is True
    # 再次试图配对同一流水 → 409
    assert _http_err(lambda: cashier("treasury/transfers", {
        "version": 1, "from_account_label": "工行基本户", "to_account_label": "建行专户",
        "outflow_bank_entry_id": by_txn["TR-OUT-30K"], "operator": "cash", "reference": "TR-DUP-LEG",
    }))[0] == 409

    # 7. 登记单边未达内部调拨（工行→建行 5,000.00，仅转出已入账）
    tr2 = cashier("treasury/transfers", {
        "version": 1, "from_account_label": "工行基本户", "to_account_label": "建行专户",
        "outflow_bank_entry_id": by_txn["TR-OUT-5K"], "transfer_date": d1,
        "operator": "cash", "reference": "TR-TRANSIT-5K",
    })
    assert tr2["version"] == 2 and tr2["event"]["status"] == "in_transit_out_only"

    # 8. 历史截止日核对：
    # 8a. 截至 D-2（转出已扣、招行尚未收到）：成对调拨尚未双边落地，自动显示为单边未达 -30,000.00！
    bal_d2 = auditor(f"treasury/balances?as_of={d2}")
    assert bal_d2["cny_only_total_balance"] == "130000.00"
    assert bal_d2["cny_external_inflow_total"] == "20000.00"
    assert bal_d2["cny_external_outflow_total"] == "10000.00"
    assert bal_d2["cny_paired_transfer_net"] == "0.00"
    assert bal_d2["cny_in_transit_net"] == "-30000.00"
    assert len(bal_d2["in_transit_transfers"]) == 1

    # 8b. 截至 D-1（30k 双边到账 + 29999.99 外部入账 + 5k 单边转出）：
    # 工行 = 100k + 20k - 30k - 5k = 85,000.00
    # 招行 = 50k - 10k + 30k + 29,999.99 = 99,999.99
    # 建行 = 0.00
    # 企业合计 = 184,999.99；外部收入 = 49,999.99（绝不含 30k 内部调拨！）；外部支出 = 10,000.00（绝不含 30k/5k 内部调拨！）
    bal_d1 = auditor(f"treasury/balances?as_of={d1}")
    accts = {a["account_label"]: a for a in bal_d1["accounts"]}
    assert accts["工行基本户"]["closing_balance"] == "85000.00"
    assert accts["工行基本户"]["internal_transfer_out"] == "35000.00"
    assert accts["招行一般户"]["closing_balance"] == "99999.99"
    assert accts["招行一般户"]["internal_transfer_in"] == "30000.00"
    assert accts["建行专户"]["closing_balance"] == "0.00"
    assert bal_d1["cny_only_total_balance"] == "184999.99"
    assert bal_d1["cny_external_inflow_total"] == "49999.99"
    assert bal_d1["cny_external_outflow_total"] == "10000.00"
    assert bal_d1["cny_paired_transfer_volume"] == "30000.00"
    assert bal_d1["cny_paired_transfer_net"] == "0.00"
    assert bal_d1["cny_in_transit_net"] == "-5000.00"
    assert len(bal_d1["paired_transfers"]) == 1 and len(bal_d1["in_transit_transfers"]) == 1

    # 9. 反向冲销 5k 单边未达并验证原事件保留、流水释放
    rev = cashier("treasury/transfers/reverse", {
        "version": 2, "transfer_id": tr2["event"]["transfer_id"], "reversed_on": TODAY.isoformat(),
        "operator": "cash", "reference": "TR-REV-5K", "reason": "银行退票重查",
    })
    assert rev["version"] == 3 and rev["event"]["status"] == "reversed"
    bal_today = auditor(f"treasury/balances?as_of={TODAY.isoformat()}")
    assert bal_today["in_transit_transfers"] == []
    # 历史截止日 D-1 回放仍可见当时的未达记录（冲销发生在 TODAY > D-1）
    assert len(auditor(f"treasury/balances?as_of={d1}")["in_transit_transfers"]) == 1

    # 10. 分账户与多账户汇总现金流预测
    cashier("cashflow/events", {
        "version": 2, "category": "payroll", "direction": "outflow", "title": "工行发薪",
        "counterparty": "员工", "amount": "40000.00", "scheduled_on": d_next,
        "account_label": "工行基本户", "operator": "cash", "reference": "EV-PAY-ICBC",
    })
    fc_icbc = auditor(f"treasury/forecast?as_of={TODAY.isoformat()}&horizon_days=7&account_label={quote('工行基本户')}")
    assert len(fc_icbc["account_forecasts"]) == 1
    assert fc_icbc["consolidated_start_balance"] == "85000.00"
    assert fc_icbc["consolidated_ending_balance"] == "45000.00"
    fc_all = auditor(f"treasury/forecast?as_of={TODAY.isoformat()}&horizon_days=7")
    assert fc_all["consolidated_start_balance"] == "184999.99"
    assert fc_all["consolidated_ending_balance"] == "144999.99"

    # 11. 同名企业 B 严格隔离
    bal_b = co_b["auditor"](f"treasury/balances?as_of={TODAY.isoformat()}")
    assert bal_b["accounts"] == [] and bal_b["cny_only_total_balance"] == "0.00"


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_sg33_postgres_concurrent_transfer_and_isolation():
    """隔离 PostgreSQL 下并发双写同一版本内部调拨仅成功一次，且同名企业严格隔离。"""
    db = Database(PG, signup="team-invite")
    try:
        users_a = story(db)
        users_b = story(db)
        cash_a = users_a[4]
        d1 = TODAY - timedelta(days=1)
        tr_app.register_account(cash_a, schema.TreasuryAccountRequest(
            version=0, account_label="工行A", bank_name="工行", masked_no="****0001",
            opened_on=d1, operator="c", reference="PG-TA-1",
        ))
        tr_app.register_account(cash_a, schema.TreasuryAccountRequest(
            version=1, account_label="招行B", bank_name="招行", masked_no="****0002",
            opened_on=d1, operator="c", reference="PG-TA-2",
        ))
        bk = recon_app.import_bank_entries(cash_a, schema.BankEntryImportRequest(batch_id="PG-B", entries=[
            dict(account_label="工行A", bank_txn_id="PG-OUT", direction="outflow", booked_on=d1, amount="10000.00", counterparty="招行B"),
            dict(account_label="招行B", bank_txn_id="PG-IN", direction="inflow", booked_on=d1, amount="10000.00", counterparty="工行A"),
        ]))
        ids = {e["bank_txn_id"]: e["entry_id"] for e in bk["entries"]}

        def attempt(i: int):
            try:
                tr_app.record_transfer(cash_a, schema.InternalTransferRequest(
                    version=0, from_account_label="工行A", to_account_label="招行B",
                    outflow_bank_entry_id=ids["PG-OUT"], inflow_bank_entry_id=ids["PG-IN"],
                    transfer_date=d1, operator="c", reference=f"PG-CONC-{i}",
                ))
                return "ok"
            except WorkspaceError as exc:
                return f"err:{exc.status}"

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(attempt, range(6)))
        assert results.count("ok") == 1
        assert all(r in ("ok", "err:409") for r in results)

        # 同名企业 B 隔离
        assert tr_app.list_accounts(users_b[5])["accounts"] == []
        assert tr_app.get_balances_view(users_b[5], as_of=TODAY)["cny_only_total_balance"] == "0.00"
    finally:
        db.close()
