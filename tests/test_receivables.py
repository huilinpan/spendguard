"""SG-11（V2.2）应收账龄、争议工单、回款承诺与本地催收草稿回归测试。

重点验证规划验收标准：
1. 登记或更新回款承诺绝不冲减真实应收余额（promises_reduce_real_ar=False）；
2. 海岚商贸两张发票（32,000 + 18,000）支持按核销分配部分回款，真实应收仅随已确认核销扣减；
3. 争议工单保留证据与处置轨迹；
4. 本地催收跟进草稿恒为 local_draft_only 且 sent=False，绝不发信。
"""
from __future__ import annotations

from datetime import date
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import http_models, receivables, reconciliation
from spendguard.app.workspace import Database, Workspace
from spendguard.contracts.money import Money
from spendguard.contracts.receivables import CollectionDraft
from spendguard.match.receivables import classify_aging_bucket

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


def test_ar01_aging_bucket_boundaries():
    """AR01: 账龄五档分桶边界准确。"""
    assert classify_aging_bucket(0) == "current"
    assert classify_aging_bucket(1) == "1_30"
    assert classify_aging_bucket(30) == "1_30"
    assert classify_aging_bucket(31) == "31_60"
    assert classify_aging_bucket(60) == "31_60"
    assert classify_aging_bucket(61) == "61_90"
    assert classify_aging_bucket(90) == "61_90"
    assert classify_aging_bucket(91) == "over_90"


