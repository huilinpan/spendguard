"""SG-64：凭证草稿、独立复核、人工过账、差一分/双边同填/自审/过期版本/越期拦截、草稿不改余额及同来源 PG 并发测试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os

import pytest

from payment_story import story
from spendguard.app import accounting
from spendguard.app.workspace import Database, WorkspaceError
from test_sg62_accounting_setup import seed_standard_ledger


@pytest.fixture
def db():
    inst = Database()
    try:
        yield inst
    finally:
        inst.close()


def test_voucher_guards_imbalance_both_sides_self_review_stale_out_of_period_and_draft_no_balance(db) -> None:
    """验收核心：借贷差一分、双边同填、制单人自审、过期版本、越期与复用付款审批均拒绝；草稿不改余额。"""
    users = story(db)
    admin, op, app1, app2, cash, audit = users
    coa_ver = seed_standard_ledger(users, "L-V")

    # 1. 借贷差 0.01 拒绝
    with pytest.raises(WorkspaceError) as e_imb:
        accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L-V", voucher_version=0, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 15),
                source_event_key="EV-IMB", source_version="v1", reference="V-IMB",
                lines=(
                    dict(line_no=1, account_code="1002", debit="100.00", summary="借"),
                    dict(line_no=2, account_code="4001", credit="99.99", summary="贷差一分"),
                ),
            ),
        )
    assert e_imb.value.status == 400

    # 2. 单行借贷双边同填拒绝
    with pytest.raises(WorkspaceError) as e_both:
        accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L-V", voucher_version=0, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 15),
                source_event_key="EV-BOTH", source_version="v1", reference="V-BOTH",
                lines=(
                    dict(line_no=1, account_code="1002", debit="100.00", credit="100.00", summary="双边同填"),
                    dict(line_no=2, account_code="4001", credit="100.00", summary="贷"),
                ),
            ),
        )
    assert e_both.value.status == 400 and "双边" in str(e_both.value)

    # 3. 越期（2026-07-01 写入 2026-06）拒绝
    with pytest.raises(WorkspaceError) as e_per:
        accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L-V", voucher_version=0, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 7, 1),
                source_event_key="EV-OOP", source_version="v1", reference="V-OOP",
                lines=(
                    dict(line_no=1, account_code="1002", debit="100.00", summary="借"),
                    dict(line_no=2, account_code="4001", credit="100.00", summary="贷"),
                ),
            ),
        )
    assert e_per.value.status == 400

    # 4. 正常制单 250.00 -> 草稿不改变试算平衡
    d = accounting.create_draft(
        op,
        accounting.VoucherDraftRequest(
            ledger_id="L-V", voucher_version=0, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 15),
            source_event_key="EV-OK-1", source_version="v1", reference="V-OK-1",
            lines=(
                dict(line_no=1, account_code="6602", debit="250.00", department="RD", summary="办公费"),
                dict(line_no=2, account_code="2202", credit="250.00", counterparty="合成供应商", summary="应付"),
            ),
        ),
    )
    vid = d["voucher"]["voucher_id"]
    tb_draft = accounting.get_trial_balance(audit, ledger_id="L-V", period="2026-06")
    assert tb_draft["posted_voucher_count"] == 0 and tb_draft["totals"]["period_debit"] == "0.00"

    # 未复核直接过账 -> 409
    with pytest.raises(WorkspaceError) as e_unrev:
        accounting.post_voucher(cash, accounting.VoucherPostRequest(ledger_id="L-V", voucher_version=1, voucher_id=vid, reference="POST-EARLY"))
    assert e_unrev.value.status == 409

    # 5. 制单人自审拒绝（即使为 op 临时同时赋予 review_voucher 仍拒绝自审！）
    accounting.set_grant(
        admin,
        accounting.AccountingGrantRequest(
            ledger_id="L-V", version=coa_ver, actor=op.actor,
            capabilities=("prepare_voucher", "review_voucher"), reference="GR-SELF-TEST",
        ),
    )
    coa_ver += 1
    with pytest.raises(WorkspaceError) as e_self:
        accounting.review_voucher(
            op, accounting.VoucherReviewRequest(ledger_id="L-V", voucher_version=1, voucher_id=vid, action="approve", reference="REV-SELF"),
        )
    assert e_self.value.status == 403 and "自审" in str(e_self.value)

    # 6. 过期科目版本（上面 set_grant 使 ledger.version 递增，原 coa_version 已过期）-> 复核通过拦截 409
    with pytest.raises(WorkspaceError) as e_stale_coa:
        accounting.review_voucher(
            app1, accounting.VoucherReviewRequest(ledger_id="L-V", voucher_version=1, voucher_id=vid, action="approve", reference="REV-STALE-COA"),
        )
    assert e_stale_coa.value.status == 409

    # 使用最新 coa_version 制单 -> 复核 -> 验证审批人无 post_voucher 不可过账 -> 出纳过账成功
    d2 = accounting.create_draft(
        op,
        accounting.VoucherDraftRequest(
            ledger_id="L-V", voucher_version=1, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 15),
            source_event_key="EV-OK-2", source_version="v1", reference="V-OK-2",
            lines=(
                dict(line_no=1, account_code="6602", debit="250.00", department="RD", summary="办公费"),
                dict(line_no=2, account_code="2202", credit="250.00", counterparty="合成供应商", summary="应付"),
            ),
        ),
    )
    vid2 = d2["voucher"]["voucher_id"]
    accounting.review_voucher(
        app1, accounting.VoucherReviewRequest(ledger_id="L-V", voucher_version=2, voucher_id=vid2, action="approve", reference="REV-OK"),
    )
    # 已复核未过账仍不改变余额
    assert accounting.get_trial_balance(audit, ledger_id="L-V", period="2026-06")["totals"]["period_debit"] == "0.00"
    # 禁止复用付款审批人（app1）或管理员（admin）过账 -> 403
    for unauthorized in (app1, admin):
        with pytest.raises(WorkspaceError) as e_no_post:
            accounting.post_voucher(
                unauthorized, accounting.VoucherPostRequest(ledger_id="L-V", voucher_version=3, voucher_id=vid2, reference="NO-POST"),
            )
        assert e_no_post.value.status == 403
    # 过期 voucher_version=2 -> 409
    with pytest.raises(WorkspaceError) as e_stale_v:
        accounting.post_voucher(
            cash, accounting.VoucherPostRequest(ledger_id="L-V", voucher_version=2, voucher_id=vid2, reference="STALE-V"),
        )
    assert e_stale_v.value.status == 409

    posted = accounting.post_voucher(
        cash, accounting.VoucherPostRequest(ledger_id="L-V", voucher_version=3, voucher_id=vid2, reference="POST-OK", idempotency_key="IDEM-POST-1"),
    )
    assert not posted["duplicate"] and posted["voucher"]["voucher_no"] == "V-2026-06-0001"
    assert accounting.post_voucher(
        cash, accounting.VoucherPostRequest(ledger_id="L-V", voucher_version=3, voucher_id=vid2, reference="POST-OK", idempotency_key="IDEM-POST-1"),
    )["duplicate"] is True

    tb_after = accounting.get_trial_balance(audit, ledger_id="L-V", period="2026-06")
    assert tb_after["posted_voucher_count"] == 1 and tb_after["balanced"] is True
    assert tb_after["totals"]["period_debit"] == "250.00"
    assert tb_after["totals"]["period_credit"] == "250.00"


def test_http_accounting_routes_guest_denied_admin_post_denied_and_full_cycle(live_app, monkeypatch) -> None:
    """HTTP 全链路验证：访客 403、无核算授权管理员过账 403、授权分岗 HTTP 制单/复核/过账与总账回放成功。"""
    import json
    import secrets
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener

    state, base = live_app
    users = story(state.database)
    admin, op, app1, _, cash, audit = users
    coa_ver = seed_standard_ledger(users, "L-HTTP")
    sessions = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def client_for(space):
        tok = ""
        if space is not None:
            tok = "gl." + secrets.token_hex(12)
            sessions[tok] = space
        opener = build_opener(ProxyHandler({}))

        def req(method: str, path: str, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"}
            if tok:
                headers["Cookie"] = f"sg_workspace={tok}"
            request = Request(f"{base}{path}", data=data, headers=headers, method=method)
            try:
                with opener.open(request, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except HTTPError as exc:
                return exc.code, json.load(exc)

        return req

    guest = client_for(None)
    assert guest("GET", "/api/accounting/ledgers")[0] == 403
    assert guest("GET", "/api/accounting/trial-balance?ledger_id=L-HTTP")[0] == 403

    c_admin, c_op, c_app1, c_cash, c_audit = (client_for(u) for u in (admin, op, app1, cash, audit))
    st, drafted = c_op(
        "POST", "/api/accounting/vouchers/draft",
        {
            "ledger_id": "L-HTTP", "voucher_version": 0, "coa_version": coa_ver,
            "period": "2026-06", "voucher_date": "2026-06-18",
            "source_event_key": "HTTP-EV-1", "source_version": "v1", "reference": "HTTP-D1",
            "lines": [
                {"line_no": 1, "account_code": "1002", "debit": "123.45", "summary": "借"},
                {"line_no": 2, "account_code": "4001", "credit": "123.45", "summary": "贷"},
            ],
        },
    )
    assert st == 200
    vid = drafted["voucher"]["voucher_id"]
    assert c_app1(
        "POST", "/api/accounting/vouchers/review",
        {"ledger_id": "L-HTTP", "voucher_version": 1, "voucher_id": vid, "action": "approve", "reference": "HTTP-R1"},
    )[0] == 200
    # 无 post_voucher 授权的管理员与审批人 HTTP 过账均返回 403
    for c_bad in (c_admin, c_app1):
        assert c_bad(
            "POST", "/api/accounting/vouchers/post",
            {"ledger_id": "L-HTTP", "voucher_version": 2, "voucher_id": vid, "reference": "HTTP-NO"},
        )[0] == 403
    st_post, posted = c_cash(
        "POST", "/api/accounting/vouchers/post",
        {"ledger_id": "L-HTTP", "voucher_version": 2, "voucher_id": vid, "reference": "HTTP-P1"},
    )
    assert st_post == 200 and posted["voucher"]["voucher_no"] == "V-2026-06-0001"
    st_rep, rep = c_audit("GET", "/api/accounting/ledger-replay?ledger_id=L-HTTP&period=2026-06")
    assert st_rep == 200 and rep["trial_balance"]["balanced"] is True
    assert rep["trial_balance"]["totals"]["ending_debit"] == "123.45"


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_same_source_posts_once_no_half_voucher() -> None:
    """隔离 PostgreSQL 同来源并发过账：两张共享同一 source_event_key 的已复核草稿并发过账 -> 仅过账一次，无半张凭证。"""
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = story(db)
        op, app1, cash, audit = users[1], users[2], users[4], users[5]
        coa_ver = seed_standard_ledger(users, "L-PG-V")
        lines = (
            dict(line_no=1, account_code="1002", debit="500.00", summary="收款"),
            dict(line_no=2, account_code="4001", credit="500.00", summary="实收"),
        )
        # 制两张同 source_event_key 的已复核草稿（模拟重复制单后的并发过账竞争）
        d1 = accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L-PG-V", voucher_version=0, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 15),
                source_event_key="SAME-SRC-01", source_version="v1", reference="D1", lines=lines,
            ),
        )
        d2 = accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L-PG-V", voucher_version=1, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 15),
                source_event_key="SAME-SRC-01", source_version="v1", reference="D2", lines=lines,
            ),
        )
        v1, v2 = d1["voucher"]["voucher_id"], d2["voucher"]["voucher_id"]
        accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id="L-PG-V", voucher_version=2, voucher_id=v1, action="approve", reference="R1"))
        accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id="L-PG-V", voucher_version=3, voucher_id=v2, action="approve", reference="R2"))

        def run(i: int):
            try:
                return accounting.post_voucher(
                    cash,
                    accounting.VoucherPostRequest(
                        ledger_id="L-PG-V", voucher_version=4, voucher_id=(v1, v2)[i], reference=f"PG-POST-{i}",
                    ),
                )
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(run, (0, 1)))
        assert results.count(409) == 1
        # 即使败方拿到最新 version=5 再试，唯一 source_event_key 依然拦截 409！
        loser_vid = v2 if isinstance(results[0], dict) else v1
        with pytest.raises(WorkspaceError) as dup_src:
            accounting.post_voucher(
                cash, accounting.VoucherPostRequest(ledger_id="L-PG-V", voucher_version=5, voucher_id=loser_vid, reference="RETRY-DUP-SRC"),
            )
        assert dup_src.value.status == 409

        tb = accounting.get_trial_balance(audit, ledger_id="L-PG-V", period="2026-06")
        assert tb["posted_voucher_count"] == 1
        assert tb["totals"]["period_debit"] == "500.00"
        assert tb["balanced"] is True
    finally:
        db.close()
