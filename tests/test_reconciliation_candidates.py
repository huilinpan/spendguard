"""SG-09（V2.1）对账匹配候选（1:1精确、同额异主/多候选歧义、1:N拆分、N:1合并、部分候选）与人工确认/拒绝测试。

全部使用合成人民币往来与流水数据，验证绝不自动入账、模糊候选绝不静默选第一条。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import http_models, reconciliation
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts.money import Money
from spendguard.contracts.reconciliation import (
    BankEntry,
    BankEntryBook,
    MatchCandidate,
    MatchLeg,
    OpenItem,
    OpenItemBook,
)
from spendguard.match.reconciliation import build_match_candidates

PG = os.getenv("SG_TEST_DATABASE_URL", "")


def _oi(
    item_id: str,
    *,
    counterparty: str,
    direction: str = "payable",
    source_ref: str = "PR-1",
    amount: str = "30000.00",
    due_on: date = date(2026, 6, 25),
    issued_on: date = date(2026, 6, 18),
    contract_no: str | None = "C-0621",
) -> OpenItem:
    return OpenItem(
        item_id=item_id,
        counterparty=counterparty,
        direction=direction,  # type: ignore[arg-type]
        source_type="payment_request" if direction == "payable" else "invoice",
        source_ref=source_ref,
        contract_no=contract_no,
        original_amount=Money.of(amount),
        issued_on=issued_on,
        due_on=due_on,
    )


def _be(
    entry_id: str,
    *,
    counterparty: str,
    direction: str = "outflow",
    bank_txn_id: str | None = "TXN-1",
    amount: str = "30000.00",
    booked_on: date = date(2026, 6, 24),
    memo: str = "",
    status: str = "imported",
) -> BankEntry:
    return BankEntry(
        entry_id=entry_id,
        account_label="工行基本户",
        bank_txn_id=bank_txn_id,
        direction=direction,  # type: ignore[arg-type]
        booked_on=booked_on,
        amount=Money.of(amount),
        counterparty=counterparty,
        memo=memo,
        batch_id="B1",
        status=status,  # type: ignore[arg-type]
        review_reason="" if bank_txn_id else "缺流水号",
    )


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


def test_mc01_mc02_exact_1to1_outflow_and_inflow_never_auto_post():
    """MC01-MC02: 1:1 精确候选（应付支出与应收回款），高置信但 auto_post_allowed=False，绝不自动入账。"""
    o_book = OpenItemBook(version=2, items=(
        _oi("OI-P1", counterparty="向远设备有限公司", direction="payable", source_ref="R-0618", amount="30000.00"),
        _oi("OI-R1", counterparty="海岚商贸有限公司", direction="receivable", source_ref="AR-0610", amount="32000.00", contract_no="SC-10"),
    ))
    b_book = BankEntryBook(version=2, entries=(
        _be("BE-P1", counterparty="向远设备有限公司", direction="outflow", bank_txn_id="B-0624", amount="30000.00", memo="付 R-0618 首期款"),
        _be("BE-R1", counterparty="海岚商贸有限公司", direction="inflow", bank_txn_id="B-0626", amount="32000.00", memo="收 AR-0610"),
    ))
    cands = build_match_candidates(o_book, b_book)
    assert len(cands) == 2
    for c in cands:
        assert c.kind == "exact_1to1"
        assert c.confidence == "high"
        assert c.ambiguity_flag is False
        assert c.auto_post_allowed is False
        assert c.status == "pending"
        assert c.score >= 95
        assert any("附言命中单据号" in r for r in c.reasons)


def test_mc03_same_amount_different_counterparty_ambiguity():
    """MC03: 同额异主（金额一致但对方户名不同）→ 标 same_amount_ambiguous，禁止自动匹配并解释原因。"""
    o_book = OpenItemBook(version=1, items=(
        _oi("OI-1", counterparty="向远设备有限公司", source_ref="R-0618", amount="30000.00"),
    ))
    b_book = BankEntryBook(version=1, entries=(
        _be("BE-1", counterparty="宏达代理付款户", bank_txn_id="B-DIFF-1", amount="30000.00", memo="代付货款"),
    ))
    cands = build_match_candidates(o_book, b_book)
    assert len(cands) == 1
    c = cands[0]
    assert c.kind == "same_amount_ambiguous"
    assert c.confidence == "ambiguous"
    assert c.ambiguity_flag is True
    assert c.auto_post_allowed is False
    assert "同额异主" in c.ambiguity_reason
    assert "宏达代理付款户" in c.ambiguity_reason and "向远设备有限公司" in c.ambiguity_reason


def test_mc04_mc05_same_amount_multi_candidates_both_directions_no_auto_pick():
    """MC04-MC05: 同额多候选（1 流水对多未结项，及多流水竞争 1 未结项）全部标歧义，绝不自动选第一条。"""
    # MC04: 1 笔流水 ¥30,000 对应同一供应商两笔 ¥30,000 应付，无附言区分
    o_book = OpenItemBook(version=2, items=(
        _oi("OI-A", counterparty="向远设备", source_ref="R-01", amount="30000.00"),
        _oi("OI-B", counterparty="向远设备", source_ref="R-02", amount="30000.00"),
    ))
    b_book = BankEntryBook(version=1, entries=(
        _be("BE-1", counterparty="向远设备", bank_txn_id="TX-A", amount="30000.00", memo="货款"),
    ))
    cands = build_match_candidates(o_book, b_book)
    assert len(cands) == 2
    assert all(c.kind == "same_amount_ambiguous" and c.ambiguity_flag and not c.auto_post_allowed for c in cands)
    assert all("禁止自动选第一条" in c.ambiguity_reason for c in cands)

    # MC05: 2 笔 ¥30,000 银行流水竞争同一笔 ¥30,000 未结项
    o_one = OpenItemBook(version=1, items=(_oi("OI-ONLY", counterparty="向远设备", source_ref="R-01", amount="30000.00"),))
    b_two = BankEntryBook(version=2, entries=(
        _be("BE-1", counterparty="向远设备", bank_txn_id="TX-1", amount="30000.00"),
        _be("BE-2", counterparty="向远设备", bank_txn_id="TX-2", amount="30000.00"),
    ))
    cands2 = build_match_candidates(o_one, b_two)
    assert len(cands2) == 2
    assert all(c.kind == "same_amount_ambiguous" and c.ambiguity_flag for c in cands2)
    assert all("多笔同额流水竞争" in c.ambiguity_reason for c in cands2)


def test_mc06_mc07_split_1toN_and_multi_subset_ambiguity():
    """MC06-MC07: 1:N 一对多拆分（如 50,000 = 32,000 + 18,000）；若存在多种拆分组合则全部标歧义。"""
    o_book = OpenItemBook(version=2, items=(
        _oi("OI-AR1", counterparty="海岚商贸", direction="receivable", source_ref="AR-0610", amount="32000.00"),
        _oi("OI-AR2", counterparty="海岚商贸", direction="receivable", source_ref="AR-0620", amount="18000.00"),
    ))
    b_book = BankEntryBook(version=1, entries=(
        _be("BE-AR", counterparty="海岚商贸", direction="inflow", bank_txn_id="TX-AR-50K", amount="50000.00", memo="AR-0610 AR-0620 合并回款"),
    ))
    cands = build_match_candidates(o_book, b_book)
    splits = [c for c in cands if c.kind == "split_1toN"]
    assert len(splits) == 1
    sp = splits[0]
    assert sp.bank_entry_ids == ("BE-AR",)
    assert set(sp.open_item_ids) == {"OI-AR1", "OI-AR2"}
    assert sum((l.suggested_amount.amount for l in sp.legs), Decimal("0.00")) == Decimal("50000.00")
    assert sp.ambiguity_flag is False and sp.auto_post_allowed is False
    assert any("一对多拆分（1:2）" in r for r in sp.reasons)

    # MC07: 存在两种等效 1:N 组合（10k+20k 与 12k+18k 均等于 30k）→ 全部标歧义
    o_amb = OpenItemBook(version=4, items=(
        _oi("I1", counterparty="甲商贸", direction="receivable", source_ref="INV-1", amount="10000.00"),
        _oi("I2", counterparty="甲商贸", direction="receivable", source_ref="INV-2", amount="20000.00"),
        _oi("I3", counterparty="甲商贸", direction="receivable", source_ref="INV-3", amount="12000.00"),
        _oi("I4", counterparty="甲商贸", direction="receivable", source_ref="INV-4", amount="18000.00"),
    ))
    b_amb = BankEntryBook(version=1, entries=(
        _be("B-30K", counterparty="甲商贸", direction="inflow", bank_txn_id="TX-30K", amount="30000.00"),
    ))
    splits2 = [c for c in build_match_candidates(o_amb, b_amb) if c.kind == "split_1toN"]
    assert len(splits2) == 2
    assert all(s.ambiguity_flag and s.confidence == "ambiguous" and "禁止自动选第一种" in s.ambiguity_reason for s in splits2)


def test_mc08_combine_Nto1_multiple_bank_entries_to_one_open_item():
    """MC08: N:1 多对一合并（两笔银行流水 20,000 + 16,000 合计覆盖一笔 36,000 应付）。"""
    o_book = OpenItemBook(version=1, items=(
        _oi("OI-36K", counterparty="向远设备", direction="payable", source_ref="PR-0621", amount="36000.00"),
    ))
    b_book = BankEntryBook(version=2, entries=(
        _be("BE-20K", counterparty="向远设备", direction="outflow", bank_txn_id="TX-1", amount="20000.00", memo="PR-0621 分批1"),
        _be("BE-16K", counterparty="向远设备", direction="outflow", bank_txn_id="TX-2", amount="16000.00", memo="PR-0621 分批2"),
    ))
    cands = build_match_candidates(o_book, b_book)
    comb = [c for c in cands if c.kind == "combine_Nto1"]
    assert len(comb) == 1
    c = comb[0]
    assert set(c.bank_entry_ids) == {"BE-20K", "BE-16K"}
    assert c.open_item_ids == ("OI-36K",)
    assert sum((l.suggested_amount.amount for l in c.legs), Decimal("0.00")) == Decimal("36000.00")
    assert c.auto_post_allowed is False
    assert any("多对一合并（2:1）" in r for r in c.reasons)


def test_mc09_mc10_mc11_partial_candidate_pending_identity_excluded_and_direction_guard():
    """MC09-MC11: 部分回款候选、pending_identity 流水绝不进入候选、方向/窗口不符不匹配。"""
    o_book = OpenItemBook(version=3, items=(
        _oi("OI-AR1", counterparty="海岚商贸", direction="receivable", source_ref="AR-0610", amount="32000.00"),
        _oi("OI-AR2", counterparty="海岚商贸", direction="receivable", source_ref="AR-0620", amount="18000.00"),
        _oi("OI-OLD", counterparty="远期商贸", direction="payable", source_ref="PR-OLD", amount="5000.00", due_on=date(2025, 1, 1), issued_on=date(2025, 1, 1)),
    ))
    b_book = BankEntryBook(version=4, entries=(
        # 部分回款 15,000（无附言指定哪张发票 → 两条部分核销候选均标歧义）
        _be("BE-PART", counterparty="海岚商贸", direction="inflow", bank_txn_id="TX-P15", amount="15000.00"),
        # 缺 bank_txn_id 的 pending_identity 流水 → 绝不进入匹配
        _be("BE-NOID", counterparty="海岚商贸", direction="inflow", bank_txn_id=None, amount="32000.00", status="pending_identity"),
        # 方向相反（支出 32,000 不能配应收 32,000）
        _be("BE-WRONGDIR", counterparty="海岚商贸", direction="outflow", bank_txn_id="TX-WDIR", amount="32000.00"),
        # 超过日期窗口且无附言单号 → 不匹配 OI-OLD
        _be("BE-OOW", counterparty="远期商贸", direction="outflow", bank_txn_id="TX-OOW", amount="5000.00", booked_on=date(2026, 6, 24)),
    ))
    cands = build_match_candidates(o_book, b_book, window_days=30)
    assert all("BE-NOID" not in c.bank_entry_ids for c in cands)
    assert all("BE-WRONGDIR" not in c.bank_entry_ids for c in cands)
    assert all("BE-OOW" not in c.bank_entry_ids for c in cands)
    partials = [c for c in cands if c.kind == "partial_candidate"]
    assert len(partials) == 2
    assert all(p.ambiguity_flag and p.confidence == "ambiguous" for p in partials)


def test_mc12_mc13_http_human_confirm_reject_idempotency_conflict_and_isolation(company_http):
    """MC12-MC13: HTTP 人工确认/拒绝、拒绝保留原记录、确认后阻断竞争候选、幂等键、访客 403 与企业隔离。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("reconciliation/candidates"))[0] == 403
    assert _http_err(lambda: guest("reconciliation/decide", {
        "version": 0, "candidate_id": "MC-1", "action": "confirm", "reviewer": "A", "reference": "R1",
    }))[0] == 403

    a = make_client("核对企业甲")
    b = make_client("核对企业乙")

    # 企业甲导入两笔同额应付 + 一笔同额支出 → 同额多候选歧义，绝不自动入账
    a("open-items/import", {
        "batch_id": "OI-1",
        "items": [
            {"counterparty": "向远设备", "direction": "payable", "source_type": "payment_request", "source_ref": "R-01", "original_amount": "30000.00", "issued_on": "2026-06-18", "due_on": "2026-06-25"},
            {"counterparty": "向远设备", "direction": "payable", "source_type": "payment_request", "source_ref": "R-02", "original_amount": "30000.00", "issued_on": "2026-06-19", "due_on": "2026-06-26"},
        ],
    })
    a("bank-entries/import", {
        "batch_id": "BK-1",
        "entries": [
            {"account_label": "工行", "bank_txn_id": "TX-30K", "direction": "outflow", "booked_on": "2026-06-24", "amount": "30000.00", "counterparty": "向远设备", "memo": "设备款"},
        ],
    })

    snap = a("reconciliation/candidates?window_days=30")
    assert snap["total_candidates"] == 2
    assert snap["confirmed_count"] == 0  # 导入与查询绝不自动入账
    assert snap["ambiguous_count"] == 2
    c1, c2 = snap["candidates"][0]["candidate_id"], snap["candidates"][1]["candidate_id"]

    # 企业乙完全隔离，看不到甲的候选
    assert b("reconciliation/candidates")["total_candidates"] == 0

    # 1. 人工拒绝 c1 → 保留原流水与未结项，c2 仍为 pending
    rej = a("reconciliation/decide", {
        "version": 0, "candidate_id": c1, "action": "reject",
        "reviewer": "CFO", "reference": "DEC-REJ-1", "note": "核对不是这笔", "idempotency_key": "idem-rej-1",
    })
    assert rej["decision_version"] == 1
    assert rej["rejected_count"] == 1 and rej["confirmed_count"] == 0 and rej["pending_count"] == 1
    assert rej["duplicate"] is False

    # 幂等键重放无副作用
    rej_dup = a("reconciliation/decide", {
        "version": 0, "candidate_id": c1, "action": "reject",
        "reviewer": "CFO", "reference": "DEC-REJ-1", "idempotency_key": "idem-rej-1",
    })
    assert rej_dup["duplicate"] is True and rej_dup["decision_version"] == 1

    # 2. 人工确认 c2 → 成功，版本升至 2
    conf = a("reconciliation/decide", {
        "version": 1, "candidate_id": c2, "action": "confirm",
        "reviewer": "CFO", "reference": "DEC-CONF-1", "note": "已查回单确认", "idempotency_key": "idem-conf-1",
    })
    assert conf["decision_version"] == 2 and conf["confirmed_count"] == 1 and conf["pending_count"] == 0

    # 3. 复用凭据号或过期版本均返回 409
    assert _http_err(lambda: a("reconciliation/decide", {
        "version": 1, "candidate_id": c1, "action": "confirm", "reviewer": "CFO", "reference": "DEC-NEW",
    }))[0] == 409
    assert _http_err(lambda: a("reconciliation/decide", {
        "version": 2, "candidate_id": c1, "action": "confirm", "reviewer": "CFO", "reference": "DEC-CONF-1",
    }))[0] == 409


