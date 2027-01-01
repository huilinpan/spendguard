"""贯穿三部门全链路端到端整合回归测试（V2.0 → V2.1 → V2.2 → V3.0 → V3.2 → V4）。

按 `01-产品与版本路线.md`「贯穿三个部门的验收故事」在同一企业会话内连续走通全部 HTTP 端点：
1. 采购申请（V2.0 SG-05/06/07）：12 万合同首期到期 30%（36,000），在途 30,000 → 新申请 20,000
   超额 14,000 被暂缓，且绝不计入已承诺支出或现金流出；部门预算独立核算。
2. 出纳对账（V2.1 SG-08/09/10）：期初余额 120,000，未来支出 125,000（在途 30k + 工资 70k + 房租 25k）；
   当日提前扣款 30,000 后银行余额 90,000，待人工确认前形成未确认匹配歧义。
3. 应收与七日资金预测（V2.2 SG-11/12）：海岚商贸应收 32,000 + 18,000（承诺不冲减真实应收，草稿不发信）；
   确认匹配前并排呈现 45,000 / 15,000 / -5,000 / -35,000 四档期末结余；确认同笔核销后待付降至 95,000。
4. 负责人复核、指标受控问答、受限排程与月末结转（V3.0/V3.2/V4 SG-13/16/17）：
   - 指标层与受控问答逐项重算 -5,000 并拦截流水推算利润请求；
   - 受限排程锁定工资 70,000 与房租 25,000，诊断缺口 5,000 不可行原因；
   - 月末结转生成 30,000 借贷平衡只读凭证草稿（posted=False），海岚商贸 50,000 标记允许跨期结转不阻断复核，
     4 项缺会计依据经营指标显式标记 uncomputable_missing_accounting_basis；
   - 另验证多企业全模块严格隔离。
"""
from __future__ import annotations

import base64
from datetime import date, timedelta
from decimal import Decimal
import json
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import ledger
from spendguard.app.workspace import Workspace
from spendguard.ingest import sample

TODAY = date.today()
AS_OF = TODAY.isoformat()
CLOSE_PERIOD = TODAY.strftime("%Y-%m")


@pytest.fixture
def enterprise_http(live_app, monkeypatch):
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


