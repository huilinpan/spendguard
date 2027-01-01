"""SG-74/75 跨主体缓存交错、撤权与历史底稿边界。"""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import pytest

from payment_story import story, TODAY
from test_sg74_tool_auth_isolation import _ctx_from
from spendguard.app import assistant_v53 as qa, http_models as schema, policy_kb, team
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.agent.governance import Governor
from spendguard.agent.tool_auth import AssistantToolGateway, ToolAuthorizationError, db_revocation_checker


@pytest.fixture
def db():
    store = Database()
    try:
        yield store
    finally:
        store.close()


def test_interleaved_same_role_owners_never_reuse_inner_cache(db, monkeypatch):
    a, b = [story(db)[1] for _ in range(2)]
    assert a.owner != b.owner and a.company == b.company
    ready, done = threading.Event(), threading.Event()
    local = threading.local()
    gw = AssistantToolGateway({"read_cash_overview": lambda: {"tenant": local.tag}},
                              revocation_checker=db_revocation_checker(db))
    old_call = Governor.call
    def pause(self, *args, **kw):
        if local.tag == "B":
            ready.set()
            assert done.wait(10)
        return old_call(self, *args, **kw)

    monkeypatch.setattr(Governor, "call", pause)
    def invoke(user, tag):
        local.tag = tag
        return gw.invoke(_ctx_from(user), "read_cash_overview", source_owner=user.owner)

    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(invoke, b, "B")
        assert ready.wait(10)
        try:
            assert invoke(a, "A") == {"tenant":"A"}
        finally:
            done.set()
        result = pending.result(timeout=10)
    assert result == {"tenant":"B"}
    result["tenant"] = "changed"
    assert invoke(b, "retry") == {"tenant":"B"}
    assert gw.incurred_cost()["calls"] == 2


def test_revoked_in_handler_is_not_returned_and_keeps_cost(db):
    admin, op, *_ = story(db)
    def revoke():
        team.change(admin, team.Change(actor=op.actor, role="operator", version=1, active=False))
        return "restricted"
    gw = AssistantToolGateway({"read_cash_overview":revoke}, revocation_checker=db_revocation_checker(db))
    cp = gw.checkpoint()
    with pytest.raises(ToolAuthorizationError):
        gw.invoke(_ctx_from(op), "read_cash_overview")
    gw.rollback(cp)
    assert gw.incurred_cost()["calls"] == 1 and not gw._cache


def test_no_handler_override_or_cache_reuse_between_sessions(db):
    ctx = _ctx_from(story(db)[1])
    gw = AssistantToolGateway({"read_cash_overview":lambda: "ok"}, revocation_checker=db_revocation_checker(db))
    with pytest.raises(ToolAuthorizationError):
        gw.invoke(ctx, "read_cash_overview", handler=lambda: "wrong")
    assert gw.underlying_call_counts == {}
    for session in (1, 2):
        assert gw.invoke(ctx.model_copy(update={"session_epoch":session}), "read_cash_overview") == "ok"
    assert gw.incurred_cost()["calls"] == 2


def test_historical_and_idempotent_citations_recheck_current_rights(db):
    admin, op, app, _, _, auditor = story(db)
    phrase = "单笔审批限额合成文字"
    def publish(version, text, **kw):
        policy_kb.publish_policy_doc(admin, schema.PolicyDocPublishRequest(
            version=version-1, doc_id="PAPER", title="限额制度", doc_version=f"v{version}",
            allowed_roles=["admin","operator","auditor"], operator="admin", reference=f"POL-{version}",
            source_text="[[PAGE 2]]\n2.1 "+text+"。", **kw))
    publish(1, phrase, effective_from=TODAY-timedelta(days=7))
    req = qa.QaWorkpaperSaveRequest(version=0, idempotency_key="PAPER-1", reference="R-1",
        qa=qa.VerifiableQaRequest(topic="budget", question="核查预算限额", policy_query="单笔审批限额", as_of=TODAY))
    assert phrase in str(qa.save_qa_workpaper(op,req))
    assert qa.save_qa_workpaper(op,req)["duplicate"] is True
    altered = req.model_copy(update={"qa":req.qa.model_copy(update={"policy_query":None})})
    for actor in (app, op):
        with pytest.raises(WorkspaceError) as err:
            qa.save_qa_workpaper(actor, altered)
        assert err.value.status in (403,409)
        assert phrase not in str(err.value)
    publish(2, "新限额", effective_from=TODAY, supersedes_version="v1")
    previous = TODAY-timedelta(days=1)
    for result in (qa.list_qa_workpapers(auditor, version=1, read_as_of=previous),
                   qa.list_qa_workpapers(auditor, read_as_of=previous),
                   qa.save_qa_workpaper(op, req),
                   qa.ask_verifiable_qa(op, req.qa.model_copy(update={"as_of":previous}))):
        assert phrase not in str(result)
    assert qa.list_qa_workpapers(auditor)["version"] == 1


def test_takeover_while_handler_running_discards_response(db):
    ctx = _ctx_from(story(db)[1])
    started, resume = threading.Event(), threading.Event()

    def run():
        started.set()
        assert resume.wait(8)
        return "restricted"

    gw = AssistantToolGateway({"read_cash_overview":run}, revocation_checker=db_revocation_checker(db))
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(gw.invoke, ctx, "read_cash_overview")
        assert started.wait(8)
        gw.takeover("manual")
        resume.set()
        with pytest.raises(ToolAuthorizationError):
            call.result(timeout=10)
    assert gw.denials[-1].underlying_calls == 1
    assert gw.incurred_cost()["calls"] == 1 and not gw._cache


def test_revoked_member_cannot_read_or_retry_archived_paper(db):
    admin, op, *_ = story(db)
    req = qa.QaWorkpaperSaveRequest(version=0, idempotency_key="PAPER-2", reference="R-2",
        qa=qa.VerifiableQaRequest(topic="budget", question="核查预算", as_of=TODAY))
    assert "request_digest" not in qa.save_qa_workpaper(op, req)["workpaper"]
    team.change(admin, team.Change(actor=op.actor, role="operator", version=1, active=False))
    for call in (lambda: qa.list_qa_workpapers(op), lambda: qa.ask_verifiable_qa(op, req.qa),
                 lambda: qa.save_qa_workpaper(op, req)):
        with pytest.raises(WorkspaceError) as denied:
            call()
        assert denied.value.status == 403
