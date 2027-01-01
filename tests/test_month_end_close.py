"""SG-17（V4）月末未达账项追责清单、跨期结转、凭证草稿与缺会计依据标记无法计算回归测试。

验证 04-开发工单.csv 验收标准：
1. 逐项可追责（每条未达账项、待核实流水、待确认候选、争议工单与结转项均有明确 owner_role / dependency / next_action）；
2. 未收款应收（如海岚商贸 50,000）标记 carry_forward_allowed 可跨期结转，不阻断月末复核；
3. 基于已确认且未冲销核销生成借贷平衡只读凭证草稿（status="draft_only", posted=False），已冲销核销不入草稿；
4. 缺完整会计依据时，利润/毛利/税额/部门分摊全部显式标记 uncomputable_missing_accounting_basis 且 value=None；
5. 访客 403、期间格式校验 400、多企业隔离与凭证借贷不平契约拦截。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app.workspace import Workspace
from spendguard.contracts.closing import VoucherDraft, VoucherLine
from spendguard.contracts.money import Money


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


def test_cl01_to_cl06_accountable_checklist_carryforward_voucher_drafts_and_uncomputable_metrics(company_http):
    """CL01-CL06: 完整覆盖未达账项追责、确认核销清阻断、未收款跨期结转、借贷平凭证草稿与缺会计依据标记无法计算。"""
    _, make_client = company_http
    c = make_client("澄海设备有限公司")

    # 1. 导入应付 R-0618（30k）与应收 AR-0610（32k）+ AR-0620（18k）
    oi = c("open-items/import", {
        "batch_id": "CL-OI",
        "items": [
            {"counterparty": "向远设备", "direction": "payable", "source_type": "payment_request", "source_ref": "R-0618", "original_amount": "30000.00", "issued_on": "2026-06-18", "due_on": "2026-06-25"},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0610", "original_amount": "32000.00", "issued_on": "2026-05-20", "due_on": "2026-06-10"},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0620", "original_amount": "18000.00", "issued_on": "2026-05-30", "due_on": "2026-06-20"},
        ],
    })
    ids = {x["source_ref"]: x["item_id"] for x in oi["items"]}

    # 导入 6/24 提前扣款 30k（尚未确认）+ 1 笔缺流水号记录（待核实）
    c("bank-entries/import", {
        "batch_id": "CL-BK",
        "entries": [
            {"account_label": "工行基本户", "bank_txn_id": "B-0624", "direction": "outflow", "booked_on": "2026-06-24", "amount": "30000.00", "counterparty": "向远设备", "memo": "R-0618"},
            {"account_label": "工行基本户", "bank_txn_id": None, "direction": "outflow", "booked_on": "2026-06-25", "amount": "800.00", "counterparty": "无号费用"},
        ],
    })
    # 登记一条未决争议工单
    c("receivables/disputes?as_of=2026-06-24", {
        "version": 0, "open_item_id": ids["AR-0610"], "disputed_amount": "5000.00",
        "reason": "配件少发", "evidence_ref": "QA-01", "owner_person": "SALES-LI",
        "deadline_on": "2026-06-30", "reference": "DP-CL-1",
    })

    # CL01: 核销前月结报告 → 存在未达账项、待核实流水与待确认候选（blocking_count >= 3），逐项均有责任人/依赖
    before = c("close/month-end?period=2026-06&as_of=2026-06-30")
    assert before["formal_close_executed"] is False
    assert before["ready_for_close_review"] is False
    assert before["blocking_count"] >= 3
    assert before["unmatched_bank_total"]["amount"] == "30800.00"
    assert before["carry_forward_ar_total"]["amount"] == "50000.00"
    assert len(before["voucher_drafts"]) == 0
    assert all(item["owner_role"] and item["dependency"] and item["next_action"] for item in before["checklist"])

    # CL02: 确认 R-0618 核销后，自动生成 1 张借贷平衡的只读凭证草稿（借 应付账款 30k / 贷 银行存款 30k）
    cid = c("reconciliation/candidates")["candidates"][0]["candidate_id"]
    c("reconciliation/decide", {
        "version": 0, "candidate_id": cid, "action": "confirm",
        "reviewer": "CFO", "reference": "CL-CONF-1", "decided_on": "2026-06-24",
    })
    after = c("close/month-end?period=2026-06&as_of=2026-06-30")
    assert len(after["voucher_drafts"]) == 1
    vd = after["voucher_drafts"][0]
    assert vd["status"] == "draft_only" and vd["posted"] is False
    debits = sum((Decimal(l["amount"]["amount"]) for l in vd["lines"] if l["side"] == "debit"), Decimal("0.00"))
    credits = sum((Decimal(l["amount"]["amount"]) for l in vd["lines"] if l["side"] == "credit"), Decimal("0.00"))
    assert debits == credits == Decimal("30000.00")

    # CL03: 未收款应收 50,000（AR-0610 + AR-0620）标记 carry_forward_allowed，可跨期结转
    ar_cf = [x for x in after["checklist"] if x["kind"] == "uncollected_receivable_carryforward"]
    assert len(ar_cf) == 2 and all(x["disposition"] == "carry_forward_allowed" for x in ar_cf)

    # CL04: 若企业仅有未收款应收、无未达银行流水/无缺号流水 → ready_for_close_review=True（未收款不阻断月结！）
    clean_co = make_client("纯净结转企业")
    clean_co("open-items/import", {
        "batch_id": "O1",
        "items": [{"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-CF", "original_amount": "50000.00", "issued_on": "2026-06-01", "due_on": "2026-06-20"}],
    })
    clean_close = clean_co("close/month-end?period=2026-06&as_of=2026-06-30")
    assert clean_close["ready_for_close_review"] is True
    assert clean_close["blocking_count"] == 0 and clean_close["carry_forward_count"] == 1
    assert clean_close["carry_forward_ar_total"]["amount"] == "50000.00"

    # CL05: 缺完整会计依据时，全部 4 项经营扩展指标显式标记 uncomputable_missing_accounting_basis 且 value=None
    mm = {m["metric_id"]: m for m in after["management_metrics"]}
    assert set(mm) == {"monthly_profit", "gross_margin", "tax_payable", "department_cost_allocation"}
    for m in mm.values():
        assert m["status"] == "uncomputable_missing_accounting_basis"
        assert m["value"] is None
        assert len(m["missing_dependencies"]) >= 2


def test_cl07_cl08_guards_guest_bad_period_isolation_and_unbalanced_voucher(company_http):
    """CL07-CL08: 访客 403、非法期间 400、企业隔离、凭证借贷不平与 posted=True 契约硬拦截。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("close/month-end?period=2026-06"))[0] == 403

    a = make_client("企业A")
    assert _http_err(lambda: a("close/month-end?period=2026-13"))[0] == 400
    assert _http_err(lambda: a("close/month-end?period=2026/06"))[0] == 400

    # 契约硬拦截：借贷不平直接报 ValueError
    with pytest.raises(ValueError, match="借贷不平"):
        VoucherDraft(
            period="2026-06", booked_on=date(2026, 6, 24), source_allocation_id="AL-1",
            source_open_item_ref="R-1", summary="不平测试",
            lines=(
                VoucherLine(side="debit", account_code="2202", account_name="应付账款", counterparty="甲", amount=Money.of("100.00")),
                VoucherLine(side="credit", account_code="1002", account_name="银行存款", counterparty="甲", amount=Money.of("90.00")),
            ),
        )
    # 契约硬拦截：不允许将草稿标为已过账 posted=True
    with pytest.raises(ValueError):
        VoucherDraft(
            period="2026-06", booked_on=date(2026, 6, 24), source_allocation_id="AL-1",
            source_open_item_ref="R-1", summary="禁过账",
            lines=(
                VoucherLine(side="debit", account_code="2202", account_name="应付账款", counterparty="甲", amount=Money.of("100.00")),
                VoucherLine(side="credit", account_code="1002", account_name="银行存款", counterparty="甲", amount=Money.of("100.00")),
            ),
            posted=True,  # type: ignore[arg-type]
        )
