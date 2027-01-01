"""SG-10（V2.1）部分核销、拆分/合并核销、反向冲销与并发事务控制回归测试。

全部使用合成人民币往来与流水，验证：
1. 两端不超额（银行流水剩余与未结项剩余均在单事务内校验）；
2. 重复确认（幂等键与并发竞争）最多生效一次；
3. 反向冲销保留原流水、原未结项与原核销记录，精确恢复两端余额。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import http_models, reconciliation
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts.money import Money
from spendguard.contracts.reconciliation import Allocation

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


def _seed_ar(client):
    o = client("open-items/import", {
        "batch_id": "OI-AR",
        "items": [
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0610", "original_amount": "32000.00", "issued_on": "2026-06-01", "due_on": "2026-06-10"},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0620", "original_amount": "18000.00", "issued_on": "2026-06-05", "due_on": "2026-06-20"},
        ],
    })
    b = client("bank-entries/import", {
        "batch_id": "BK-AR",
        "entries": [
            {"account_label": "工行基本户", "bank_txn_id": "TX-AR-20K", "direction": "inflow", "booked_on": "2026-06-26", "amount": "20000.00", "counterparty": "海岚商贸", "memo": "部分回款"},
            {"account_label": "工行基本户", "bank_txn_id": "TX-AR-30K", "direction": "inflow", "booked_on": "2026-06-28", "amount": "30000.00", "counterparty": "海岚商贸", "memo": "余款结清"},
        ],
    })
    return (
        {i["source_ref"]: i["item_id"] for i in o["items"]},
        {e["bank_txn_id"]: e["entry_id"] for e in b["entries"]},
    )


def test_al01_al02_partial_split_and_combine_allocations_update_balances(company_http):
    """AL01-AL02: 20,000 部分回款拆分至两张发票（12,000 + 8,000），再由 30,000 结清剩余余额。"""
    _, make_client = company_http
    c = make_client("核销实测公司")
    items, banks = _seed_ar(c)

    # 1. 部分回款 20,000 拆分核销：AR-0610 12,000 + AR-0620 8,000
    r1 = c("reconciliation/allocations", {
        "version": 0,
        "legs": [
            {"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0610"], "amount": "12000.00"},
            {"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0620"], "amount": "8000.00"},
        ],
        "reviewer": "CFO",
        "reference": "AL-REF-1",
        "decided_on": "2026-06-26",
        "evidence_note": "客户指定两张发票按比例先冲抵",
        "idempotency_key": "idem-al-1",
    })
    assert r1["version"] == 2
    assert r1["active_count"] == 2 and r1["duplicate"] is False
    ib = {x["source_ref"]: x for x in r1["item_balances"]}
    bb = {x["bank_txn_id"]: x for x in r1["bank_balances"]}
    assert bb["TX-AR-20K"]["remaining_amount"] == "0.00" and bb["TX-AR-20K"]["settled"] is True
    assert ib["AR-0610"]["remaining_amount"] == "20000.00" and ib["AR-0610"]["settled"] is False
    assert ib["AR-0620"]["remaining_amount"] == "10000.00" and ib["AR-0620"]["settled"] is False

    # GET /api/open-items 和 /api/bank-entries 同步反映实时推导余额
    oi_view = c("open-items")
    assert oi_view["receivable_total"] == "50000.00"
    assert oi_view["receivable_remaining"] == "30000.00"

    # AL08: remaining_only=true 精准发现 30,000 流水 = 20,000 + 10,000 的 1:N 剩余组合候选！
    rem_cands = c("reconciliation/candidates?window_days=30&remaining_only=true")
    splits = [x for x in rem_cands["candidates"] if x["kind"] == "split_1toN"]
    assert len(splits) == 1 and splits[0]["total_bank_amount"] == "30000.00"

    # 2. 用 30,000 流水结清两张发票余款
    r2 = c("reconciliation/allocations", {
        "version": 2,
        "legs": [
            {"bank_entry_id": banks["TX-AR-30K"], "open_item_id": items["AR-0610"], "amount": "20000.00"},
            {"bank_entry_id": banks["TX-AR-30K"], "open_item_id": items["AR-0620"], "amount": "10000.00"},
        ],
        "reviewer": "CFO",
        "reference": "AL-REF-2",
        "decided_on": "2026-06-28",
    })
    assert r2["version"] == 4
    assert all(x["settled"] and x["remaining_amount"] == "0.00" for x in r2["item_balances"])
    assert all(x["settled"] and x["remaining_amount"] == "0.00" for x in r2["bank_balances"])


def test_al03_al04_two_sided_over_allocation_blocked_atomically(company_http):
    """AL03-AL04: 银行流水端超额与未结项端超额均返回 409 且整批原子回滚，不写入部分数据。"""
    _, make_client = company_http
    c = make_client("防超额公司")
    items, banks = _seed_ar(c)

    # AL03: 流水 20,000 试图拆分核销 15,000 + 6,000 = 21,000（流水端超额 1,000）→ 409 原子拒绝
    code, err = _http_err(lambda: c("reconciliation/allocations", {
        "version": 0,
        "legs": [
            {"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0610"], "amount": "15000.00"},
            {"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0620"], "amount": "6000.00"},
        ],
        "reviewer": "CFO", "reference": "OVER-B1",
    }))
    assert code == 409 and "银行流水" in err and "禁止超额核销" in err
    assert c("reconciliation/allocations")["version"] == 0

    # AL04: 流水 30,000 试图向 18,000 发票核销 18,000.01（未结项端超额 0.01）→ 409 拒绝
    code, err = _http_err(lambda: c("reconciliation/allocations", {
        "version": 0,
        "legs": [
            {"bank_entry_id": banks["TX-AR-30K"], "open_item_id": items["AR-0620"], "amount": "18000.01"},
        ],
        "reviewer": "CFO", "reference": "OVER-I1",
    }))
    assert code == 409 and "未结项" in err and "禁止超额核销" in err

    # 先成功核销 AR-0620 ¥10,000，再试图核销 ¥8,000.01 → 409
    c("reconciliation/allocations", {
        "version": 0,
        "legs": [{"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0620"], "amount": "10000.00"}],
        "reviewer": "CFO", "reference": "OK-1",
    })
    code, err = _http_err(lambda: c("reconciliation/allocations", {
        "version": 1,
        "legs": [{"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0620"], "amount": "8000.01"}],
        "reviewer": "CFO", "reference": "OVER-I2",
    }))
    assert code == 409 and "剩余 ¥8000.00" in err


def test_al05_al06_idempotent_confirm_and_immutable_reversal_preserves_original(company_http):
    """AL05-AL06: 幂等重复确认仅生效一次；反向冲销保留原流水/原未结项/原核销，恢复两端余额且防重复冲销。"""
    _, make_client = company_http
    c = make_client("冲销验证公司")
    items, banks = _seed_ar(c)

    first = c("reconciliation/allocations", {
        "version": 0,
        "legs": [{"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0610"], "amount": "15000.00"}],
        "reviewer": "CFO", "reference": "AL-1", "idempotency_key": "K-AL-1",
    })
    alloc_id = first["last_created"][0]["allocation_id"]
    assert first["version"] == 1

    # AL05: 相同幂等键重放（即便带旧 version=0）→ duplicate=True，版本不变、不重扣
    replay = c("reconciliation/allocations", {
        "version": 0,
        "legs": [{"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0610"], "amount": "15000.00"}],
        "reviewer": "CFO", "reference": "AL-1", "idempotency_key": "K-AL-1",
    })
    assert replay["duplicate"] is True and replay["version"] == 1
    assert replay["active_count"] == 1

    # 相同幂等键换不同金额 → 409
    assert _http_err(lambda: c("reconciliation/allocations", {
        "version": 1,
        "legs": [{"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0610"], "amount": "12000.00"}],
        "reviewer": "CFO", "reference": "AL-DIFF", "idempotency_key": "K-AL-1",
    }))[0] == 409

    # AL06: 反向冲销 → 保留原核销记录（count=2: 1 allocate + 1 reverse），两端余额完全恢复！
    rev = c("reconciliation/allocations/reverse", {
        "version": 1,
        "allocation_id": alloc_id,
        "reviewer": "AUDITOR",
        "reference": "REV-1",
        "decided_on": "2026-06-27",
        "evidence_note": "客户来函确认应冲抵 AR-0620，非 AR-0610",
        "idempotency_key": "K-REV-1",
    })
    assert rev["version"] == 2
    assert rev["count"] == 2 and rev["active_count"] == 0 and rev["reversal_count"] == 1
    orig_row = next(a for a in rev["allocations"] if a["allocation_id"] == alloc_id)
    rev_row = next(a for a in rev["allocations"] if a["kind"] == "reverse")
    assert orig_row["is_reversed"] is True
    assert rev_row["reverses_allocation_id"] == alloc_id and rev_row["amount"] == "15000.00"
    assert rev_row["reviewer"] == "AUDITOR" and "AR-0620" in rev_row["evidence_note"]

    # 两端余额完全恢复，原流水和原未结项均完整保留
    assert all(x["remaining_amount"] == x["original_amount"] for x in rev["bank_balances"])
    assert all(x["remaining_amount"] == x["original_amount"] for x in rev["item_balances"])
    assert c("bank-entries")["imported_count"] == 2
    assert c("open-items")["count"] == 2

    # 幂等重放冲销无副作用
    rev_dup = c("reconciliation/allocations/reverse", {
        "version": 1, "allocation_id": alloc_id, "reviewer": "AUDITOR", "reference": "REV-1",
        "evidence_note": "重试", "idempotency_key": "K-REV-1",
    })
    assert rev_dup["duplicate"] is True and rev_dup["version"] == 2

    # 再次换键冲销同一记录 → 409；对冲销记录再冲销 → 400
    assert _http_err(lambda: c("reconciliation/allocations/reverse", {
        "version": 2, "allocation_id": alloc_id, "reviewer": "AUDITOR", "reference": "REV-2", "evidence_note": "重复冲销",
    }))[0] == 409
    assert _http_err(lambda: c("reconciliation/allocations/reverse", {
        "version": 2, "allocation_id": rev_row["allocation_id"], "reviewer": "AUDITOR", "reference": "REV-3", "evidence_note": "冲冲销",
    }))[0] == 400

    # 冲销后可将 TX-AR-20K 重新核销至 AR-0620（¥15,000）
    re_alloc = c("reconciliation/allocations", {
        "version": 2,
        "legs": [{"bank_entry_id": banks["TX-AR-20K"], "open_item_id": items["AR-0620"], "amount": "15000.00"}],
        "reviewer": "CFO", "reference": "AL-REBOOK-1",
    })
    assert re_alloc["version"] == 3 and re_alloc["active_count"] == 1
    ib = {x["source_ref"]: x for x in re_alloc["item_balances"]}
    assert ib["AR-0610"]["remaining_amount"] == "32000.00"
    assert ib["AR-0620"]["remaining_amount"] == "3000.00"


def test_al07_candidate_confirm_posts_allocation_and_rolls_back_on_insufficient_balance(company_http):
    """AL07: 确认候选同步写入 Allocation；若流水已被部分核销导致余额不足，则整事务回滚（决定与核销均不落库）。"""
    _, make_client = company_http
    c = make_client("候选核销联动公司")
    o = c("open-items/import", {
        "batch_id": "O1",
        "items": [{"counterparty": "向远设备", "direction": "payable", "source_type": "payment_request", "source_ref": "R-0618", "original_amount": "30000.00", "issued_on": "2026-06-18", "due_on": "2026-06-25"}],
    })
    b = c("bank-entries/import", {
        "batch_id": "B1",
        "entries": [{"account_label": "工行", "bank_txn_id": "B-0624", "direction": "outflow", "booked_on": "2026-06-24", "amount": "30000.00", "counterparty": "向远设备", "memo": "R-0618"}],
    })
    item_id = o["items"][0]["item_id"]
    bank_id = b["entries"][0]["entry_id"]
    cid = c("reconciliation/candidates")["candidates"][0]["candidate_id"]

    # 先直接部分核销 10,000
    c("reconciliation/allocations", {
        "version": 0,
        "legs": [{"bank_entry_id": bank_id, "open_item_id": item_id, "amount": "10000.00"}],
        "reviewer": "CFO", "reference": "PART-10K",
    })
    # 此时再确认 30,000 全额候选 → 剩余仅 20,000，409 回滚且 decision_version 保持 0
    code, err = _http_err(lambda: c("reconciliation/decide", {
        "version": 0, "candidate_id": cid, "action": "confirm", "reviewer": "CFO", "reference": "DEC-OVER",
    }))
    assert code == 409 and "禁止超额核销" in err
    assert c("reconciliation/candidates")["decision_version"] == 0
    assert c("reconciliation/allocations")["version"] == 1


def test_al09_guards_pending_identity_direction_float_guest_and_isolation(company_http):
    """AL09: 缺流水号禁止核销、方向不符 400、float 400、访客 403、企业 A/B 严格隔离。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("reconciliation/allocations"))[0] == 403
    assert _http_err(lambda: guest("reconciliation/allocations/reverse", {
        "version": 1, "allocation_id": "AL-1", "reviewer": "A", "reference": "R1", "evidence_note": "x",
    }))[0] == 403

    a = make_client("企业A")
    b = make_client("企业B")
    o = a("open-items/import", {
        "batch_id": "O1",
        "items": [{"counterparty": "甲", "direction": "payable", "source_type": "payment_request", "source_ref": "P1", "original_amount": "5000.00", "issued_on": "2026-06-01", "due_on": "2026-06-10"}],
    })
    bk = a("bank-entries/import", {
        "batch_id": "B1",
        "entries": [
            {"account_label": "工行", "bank_txn_id": None, "direction": "outflow", "booked_on": "2026-06-05", "amount": "5000.00", "counterparty": "甲"},
            {"account_label": "工行", "bank_txn_id": "TX-IN", "direction": "inflow", "booked_on": "2026-06-05", "amount": "5000.00", "counterparty": "甲"},
        ],
    })
    oid = o["items"][0]["item_id"]
    noid_bid = next(e["entry_id"] for e in bk["entries"] if e["bank_txn_id"] is None)
    in_bid = next(e["entry_id"] for e in bk["entries"] if e["bank_txn_id"] == "TX-IN")

    # 缺流水号 409
    assert _http_err(lambda: a("reconciliation/allocations", {
        "version": 0, "legs": [{"bank_entry_id": noid_bid, "open_item_id": oid, "amount": "1000.00"}],
        "reviewer": "CFO", "reference": "R-NOID",
    }))[0] == 409

    # 方向不符（收入核销应付）400
    assert _http_err(lambda: a("reconciliation/allocations", {
        "version": 0, "legs": [{"bank_entry_id": in_bid, "open_item_id": oid, "amount": "1000.00"}],
        "reviewer": "CFO", "reference": "R-DIR",
    }))[0] == 400

    # float 金额 400
    assert _http_err(lambda: a("reconciliation/allocations", {
        "version": 0, "legs": [{"bank_entry_id": in_bid, "open_item_id": oid, "amount": 1000.5}],
        "reviewer": "CFO", "reference": "R-FLT",
    }))[0] == 400

    # 企业 B 看不到也不得核销企业 A 的记录（404）
    assert b("reconciliation/allocations")["count"] == 0
    assert _http_err(lambda: b("reconciliation/allocations", {
        "version": 0, "legs": [{"bank_entry_id": in_bid, "open_item_id": oid, "amount": "1000.00"}],
        "reviewer": "CFO", "reference": "R-ISO",
    }))[0] == 404