def test_mc14_concurrent_confirm_competing_candidates_only_one_succeeds():
    """MC14: 并发确认竞争同一银行流水的两个候选，最多成功一条，另一条返回 409。"""
    db = Database()
    try:
        space = Workspace(db, "owner-mc-race", "并发对账企业")
        reconciliation.import_open_items(space, http_models.OpenItemImportRequest(
            batch_id="B1",
            items=[
                http_models.OpenItemInput(counterparty="向远", direction="payable", source_type="payment_request", source_ref="R1", original_amount="10000.00", issued_on=date(2026, 6, 1), due_on=date(2026, 6, 10)),
                http_models.OpenItemInput(counterparty="向远", direction="payable", source_type="payment_request", source_ref="R2", original_amount="10000.00", issued_on=date(2026, 6, 1), due_on=date(2026, 6, 10)),
            ],
        ))
        reconciliation.import_bank_entries(space, http_models.BankEntryImportRequest(
            batch_id="B1",
            entries=[http_models.BankEntryInput(account_label="工行", bank_txn_id="TX-1", direction="outflow", booked_on=date(2026, 6, 5), amount="10000.00", counterparty="向远")],
        ))
        cands = reconciliation.list_candidates(space)["candidates"]
        assert len(cands) == 2

        def worker(idx: int):
            try:
                reconciliation.decide_candidate(space, http_models.CandidateDecisionRequest(
                    version=0, candidate_id=cands[idx]["candidate_id"], action="confirm",
                    reviewer="CFO", reference=f"REF-RACE-{idx}",
                ))
                return "ok"
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            outs = sorted(pool.map(worker, [0, 1]), key=str)
        assert outs == [409, "ok"]

        # 刷新到版本 1 后，尝试确认另一条竞争候选仍被已占用银行流水拦截（409）
        other = next(c for c in reconciliation.list_candidates(space)["candidates"] if c["status"] == "pending")
        with pytest.raises(WorkspaceError) as exc:
            reconciliation.decide_candidate(space, http_models.CandidateDecisionRequest(
                version=1, candidate_id=other["candidate_id"], action="confirm",
                reviewer="CFO", reference="REF-RACE-SECOND",
            ))
        assert exc.value.status == 409 and "已被其他确认记录占用" in str(exc.value)
    finally:
        db.close()