def test_ar02_to_ar07_canonical_story_promises_disputes_partial_collection_and_local_draft(company_http):
    """AR02-AR07: 海岚商贸 32k+18k 逾期账龄、承诺更新不冲减应收、两张发票部分回款分配、争议开闭与不发信本地草稿。"""
    _, make_client = company_http
    c = make_client("澄海设备有限公司")

    # 导入海岚商贸两张逾期发票 + 一笔应付（验证应付不混入应收账龄）+ 一笔长期逾期客户
    oi = c("open-items/import", {
        "batch_id": "AR-SEED",
        "items": [
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0610", "contract_no": "SC-1", "original_amount": "32000.00", "issued_on": "2026-05-20", "due_on": "2026-06-10"},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0620", "contract_no": "SC-1", "original_amount": "18000.00", "issued_on": "2026-05-30", "due_on": "2026-06-20"},
            {"counterparty": "老账客户", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-OLD", "original_amount": "10000.00", "issued_on": "2026-01-01", "due_on": "2026-03-01"},
            {"counterparty": "向远设备", "direction": "payable", "source_type": "payment_request", "source_ref": "R-0618", "original_amount": "30000.00", "issued_on": "2026-06-18", "due_on": "2026-06-25"},
        ],
    })
    ids = {x["source_ref"]: x["item_id"] for x in oi["items"]}

    # AR02: 2026-06-24 账龄快照：AR-0610 逾期 14 天，AR-0620 逾期 4 天，AR-OLD 逾期 115 天（over_90）
    s0 = c("receivables/aging?as_of=2026-06-24")
    assert s0["total_original"]["amount"] == "60000.00"
    assert s0["total_remaining"]["amount"] == "60000.00"
    assert s0["promises_reduce_real_ar"] is False
    inv_map = {x["source_ref"]: x for x in s0["invoices"]}
    assert "R-0618" not in inv_map
    assert inv_map["AR-0610"]["overdue_days"] == 14 and inv_map["AR-0610"]["bucket"] == "1_30"
    assert inv_map["AR-0620"]["overdue_days"] == 4 and inv_map["AR-0620"]["bucket"] == "1_30"
    assert inv_map["AR-OLD"]["overdue_days"] == 115 and inv_map["AR-OLD"]["bucket"] == "over_90"

    # AR03: 登记客户回款承诺 50,000（预计 6/26）→ 随后更新承诺为 20,000（预计 6/28）
    # 硬校验：两次承诺变更均绝不冲减真实应收余额（仍为 60,000.00）！
    p1 = c("receivables/promises?as_of=2026-06-24", {
        "version": 0, "counterparty": "海岚商贸", "open_item_ids": [ids["AR-0610"], ids["AR-0620"]],
        "promised_amount": "50000.00", "expected_on": "2026-06-26", "owner_person": "AR-ZHANG",
        "reference": "PM-REF-1", "note": "客户口头承诺 26 日全额回款", "idempotency_key": "K-PM-1",
    })
    assert p1["total_remaining"]["amount"] == "60000.00"
    assert p1["total_promised"]["amount"] == "50000.00"
    p1_id = p1["last_record"]["promise_id"]

    # 幂等键重放无副作用
    p1_dup = c("receivables/promises?as_of=2026-06-24", {
        "version": 0, "counterparty": "海岚商贸", "open_item_ids": [ids["AR-0610"], ids["AR-0620"]],
        "promised_amount": "50000.00", "expected_on": "2026-06-26", "owner_person": "AR-ZHANG",
        "reference": "PM-REF-1", "idempotency_key": "K-PM-1",
    })
    assert p1_dup["duplicate"] is True and p1_dup["receivables_version"] == 1

    # 更新承诺为 20,000（预计 6/28），原承诺保留于 promises 历史，有效承诺切换为 20,000，真实应收依然 60,000.00
    p2 = c("receivables/promises?as_of=2026-06-24", {
        "version": 1, "counterparty": "海岚商贸", "open_item_ids": [ids["AR-0610"], ids["AR-0620"]],
        "promised_amount": "20000.00", "expected_on": "2026-06-28", "owner_person": "AR-ZHANG",
        "supersedes_promise_id": p1_id, "reference": "PM-REF-2", "note": "客户改约先付 2 万",
    })
    assert p2["receivables_version"] == 2
    assert len(p2["promises"]) == 2 and len(p2["active_promises"]) == 1
    assert p2["total_promised"]["amount"] == "20000.00"
    assert p2["total_remaining"]["amount"] == "60000.00"

    # 若推进至 6/29 且仍未回款 → 承诺标记违约 broken_promise=True
    s_broken = c("receivables/aging?as_of=2026-06-29")
    hl = next(x for x in s_broken["customers"] if x["counterparty"] == "海岚商贸")
    assert hl["has_broken_promise"] is True

    # AR04: 登记争议工单（AR-0610 中 5,000 元验收争议）→ 争议不冲减真实应收，单列 disputed_total
    d1 = c("receivables/disputes?as_of=2026-06-24", {
        "version": 2, "open_item_id": ids["AR-0610"], "disputed_amount": "5000.00",
        "reason": "现场安装配件少发 2 套", "evidence_ref": "QA-IMG-0623",
        "owner_person": "SALES-LI", "deadline_on": "2026-06-30", "reference": "DP-REF-1",
    })
    assert d1["total_remaining"]["amount"] == "60000.00"
    assert d1["total_disputed"]["amount"] == "5000.00"
    d1_id = d1["last_record"]["dispute_id"]

    # 解决争议 → 追加 resolved 记录，原争议保留在历史 disputes 中，open_disputes 清零
    d2 = c("receivables/disputes?as_of=2026-06-25", {
        "version": 3, "open_item_id": ids["AR-0610"], "disputed_amount": "5000.00",
        "reason": "现场安装配件少发 2 套", "evidence_ref": "QA-SIGN-0625",
        "owner_person": "SALES-LI", "deadline_on": "2026-06-30", "status": "resolved",
        "supersedes_dispute_id": d1_id, "resolution_note": "已补发配件并获客户签收", "reference": "DP-REF-2",
    })
    assert len(d2["disputes"]) == 2 and len(d2["open_disputes"]) == 0
    assert d2["total_disputed"]["amount"] == "0.00"

    # AR05: 真实银行到账 20,000 并部分分配至海岚商贸两张发票（AR-0610 12k + AR-0620 8k）→ 真实应收精准减少 20k
    bk = c("bank-entries/import", {
        "batch_id": "BK-AR-1",
        "entries": [{"account_label": "工行基本户", "bank_txn_id": "TX-HL-20K", "direction": "inflow", "booked_on": "2026-06-26", "amount": "20000.00", "counterparty": "海岚商贸"}],
    })
    bid = bk["entries"][0]["entry_id"]
    c("reconciliation/allocations", {
        "version": 0,
        "legs": [
            {"bank_entry_id": bid, "open_item_id": ids["AR-0610"], "amount": "12000.00"},
            {"bank_entry_id": bid, "open_item_id": ids["AR-0620"], "amount": "8000.00"},
        ],
        "reviewer": "CFO", "reference": "AL-HL-20K", "decided_on": "2026-06-26",
    })
    s_after = c("receivables/aging?as_of=2026-06-26")
    hl_after = next(x for x in s_after["customers"] if x["counterparty"] == "海岚商贸")
    assert hl_after["original_total"]["amount"] == "50000.00"
    assert hl_after["allocated_total"]["amount"] == "20000.00"
    assert hl_after["remaining_total"]["amount"] == "30000.00"
    inv_after = {x["source_ref"]: x for x in s_after["invoices"]}
    assert inv_after["AR-0610"]["remaining_amount"]["amount"] == "20000.00"
    assert inv_after["AR-0620"]["remaining_amount"]["amount"] == "10000.00"

    # AR06-AR07: 生成并保存本地催收草稿 → 自动引用未结余额 30,000 及两张发票，sent 恒为 False，绝不发送
    dr = c("receivables/drafts?as_of=2026-06-26", {
        "version": 4, "counterparty": "海岚商贸", "author": "AR-ZHANG", "note": "电话前准备",
    })
    draft = dr["last_record"]
    assert draft["sent"] is False
    assert draft["delivery_mode"] == "local_draft_only"
    assert draft["total_remaining"]["amount"] == "30000.00"
    assert "AR-0610" in draft["body"] and "AR-0620" in draft["body"]
    assert "未通过任何外部通道发送" in draft["body"]