def test_al10_al11_concurrent_allocations_prevent_overspend_and_contract_invariants():
    """AL10-AL11: 并发两次 20,000 核销同一笔 30,000 流水最多成功一次，刷新后二次仍被余额阻断；校验契约不变量。"""
    # AL11 契约防线
    with pytest.raises(ValueError, match="reverses_allocation_id"):
        Allocation(kind="reverse", bank_entry_id="B1", open_item_id="I1", amount=Money.of("10.00"), reviewer="A", reference="R1", decided_on=date(2026, 6, 1))
    with pytest.raises(ValueError, match="不得填写"):
        Allocation(kind="allocate", bank_entry_id="B1", open_item_id="I1", amount=Money.of("10.00"), reverses_allocation_id="AL-X", reviewer="A", reference="R1", decided_on=date(2026, 6, 1))

    db = Database()
    try:
        space = Workspace(db, "owner-al-race", "并发核销公司")
        o = reconciliation.import_open_items(space, http_models.OpenItemImportRequest(
            batch_id="O1",
            items=[
                http_models.OpenItemInput(counterparty="甲", direction="payable", source_type="payment_request", source_ref="P1", original_amount="25000.00", issued_on=date(2026, 6, 1), due_on=date(2026, 6, 10)),
                http_models.OpenItemInput(counterparty="甲", direction="payable", source_type="payment_request", source_ref="P2", original_amount="25000.00", issued_on=date(2026, 6, 1), due_on=date(2026, 6, 10)),
            ],
        ))
        b = reconciliation.import_bank_entries(space, http_models.BankEntryImportRequest(
            batch_id="B1",
            entries=[http_models.BankEntryInput(account_label="工行", bank_txn_id="TX-30K", direction="outflow", booked_on=date(2026, 6, 5), amount="30000.00", counterparty="甲")],
        ))
        bid = b["entries"][0]["entry_id"]
        oids = [i["item_id"] for i in o["items"]]

        def worker(idx: int):
            try:
                reconciliation.allocate(space, http_models.AllocationRequest(
                    version=0,
                    legs=[http_models.AllocationLegInput(bank_entry_id=bid, open_item_id=oids[idx], amount="20000.00")],
                    reviewer="CFO", reference=f"RACE-{idx}",
                ))
                return "ok"
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            outs = sorted(pool.map(worker, [0, 1]), key=str)
        assert outs == [409, "ok"]

        # 刷新版本至 1 后，流水仅剩 10,000，第二笔 20,000 仍被余额防线拒绝（409）
        with pytest.raises(WorkspaceError) as exc:
            reconciliation.allocate(space, http_models.AllocationRequest(
                version=1,
                legs=[http_models.AllocationLegInput(bank_entry_id=bid, open_item_id=oids[1], amount="20000.00")],
                reviewer="CFO", reference="RACE-AFTER",
            ))
        assert exc.value.status == 409 and "剩余 ¥10000.00" in str(exc.value)
    finally:
        db.close()


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_al12_postgres_allocation_and_reversal():
    db = Database(PG, signup="team-invite")
    try:
        tok = db.authenticate(
            {"login": f"al_pg_{secrets.token_hex(6)}", "company": "PG核销企业", "password": secrets.token_hex(12), "invite": "team-invite"},
            create=True,
        )
        space = db.resolve(tok)
        o = reconciliation.import_open_items(space, http_models.OpenItemImportRequest(
            batch_id="PG1",
            items=[http_models.OpenItemInput(counterparty="甲", direction="payable", source_type="payment_request", source_ref="P1", original_amount="10000.00", issued_on=date(2026, 6, 1), due_on=date(2026, 6, 10))],
        ))
        b = reconciliation.import_bank_entries(space, http_models.BankEntryImportRequest(
            batch_id="PG1",
            entries=[http_models.BankEntryInput(account_label="工行", bank_txn_id="TX-PG", direction="outflow", booked_on=date(2026, 6, 5), amount="10000.00", counterparty="甲")],
        ))
        r1 = reconciliation.allocate(space, http_models.AllocationRequest(
            version=0,
            legs=[http_models.AllocationLegInput(bank_entry_id=b["entries"][0]["entry_id"], open_item_id=o["items"][0]["item_id"], amount="4000.00")],
            reviewer="CFO", reference="PG-AL-1",
        ))
        aid = r1["last_created"][0]["allocation_id"]
        r2 = reconciliation.reverse_allocation(space, http_models.AllocationReverseRequest(
            version=1, allocation_id=aid, reviewer="CFO", reference="PG-REV-1", evidence_note="测试冲销",
        ))
        assert r2["active_count"] == 0 and r2["reversal_count"] == 1
    finally:
        db.close()