def test_mc14b_contract_guard_forbids_auto_post_and_high_ambiguous():
    """契约层不变量：auto_post_allowed=True 或 ambiguity_flag=True 且 confidence='high' 直接报错。"""
    leg = MatchLeg(bank_entry_id="B1", open_item_id="I1", suggested_amount=Money.of("100.00"))
    with pytest.raises(ValueError, match="禁止自动入账"):
        MatchCandidate(
            candidate_id="MC-BAD1", kind="exact_1to1", direction="outflow",
            bank_entry_ids=("B1",), open_item_ids=("I1",), legs=(leg,),
            total_bank_amount=Money.of("100.00"), total_item_amount=Money.of("100.00"),
            score=100, confidence="high", auto_post_allowed=True,
        )
    with pytest.raises(ValueError, match="high"):
        MatchCandidate(
            candidate_id="MC-BAD2", kind="same_amount_ambiguous", direction="outflow",
            bank_entry_ids=("B1",), open_item_ids=("I1",), legs=(leg,),
            total_bank_amount=Money.of("100.00"), total_item_amount=Money.of("100.00"),
            score=50, confidence="high", auto_post_allowed=False, ambiguity_flag=True,
        )


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_mc15_postgres_decisions_persistence():
    db = Database(PG, signup="team-invite")
    try:
        tok = db.authenticate(
            {"login": f"mc_pg_{secrets.token_hex(6)}", "company": "PG对账企业", "password": secrets.token_hex(12), "invite": "team-invite"},
            create=True,
        )
        space = db.resolve(tok)
        reconciliation.import_open_items(space, http_models.OpenItemImportRequest(
            batch_id="PG1",
            items=[http_models.OpenItemInput(counterparty="甲", direction="payable", source_type="payment_request", source_ref="R1", original_amount="5000.00", issued_on=date(2026, 6, 1), due_on=date(2026, 6, 10))],
        ))
        reconciliation.import_bank_entries(space, http_models.BankEntryImportRequest(
            batch_id="PG1",
            entries=[http_models.BankEntryInput(account_label="工行", bank_txn_id="TX-PG", direction="outflow", booked_on=date(2026, 6, 5), amount="5000.00", counterparty="甲")],
        ))
        cid = reconciliation.list_candidates(space)["candidates"][0]["candidate_id"]
        res = reconciliation.decide_candidate(space, http_models.CandidateDecisionRequest(
            version=0, candidate_id=cid, action="confirm", reviewer="CFO", reference="PG-REF-1",
        ))
        assert res["confirmed_count"] == 1
    finally:
        db.close()