def test_full_three_department_story_v2_to_v4_end_to_end(enterprise_http):
    _, make_client = enterprise_http
    c = make_client("澄海设备有限公司")
    other = make_client("隔离对照企业")

    d_minus_30 = (TODAY - timedelta(days=30)).isoformat()
    d_minus_20 = (TODAY - timedelta(days=20)).isoformat()
    d_minus_14 = (TODAY - timedelta(days=14)).isoformat()
    d_minus_10 = (TODAY - timedelta(days=10)).isoformat()
    d_minus_6 = (TODAY - timedelta(days=6)).isoformat()
    d_minus_5 = (TODAY - timedelta(days=5)).isoformat()
    d_minus_4 = (TODAY - timedelta(days=4)).isoformat()
    d_plus_1 = (TODAY + timedelta(days=1)).isoformat()
    d_plus_2 = (TODAY + timedelta(days=2)).isoformat()
    d_plus_3 = (TODAY + timedelta(days=3)).isoformat()
    d_plus_6 = (TODAY + timedelta(days=6)).isoformat()

    # =========================================================================
    # 阶段一：采购申请（V2.0 · SG-05 合同义务 + SG-06 预算 + SG-07 付款日历）
    # =========================================================================
    # 1. 导入含 30,000 在途付款的企业账本（截至审核日）
    csv_text = f"{ledger.HEADER}\nC-0621,R-0618,INV-0618,{sample.SUPPLIER},{d_minus_6},在途,30000.00"
    led = c("ledger", {"version": 0, "as_of": AS_OF, "csv_text": csv_text, "complete": True})
    assert led["version"] == 1

    # 2. 提取并人工确认 12 万合同付款义务（首期 30% = 36,000，尾款 70% = 84,000 验收后 30 天）
    source_text = (
        "[[PAGE 1]]\n第二条 合同总金额：120000.00元。\n"
        "[[PAGE 2]]\n4.2 首期预付款 30%（N1），合同生效后支付。\n"
        "4.3 验收尾款 70%（N2），验收合格后30日内支付。\n"
    )
    ob_sub = c(f"obligations/extract?as_of={AS_OF}", {
        "contract_no": "C-0621", "supplier": sample.SUPPLIER, "version": 0,
        "doc_version": "V1.0", "doc_role": "main", "source_file": "c0621.txt",
        "source_text": source_text, "signed_on": d_minus_30, "effective_from": d_minus_20,
    })
    prop_id = ob_sub["documents"][0]["proposal_id"]
    c(f"obligations/confirm?as_of={AS_OF}", {
        "contract_no": "C-0621", "version": 1, "proposal_id": prop_id,
        "action": "confirm", "reviewer": "CFO", "reference": "STORY-OB-1",
    })

    # 3. 登记独立部门预算 100,000 并预占在途 30,000（预算与合同额度独立核算）
    c(f"budgets?as_of={AS_OF}", {
        "version": 0, "budget_id": "BUD-PUR-Q2", "scope_kind": "department", "department": "采购部",
        "period": "2026", "period_start": "2026-01-01", "period_end": "2099-12-31",
        "limit_amount": "100000.00", "occurred_on": d_minus_20, "operator": "CFO", "reference": "STORY-BUD-1",
    })
    c(f"budgets/reserve?as_of={AS_OF}", {
        "version": 1, "budget_id": "BUD-PUR-Q2", "contract_no": "C-0621", "request_no": "R-0618",
        "amount": "30000.00", "occurred_on": d_minus_6, "operator": "FIN", "reference": "STORY-BUD-RES-1",
    })

    # 4. 提交 20,000 五单付款申请 R-0624 → 部门预算充足（70k）但合同到期余 6k，触发 payment_term_violation（超额 14,000）
    sessions = {}
    b64 = base64.b64encode(b"synthetic-story-doc").decode()
    for kind, fields in sample.DOCUMENTS.items():
        draft = c("ingest/extract", {
            "filename": f"{kind.value}.txt", "content_b64": b64, "doc_type": kind.value, "manual": True,
        })
        vals = dict(fields)
        vals["contract_no"] = "C-0621"
        if "total_amount" in vals:
            vals["total_amount"] = "120000.00"
        if "amount" in vals:
            vals["amount"] = "120000.00"
        if "line_items" in vals:
            vals["line_items"] = '[{"sku":"SRV","quantity":"10","unit_price":"12000.00"}]'
        if "lines" in vals:
            vals["lines"] = '[{"sku":"SRV","qty_ordered":"10","qty_received":"10"}]'
        if "effective_to" in vals:
            vals["effective_to"] = "2099-12-31"
        if "created_on" in vals:
            vals["created_on"] = d_minus_10
        if "received_on" in vals:
            vals["received_on"] = d_minus_5
        if "issued_on" in vals:
            vals["issued_on"] = AS_OF
        if "submitted_on" in vals:
            vals["submitted_on"] = AS_OF
        if "request_no" in vals:
            vals["request_no"] = "R-0624"
        if "requested_amount" in vals:
            vals["requested_amount"] = "20000.00"
        c("ingest/confirm", {"session_id": draft["session_id"], "values": vals, "revision": 0})
        sessions[kind.value] = draft["session_id"]

    audit = c("ingest/bundle", {"sessions": sessions, "as_of": AS_OF, "budget": {"department": "采购部"}})
    assert audit["can_pay"] is False
    assert audit["budget_review"]["passed"] is True  # 部门预算可用 70k 足够，证明预算与合同额度独立核算
    assert "payment_term_violation" in audit["actual"]
    assert audit["report_id"]

    # 校验付款日历：首期到期 36k、在途 30k、暂缓 20k 超额 14k 且不计入已承诺支出
    cal = c(f"calendar?as_of={AS_OF}&upcoming_days=30")
    assert cal["due_total"]["amount"] == "36000.00"
    assert cal["in_flight_amount"]["amount"] == "30000.00"
    assert cal["committed_outflow"]["amount"] == "30000.00"
    assert cal["held_amount"]["amount"] == "20000.00"
    assert cal["held_requests"][0]["overage_amount"]["amount"] == "14000.00"
    assert cal["held_requests"][0]["included_in_committed"] is False

    # =========================================================================
    # 阶段二：出纳对账（V2.1 · SG-08 未结项与流水 + SG-09 候选 + SG-10 核销）
    # =========================================================================
    c("cashflow/opening-balance", {
        "version": 0, "account_label": "工行基本户", "as_of": AS_OF, "balance_amount": "120000.00",
        "balance_timing": "start_of_day", "operator": "CASHIER", "reference": "STORY-OB-BAL",
    })
    c("cashflow/events", {
        "version": 1, "category": "payroll", "direction": "outflow", "title": "本月工资",
        "counterparty": "员工薪酬", "amount": "70000.00", "scheduled_on": d_plus_2,
        "certainty": "committed", "operator": "HR-FIN", "reference": "STORY-PAY-06",
    })
    c("cashflow/events", {
        "version": 2, "category": "rent", "direction": "outflow", "title": "本月房租",
        "counterparty": "园区物业", "amount": "25000.00", "scheduled_on": d_plus_3,
        "certainty": "committed", "operator": "ADMIN-FIN", "reference": "STORY-RENT-06",
    })
    oi = c("open-items/import", {
        "batch_id": "STORY-OI",
        "items": [
            {"counterparty": sample.SUPPLIER, "direction": "payable", "source_type": "payment_request", "source_ref": "R-0618", "original_amount": "30000.00", "issued_on": d_minus_6, "due_on": d_plus_1},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0610", "original_amount": "32000.00", "issued_on": d_minus_30, "due_on": d_minus_14},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0620", "original_amount": "18000.00", "issued_on": d_minus_20, "due_on": d_minus_4},
        ],
    })
    oi_ids = {x["source_ref"]: x["item_id"] for x in oi["items"]}
    c("bank-entries/import", {
        "batch_id": "STORY-BK",
        "entries": [
            {"account_label": "工行基本户", "bank_txn_id": "B-0624", "direction": "outflow", "booked_on": AS_OF, "amount": "30000.00", "counterparty": sample.SUPPLIER, "memo": "R-0618 货款"},
        ],
    })

    # =========================================================================
    # 阶段三：应收管理与七日资金预测（V2.2 · SG-11 应收 + SG-12 七日预测双情景）
    # =========================================================================
    # 客户承诺回款 20,000 + 生成本地催收草稿 → 真实应收仍恒为 50,000，草稿不发信
    ar_p = c(f"receivables/promises?as_of={AS_OF}", {
        "version": 0, "counterparty": "海岚商贸", "open_item_ids": [oi_ids["AR-0610"]],
        "promised_amount": "20000.00", "expected_on": d_plus_2, "owner_person": "AR-WANG", "reference": "STORY-PR-1",
    })
    assert ar_p["total_remaining"]["amount"] == "50000.00"
    assert ar_p["total_promised"]["amount"] == "20000.00"

    ar_d = c("receivables/drafts", {"counterparty": "海岚商贸", "as_of": AS_OF, "author": "AR-WANG"})
    assert ar_d["last_record"]["sent"] is False

    # 确认匹配前：银行余额 90,000，并排呈现 45,000 / 15,000 / -5,000 / -35,000 四档结余，暂缓申请 R-0624 排除出流出
    fc_before = c(f"cashflow/forecast?as_of={AS_OF}&horizon_days=7&partial_ar_amount=20000.00")
    assert fc_before["current_bank_balance"] == "90000.00"
    assert fc_before["has_unconfirmed_match_ambiguity"] is True
    assert len(fc_before["excluded_held_requests"]) == 1
    by_id = {s["scenario_id"]: s["ending_balance"] for s in fc_before["scenarios"]}
    assert by_id["full_assume_matched"] == "45000.00"
    assert by_id["partial_assume_matched"] == "15000.00"
    assert by_id["delayed_assume_matched"] == "-5000.00"
    assert by_id["delayed_assume_unrelated"] == "-35000.00"

    # 人工确认 B-0624 ↔ R-0618 同笔核销 → 消除匹配歧义，未来待付降至 95,000
    cands = c("reconciliation/candidates")["candidates"]
    assert len(cands) == 1
    c("reconciliation/decide", {
        "version": 0, "candidate_id": cands[0]["candidate_id"], "action": "confirm",
        "reviewer": "CFO", "reference": "STORY-REC-1", "decided_on": AS_OF,
    })
    fc_after = c(f"cashflow/forecast?as_of={AS_OF}&horizon_days=7&partial_ar_amount=20000.00")
    assert fc_after["has_unconfirmed_match_ambiguity"] is False
    by_id_after = {s["scenario_id"]: (s["total_outflow"], s["ending_balance"]) for s in fc_after["scenarios"]}
    assert by_id_after["full_confirmed"] == ("95000.00", "45000.00")
    assert by_id_after["partial_confirmed"] == ("95000.00", "15000.00")
    assert by_id_after["delayed_confirmed"] == ("95000.00", "-5000.00")

    # =========================================================================
    # 阶段四：负责人复核、指标问答、受限排程与月末结转（V3.0–V4）
    # =========================================================================
    # 1. SG-13 指标查询与受控问答：严格逐项重算 -5,000，拒绝流水推算利润
    m_gap = c(f"metrics/query?metric_id=cashflow_7d_gap&as_of={AS_OF}&horizon_days=7&scenario_mode=delayed")
    assert m_gap["summary_value"] == "-5000.00"
    assert m_gap["recomputed_from_items"] == "-5000.00"
    assert m_gap["versions"]["allocation_version"] >= 1

    qa_ok = c("assistant/ask", {"question": "为什么预计月底缺钱？", "as_of": AS_OF, "horizon_days": 7})
    assert qa_ok["refused"] is False and "-5000.00" in qa_ok["answer_summary"]
    qa_no = c("assistant/ask", {"question": "帮我从银行流水算一下本月净利润", "as_of": AS_OF})
    assert qa_no["refused"] is True and qa_no["routed_intent"] == "unsupported_action"

    # 2. SG-16 受限排程（锁定工资 70k + 房租 25k，对 90k 余额精确诊断 5k 缺口）
    sched = c("scheduling/simulate", {
        "as_of": AS_OF, "horizon_end": d_plus_6, "opening_balance": "90000.00", "min_cash_buffer": "0.00",
        "obligations": [
            {"obligation_id": "OB-PAY", "label": "本月工资", "counterparty": "员工薪酬", "category": "payroll", "amount": "70000.00", "original_due_on": d_plus_2, "negotiable": False},
            {"obligation_id": "OB-RENT", "label": "本月房租", "counterparty": "园区物业", "category": "rent", "amount": "25000.00", "original_due_on": d_plus_3, "negotiable": False},
        ],
    })
    assert sched["feasible"] is False and sched["simulation_only"] is True
    assert sched["simulated_min_balance"] == "-5000.00"
    assert any("缺口 ¥5000.00" in r for r in sched["infeasibility_reasons"])

    # 3. SG-17 月末结转：B-0624 已核销故无阻断项（ready=True），生成 30,000 借贷平衡只读草稿，
    #    海岚商贸 50,000 未收款允许跨期结转，4 项缺会计依据经营指标全标无法计算
    close = c(f"close/month-end?period={CLOSE_PERIOD}&as_of={AS_OF}")
    assert close["formal_close_executed"] is False
    assert close["ready_for_close_review"] is True
    assert close["blocking_count"] == 0
    assert close["unmatched_bank_total"]["amount"] == "0.00"
    assert close["carry_forward_ar_total"]["amount"] == "50000.00"
    assert len(close["voucher_drafts"]) == 1
    vd = close["voucher_drafts"][0]
    assert vd["status"] == "draft_only" and vd["posted"] is False
    dr = sum((Decimal(l["amount"]["amount"]) for l in vd["lines"] if l["side"] == "debit"), Decimal("0.00"))
    cr = sum((Decimal(l["amount"]["amount"]) for l in vd["lines"] if l["side"] == "credit"), Decimal("0.00"))
    assert dr == cr == Decimal("30000.00")
    assert len(close["management_metrics"]) == 4
    assert all(m["status"] == "uncomputable_missing_accounting_basis" and m["value"] is None for m in close["management_metrics"])

    # 4. 全链路多企业隔离核查：隔离对照企业完全看不到澄海设备的日历、预测、指标或月结凭证草稿
    assert other(f"calendar?as_of={AS_OF}")["held_amount"]["amount"] == "0.00"
    assert other(f"cashflow/forecast?as_of={AS_OF}")["current_bank_balance"] == "0.00"
    assert other(f"metrics/query?metric_id=receivable_aging_summary&as_of={AS_OF}")["summary_value"] == "0.00"
    other_close = other(f"close/month-end?period={CLOSE_PERIOD}&as_of={AS_OF}")
    assert other_close["carry_forward_ar_total"]["amount"] == "0.00" and other_close["voucher_drafts"] == []