def test_ar08_to_ar11_guards_validation_guest_isolation_and_contract(company_http):
    """AR08-AR11: 禁止对应付挂承诺/争议、争议超剩余 400、float 400、访客 403、企业隔离与草稿禁发契约。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("receivables/aging"))[0] == 403
    assert _http_err(lambda: guest("receivables/drafts", {"counterparty": "甲", "author": "A"}))[0] == 403

    a = make_client("企业A")
    b = make_client("企业B")
    oi = a("open-items/import", {
        "batch_id": "O1",
        "items": [
            {"counterparty": "客户甲", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-1", "original_amount": "10000.00", "issued_on": "2026-06-01", "due_on": "2026-06-10"},
            {"counterparty": "供应商乙", "direction": "payable", "source_type": "payment_request", "source_ref": "AP-1", "original_amount": "10000.00", "issued_on": "2026-06-01", "due_on": "2026-06-10"},
        ],
    })
    ar_id = next(x["item_id"] for x in oi["items"] if x["source_ref"] == "AR-1")
    ap_id = next(x["item_id"] for x in oi["items"] if x["source_ref"] == "AP-1")

    # 应付不能挂回款承诺（400）
    assert _http_err(lambda: a("receivables/promises", {
        "version": 0, "counterparty": "供应商乙", "open_item_ids": [ap_id],
        "promised_amount": "5000.00", "expected_on": "2026-06-20", "owner_person": "A", "reference": "P-BAD",
    }))[0] == 400

    # 争议金额超过剩余应收（400）
    assert _http_err(lambda: a("receivables/disputes", {
        "version": 0, "open_item_id": ar_id, "disputed_amount": "10000.01",
        "reason": "超额", "evidence_ref": "EV-1", "owner_person": "A", "deadline_on": "2026-06-30", "reference": "D-BAD",
    }))[0] == 400

    # float 拒绝（400）
    assert _http_err(lambda: a("receivables/promises", {
        "version": 0, "counterparty": "客户甲", "open_item_ids": [ar_id],
        "promised_amount": 5000.5, "expected_on": "2026-06-20", "owner_person": "A", "reference": "P-FLT",
    }))[0] == 400

    # 企业 B 严格隔离
    assert b("receivables/aging?as_of=2026-06-24")["total_remaining"]["amount"] == "0.00"
    assert _http_err(lambda: b("receivables/promises", {
        "version": 0, "counterparty": "客户甲", "open_item_ids": [ar_id],
        "promised_amount": "1000.00", "expected_on": "2026-06-20", "owner_person": "B", "reference": "P-ISO",
    }))[0] == 404

    # 契约硬约束：CollectionDraft 绝不允许 sent=True
    with pytest.raises(ValueError):
        CollectionDraft(
            counterparty="甲", as_of=date(2026, 6, 24), open_item_ids=("OI-1",),
            total_remaining=Money.of("100.00"), subject="s", body="b",
            sent=True, author="A", created_on=date(2026, 6, 24),  # type: ignore[arg-type]
        )


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_ar12_postgres_receivables_persistence():
    db = Database(PG, signup="team-invite")
    try:
        tok = db.authenticate(
            {"login": f"ar_pg_{secrets.token_hex(6)}", "company": "PG应收企业", "password": secrets.token_hex(12), "invite": "team-invite"},
            create=True,
        )
        space = db.resolve(tok)
        oi = reconciliation.import_open_items(space, http_models.OpenItemImportRequest(
            batch_id="PG1",
            items=[http_models.OpenItemInput(counterparty="海岚商贸", direction="receivable", source_type="invoice", source_ref="AR-PG-1", original_amount="32000.00", issued_on=date(2026, 6, 1), due_on=date(2026, 6, 10))],
        ))
        res = receivables.record_promise(space, http_models.PaymentPromiseRequest(
            version=0, counterparty="海岚商贸", open_item_ids=[oi["items"][0]["item_id"]],
            promised_amount="32000.00", expected_on=date(2026, 6, 26), owner_person="AR1", reference="PG-PM-1",
        ), as_of=date(2026, 6, 24))
        assert res["total_remaining"]["amount"] == "32000.00" and res["total_promised"]["amount"] == "32000.00"
    finally:
        db.close()
