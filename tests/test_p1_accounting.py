"""SG-62/64/65 · 同凭证三岗分离、原行绑定与冲销余额。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
from threading import Barrier

import pytest

from payment_story import story
from spendguard.app import accounting as ac, team
from spendguard.app.workspace import Database, WorkspaceError
from test_sg62_accounting_setup import seed_standard_ledger

LID = "SEGREGATION"
JUNE, JULY = date(2026, 6, 10), date(2026, 7, 12)


@pytest.fixture
def db():
    store = Database()
    try:
        yield store
    finally:
        store.close()


def setup(db):
    users = story(db)
    return users, seed_standard_ledger(users, LID)


def grant(u, ver, actor, *caps, key=None):
    return ac.set_grant(u[0], ac.AccountingGrantRequest(
        ledger_id=LID, version=ver, actor=actor.actor, capabilities=caps,
        reference="GRANT", idempotency_key=key))["ledger"]["version"]


def rows(amount="30.00", **dims):
    return (dict(line_no=1, account_code="2202", counterparty="甲", debit=amount, summary="冲应付"),
            dict(line_no=2, account_code="6602", credit=amount, summary="冲费用",
                 **({"department":"RD", "project":"X"} | dims)))


def create(u, ver, *, twin=False, duplicate=False):
    return ac.create_draft(u[1], ac.VoucherDraftRequest(
        ledger_id=LID, voucher_version=0, coa_version=ver, period="2026-06", voucher_date=JUNE,
        source_event_key="ORIGIN", source_version="v1", reference="ORIG-D",
        lines=(dict(line_no=10, account_code="6602", debit="40.00", department="RD", project="X", summary="甲"),
               dict(line_no=10 if duplicate else 20, account_code="6602", debit="60.00",
                    department="RD" if twin else "OPS", project="X", summary="乙"),
               dict(line_no=30, account_code="2202", credit="100.00", counterparty="甲", summary="贷"))))


def review(u, result, key=None):
    return ac.review_voucher(u[2], ac.VoucherReviewRequest(
        ledger_id=LID, voucher_version=result["voucher_version"], voucher_id=result["voucher"]["voucher_id"],
        action="approve", reference="REVIEW", idempotency_key=key))


def post(actor, result, key=None, version=None):
    return ac.post_voucher(actor, ac.VoucherPostRequest(
        ledger_id=LID, voucher_version=version or result["voucher_version"],
        voucher_id=result["voucher"]["voucher_id"], reference="POST", idempotency_key=key))


def original(u, ver, **kw):
    return post(u[4], review(u, create(u, ver, **kw)))["voucher"]["voucher_id"]


def reverse(u, ver, vid, lines, *, version=3, key=None, ref="REV", day=JULY, kind="partial_reversal"):
    return ac.create_reversal_draft(u[1], ac.VoucherReverseRequest(
        ledger_id=LID, voucher_version=version, coa_version=ver, period=day.strftime("%Y-%m"),
        voucher_date=day, reverses_voucher_id=vid, correction_kind=kind,
        source_event_key=ref, source_version="v1", reference=ref, lines=lines, note="冲销", idempotency_key=key))


def state(u):
    return ac.list_vouchers(u[5], ledger_id=LID)


@pytest.mark.parametrize("idx,cap", [(1,"prepare_voucher"), (2,"review_voucher")])
def test_dual_grant_cannot_post_own_work_or_replay_another_post(db, idx, cap):
    u, ver = setup(db)
    ver = grant(u, ver, u[idx], cap, "post_voucher")
    draft = create(u, ver)
    reviewed = review(u, draft)
    before = state(u)
    with pytest.raises(WorkspaceError) as denied:
        post(u[idx], reviewed)
    assert denied.value.status == 403 and state(u) == before
    posted = post(u[4], reviewed, key="POST-ID")
    record = posted["voucher"]
    assert (record["preparer"], record["reviewer"], record["poster"]) == (u[1].actor, u[2].actor, u[4].actor)
    assert post(u[4], reviewed, key="POST-ID")["duplicate"]
    with pytest.raises(WorkspaceError) as rebound:
        post(u[idx], reviewed, key="POST-ID")
    assert rebound.value.status in (403, 409)
    assert state(u)["voucher_version"] == 3


@pytest.mark.parametrize("idx,role", [(1,"operator"), (2,"approver"), (4,"cashier")])
def test_deactivation_between_review_and_post_blocks_all_three_roles(db, idx, role):
    u, ver = setup(db)
    result = review(u, create(u, ver))
    team.change(u[0], team.Change(actor=u[idx].actor, role=role, version=1, active=False))
    with pytest.raises(WorkspaceError) as denied:
        post(u[4], result)
    assert denied.value.status == 403
    assert state(u)["vouchers"][0]["status"] == "reviewed"


def test_review_identity_cannot_change_via_idempotency(db):
    u, ver = setup(db)
    ver = grant(u, ver, u[1], "prepare_voucher", "review_voucher")
    draft = create(u, ver)
    review(u, draft, key="REV-ID")
    assert review(u, draft, key="REV-ID")["duplicate"]
    with pytest.raises(WorkspaceError) as denied:
        ac.review_voucher(u[1], ac.VoucherReviewRequest(ledger_id=LID, voucher_version=1,
            voucher_id=draft["voucher"]["voucher_id"], action="approve", reference="REVIEW", idempotency_key="REV-ID"))
    assert denied.value.status in (403, 409)


def test_grant_retry_requires_same_capabilities(db):
    u, ver = setup(db)
    assert grant(u, ver, u[1], "prepare_voucher", key="GR-ID") == ver+1
    assert grant(u, ver, u[1], "prepare_voucher", key="GR-ID") == ver+1
    with pytest.raises(WorkspaceError) as conflict:
        grant(u, ver, u[1], "post_voucher", key="GR-ID")
    assert conflict.value.status == 409


@pytest.mark.parametrize("change", ["department", "project", "counterparty", "extra_dimension",
                                    "wrong_side", "line_limit", "duplicate_no", "before_original"])
def test_invalid_reversal_is_atomic(db, change):
    u, ver = setup(db)
    vid = original(u, ver)
    lines = rows()
    if change == "department":
        lines[1]["department"] = "SALES"
    elif change == "project":
        lines[1]["project"] = "Y"
    elif change == "counterparty":
        lines[0]["counterparty"] = "乙"
    elif change == "extra_dimension":
        lines[0]["project"] = "Y"
    elif change == "wrong_side":
        lines[0]["credit"], lines[1]["debit"] = lines[0].pop("debit"), lines[1].pop("credit")
    elif change == "line_limit":
        lines = rows("40.01")
    elif change == "duplicate_no":
        lines[1]["line_no"] = 1
    before = state(u)
    with pytest.raises(WorkspaceError) as invalid:
        reverse(u, ver, vid, lines, day=date(2026,6,9) if change=="before_original" else JULY)
    assert invalid.value.status in (400,409) and state(u) == before


def test_duplicate_original_line_no_is_not_a_stable_key(db):
    u, ver = setup(db)
    with pytest.raises(WorkspaceError) as err:
        create(u, ver, duplicate=True)
    assert err.value.status == 400 and not state(u)["vouchers"]


def test_identical_dimensions_require_explicit_line_binding(db):
    u, ver = setup(db)
    vid = original(u, ver, twin=True)
    with pytest.raises(WorkspaceError):
        reverse(u, ver, vid, rows())
    with pytest.raises(WorkspaceError):
        reverse(u, ver, vid, rows(original_line_no=30))
    d = reverse(u, ver, vid, rows(original_line_no=10), key="RETRY")
    assert [ln["original_line_no"] for ln in d["voucher"]["lines"]] == [30,10]
    assert reverse(u, ver, vid, rows(original_line_no=10), key="RETRY")["duplicate"]
    with pytest.raises(WorkspaceError) as rebound:
        reverse(u, ver, vid, rows(original_line_no=20), key="RETRY")
    assert rebound.value.status == 409
    post(u[4], review(u, d))
    with pytest.raises(WorkspaceError):
        reverse(u, ver, vid, rows("10.01", original_line_no=10), version=6, ref="REV2")
    d2 = reverse(u, ver, vid, rows("60.00", original_line_no=20), version=6, ref="REV2")
    post(u[4], review(u, d2))
    assert state(u)["vouchers"][0]["net_amount"]["amount"] == "10.00"


def test_no_double_spend_within_one_draft(db):
    u, ver = setup(db)
    vid = original(u, ver)
    left, right = rows("30.00")
    with pytest.raises(WorkspaceError) as over:
        reverse(u, ver, vid, (left | {"debit":"60.00"}, right, right | {"line_no":3}))
    assert over.value.status == 409 and len(state(u)["vouchers"]) == 1


def test_reversal_retry_does_not_mask_changed_lines(db):
    u, ver = setup(db)
    vid = original(u, ver)
    d = reverse(u, ver, vid, rows(), key="ID")
    post(u[4], review(u, d))
    assert reverse(u, ver, vid, rows(), key="ID")["duplicate"]
    with pytest.raises(WorkspaceError) as mismatch:
        reverse(u, ver, vid, rows("30.01"), key="ID")
    assert mismatch.value.status == 409


def test_replay_original_as_of_does_not_leak_later_reversal(db):
    u, ver = setup(db)
    vid = original(u, ver)
    def historical(**kw):
        return ac.query_ledger_replay(u[5], ledger_id=LID, **kw)
    before = historical(period="2026-06")
    d = reverse(u, ver, vid, rows())
    post(u[4], review(u, d))
    assert historical(period="2026-06") == before
    assert historical(as_of=JUNE)["vouchers"][0]["net_amount"]["amount"] == "100.00"
    assert historical()["vouchers"][0]["net_amount"]["amount"] == "70.00"
    assert [x["original_line_no"] for x in historical(period="2026-07")["detail_entries"]] == [30,10]


def test_full_reversal_binds_each_twin_and_cannot_be_reversed_twice(db):
    u, ver = setup(db)
    vid = original(u, ver, twin=True)
    d = reverse(u, ver, vid, None, kind="reversal")
    result = post(u[4], review(u, d))
    assert [ln["original_line_no"] for ln in result["voucher"]["lines"]] == [10,20,30]
    assert state(u)["vouchers"][0]["net_amount"]["amount"] == "0.00"
    with pytest.raises(WorkspaceError):
        reverse(u, ver, vid, None, kind="reversal", version=6, ref="OTHER")


def exercise_race(db):
    u, ver = setup(db)
    vid = original(u, ver)
    first = review(u, reverse(u, ver, vid, rows("25.00")))
    second = review(u, reverse(u, ver, vid, rows("15.01"), version=5, ref="REV2"))
    ready = Barrier(2)
    def attempt(item):
        ready.wait(timeout=15)
        try:
            post(u[4], item, version=7)
            return 200
        except WorkspaceError as exc:
            return exc.status
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, (first,second)))
    assert sorted(results) == [200,409]
    loser = (first,second)[results.index(409)]
    with pytest.raises(WorkspaceError) as err:
        post(u[4], loser, version=8)
    assert err.value.status == 409 and "原分录" in str(err.value)
    assert state(u)["voucher_version"] == 8
    assert state(u)["vouchers"][0]["net_amount"]["amount"] == ("75.00" if results[0]==200 else "84.99")


def test_competing_drafts_recheck_the_same_line_at_post(db):
    exercise_race(db)


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_competing_drafts_recheck_the_same_line_at_post():
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        exercise_race(db)
    finally:
        db.close()


def test_solo_can_hold_preparation_but_cannot_self_grant_posting(db):
    from secrets import token_hex
    from spendguard.app.workspace import Workspace

    owner = token_hex(16)
    with db.transaction() as q:
        q("INSERT INTO sg_accounts VALUES (?,?,?,?,?)", (owner, owner, "合成独立企业", "00"*16, "00"*64))
        q("INSERT INTO sg_members VALUES (?,?,'solo',1,1)", (owner, owner))
    solo = Workspace(db, owner, "合成独立企业", actor=owner)
    ac.create_ledger(solo, ac.LedgerCreateRequest(ledger_id=LID, name="独立账套", reference="NEW"))
    assert grant([solo], 1, solo, "prepare_voucher") == 2
    for cap in ("review_voucher", "post_voucher"):
        with pytest.raises(WorkspaceError) as exc:
            grant([solo], 2, solo, cap)
        assert exc.value.status == 403


def test_reactivated_member_requires_fresh_grant(db):
    u, ver = setup(db)
    result = review(u, create(u, ver))
    for version, active in ((1, False), (2, True)):
        team.change(u[0], team.Change(actor=u[2].actor, version=version, role="approver", active=active))
    with pytest.raises(WorkspaceError) as denied:
        post(u[4], result)
    assert denied.value.status == 403 and state(u)["voucher_version"] == 2


@pytest.mark.parametrize("department", ["SALES", "RD"])
def test_legacy_reviewed_lines_rechecked_in_post_transaction(db, department):
    from spendguard.contracts.accounting import GLVoucherEvent
    from spendguard.contracts.money import Money

    u, ver = setup(db)
    vid = original(u, ver)
    legacy = ac._parse_voucher_lines(tuple(ac.VoucherLineInput(**ln) for ln in rows(department=department)))
    # 模拟升级前就已复核的草稿，实际过账仍走公开服务。
    with db.transaction() as q:
        for idx, action in enumerate(("create_draft", "review_approve")):
            event = GLVoucherEvent(version=4+idx, ledger_id=LID, voucher_id="VR-OLD", action=action,
                period="2026-07", voucher_date=JULY, coa_version=ver, source_event_key="OLD",
                source_version="v1", correction_kind="partial_reversal", reverses_voucher_id=vid,
                lines=legacy, total_amount=Money.of("30.00"), actor=u[idx+1].actor, reference="PRE-UPGRADE")
            q("INSERT INTO sg_gl_vouchers(owner,ledger_id,version,body) VALUES (?,?,?,?)",
              (u[0].owner, LID, event.version, event.model_dump_json(exclude_none=True)))
    before = state(u)
    request = {"voucher_version":5,"voucher":{"voucher_id":"VR-OLD"}}
    if department == "RD":
        result = post(u[4], request)
        assert [line["original_line_no"] for line in result["voucher"]["lines"]] == [30,10]
        assert state(u)["vouchers"][0]["net_amount"]["amount"] == "70.00"
    else:
        with pytest.raises(WorkspaceError) as err:
            post(u[4], request)
        assert err.value.status == 409 and state(u) == before


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_http_same_voucher_separation_and_bad_reversal(live_app, monkeypatch):
    import json
    import secrets
    import time
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from spendguard.app.workspace import _digest

    app, base = live_app
    store = Database(os.environ["SG_TEST_DATABASE_URL"])
    monkeypatch.setattr(app, "database", store)
    try:
        u, ver = setup(store)
        ver = grant(u, ver, u[1], "prepare_voucher", "post_voucher")
        ver = grant(u, ver, u[2], "review_voucher", "post_voucher")
        ready = review(u, create(u, ver))
        vid = ready["voucher"]["voucher_id"]

        def send(actor, action, body):
            session = secrets.token_urlsafe(32)
            with store.transaction() as q:
                q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)",
                  (_digest(session), actor.actor, int(time.time()) + 120))
            req = Request(base+"/api/accounting/vouchers/"+action, data=json.dumps(body).encode(),
                          headers={"Cookie":"sg_workspace="+session, "Content-Type":"application/json"})
            try:
                with build_opener(ProxyHandler({})).open(req, timeout=12) as response:
                    return response.status
            except HTTPError as exc:
                return exc.code

        body = dict(ledger_id=LID,voucher_version=2,voucher_id=vid,reference="HTTP")
        for who in (u[1], u[2]):
            assert send(who, "post", body) == 403
        assert send(u[4], "post", body) == 200
        correction = dict(ledger_id=LID, voucher_version=3, coa_version=ver, period="2026-07",
            voucher_date=JULY.isoformat(), source_event_key="HTTP-R", source_version="v1", reference="HTTP-R",
            correction_kind="partial_reversal", reverses_voucher_id=vid, note="核对", lines=rows(department="SALES"))
        assert send(u[1], "reverse", correction) in (400,409)
        assert state(u)["voucher_version"] == 3
        assert send(u[1], "reverse", correction | {"lines": rows(original_line_no=10)}) == 200
        assert state(u)["voucher_version"] == 4
    finally:
        store.close()


def test_full_explicit_lines_have_to_clear_all_original_rows(db):
    u, ver = setup(db)
    vid = original(u, ver)
    with pytest.raises(WorkspaceError) as err:
        reverse(u, ver, vid, rows("40.00"), kind="reversal")
    assert err.value.status == 409 and state(u)["voucher_version"] == 3
    debit, credit = rows("40.00")
    complete = (debit | {"debit":"100.00"}, credit,
                credit | {"line_no":3,"credit":"60.00","department":"OPS"})
    posted = post(u[4], review(u, reverse(u, ver, vid, complete, kind="reversal")))
    assert [line["original_line_no"] for line in posted["voucher"]["lines"]] == [30,10,20]
    assert state(u)["vouchers"][0]["net_amount"]["amount"] == "0.00"


def test_replacement_cannot_spend_original_lines_or_steal_another_key(db):
    u, ver = setup(db)
    vid = original(u, ver)
    with pytest.raises(WorkspaceError):
        reverse(u, ver, vid, rows(original_line_no=10), kind="replacement")
    reverse(u, ver, vid, rows(), key="REV-KEY")
    with pytest.raises(WorkspaceError) as err:
        reverse(u, ver, vid, rows(), key="REV-KEY", kind="replacement")
    assert err.value.status == 409 and state(u)["voucher_version"] == 4


def test_old_ambiguous_reversal_does_not_silently_consume_a_twin(db):
    from spendguard.contracts.accounting import GLVoucherEvent
    from spendguard.contracts.money import Money

    u, ver = setup(db)
    vid = original(u, ver, twin=True)
    old = ac._parse_voucher_lines(tuple(ac.VoucherLineInput(**ln) for ln in rows("10.00")))
    with db.transaction() as q:
        for idx, (action, member) in enumerate((("create_draft",1),("review_approve",2),("post",4))):
            event = GLVoucherEvent(version=4+idx, ledger_id=LID, voucher_id="VR-HIST", action=action,
                period="2026-07", voucher_date=JULY, coa_version=ver, source_event_key="HIST",
                source_version="v1", correction_kind="partial_reversal", reverses_voucher_id=vid,
                lines=old, total_amount=Money.of("10.00"), actor=u[member].actor, reference="LEGACY")
            q("INSERT INTO sg_gl_vouchers(owner,ledger_id,version,body) VALUES (?,?,?,?)",
              (u[0].owner, LID, event.version, event.model_dump_json(exclude_none=True)))
    before = state(u)
    assert before["vouchers"][0]["net_amount"]["amount"] == "90.00"
    with pytest.raises(WorkspaceError) as conflict:
        reverse(u, ver, vid, rows("1.00", original_line_no=20), version=6)
    assert conflict.value.status == 409 and state(u) == before
