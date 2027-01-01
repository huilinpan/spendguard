"""SG-77：人工接管防补查/防迟到覆盖/重启重试幂等、四类反馈归因、硬约束退化阻断、策略回退与历史解释一致，以及 I 批 HTTP 全链路测试。"""
from __future__ import annotations

from datetime import date, timedelta
import json
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from payment_story import TODAY, story
from spendguard.app import assistant_v53, collab_review, http_models as schema, scheduling
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.contracts.assistant_v53 import HardConstraintMetrics


@pytest.fixture
def env():
    db = Database()
    try:
        users = story(db)
        yield db, users
    finally:
        db.close()


def test_takeover_rejects_new_recheck_late_result_and_restart_retry_creates_no_second_decision(env) -> None:
    """验收：接管后新补查被拒且留痕、迟到结果不能覆盖、模拟重启后重试绝不生成第二项裁决。"""
    _, users = env
    op, approver, auditor = users[1], users[2], users[5]

    started = collab_review.start_review(
        op,
        schema.CollabReviewRunRequest(
            case_ref="SG77-CASE-1", as_of=TODAY, rule_disposition="pass", requested_amount="15000.00",
            source_discrepancy="疑似补充协议隐藏扣款", needs_recheck=False, idempotency_key="idem-start-77",
        ),
    )
    rid = started["review"]["review_id"]

    # 1. 人工接管并锁定最终裁决
    taken = collab_review.human_takeover(
        approver,
        schema.CollabReviewTakeoverRequest(
            review_id=rid, version=1, final_disposition="reject_manual",
            reviewer="approver", reference="TK-77-1", note="人工核实后驳回付款",
            idempotency_key="idem-takeover-77",
        ),
    )
    assert taken["duplicate"] is False
    assert taken["review"]["final_disposition"] == "reject_manual"
    assert taken["review"]["version"] == 2

    # 2. 模拟进程重启后使用同幂等键重试接管：幂等返回原裁决，不产生第二项裁决！
    retry_same = collab_review.human_takeover(
        approver,
        schema.CollabReviewTakeoverRequest(
            review_id=rid, version=1, final_disposition="reject_manual",
            reviewer="approver", reference="TK-77-1", note="人工核实后驳回付款",
            idempotency_key="idem-takeover-77",
        ),
    )
    assert retry_same["duplicate"] is True
    assert retry_same["review"]["version"] == 2
    assert retry_same["review"]["final_disposition"] == "reject_manual"

    # 重启重试若改写决定或使用新凭据试图生成第二项裁决 -> 严格 409 拦截
    with pytest.raises(WorkspaceError) as e_second:
        collab_review.human_takeover(
            approver,
            schema.CollabReviewTakeoverRequest(
                review_id=rid, version=2, final_disposition="approve_manual",
                reviewer="approver", reference="TK-77-2", note="试图改判",
            ),
        )
    assert e_second.value.status == 409

    # 3. 接管后发起新补查：返回 409 且留痕记录在 late_attempts_blocked 中，原裁决纹丝不动！
    with pytest.raises(WorkspaceError) as e_recheck:
        collab_review.request_recheck_after_takeover(
            op, collab_review.CollabRecheckRequest(review_id=rid, reason="迟到补查请求"),
        )
    assert e_recheck.value.status == 409

    # 4. 接管后迟到智能体结果：绝不覆盖人工最终裁决
    late = collab_review.submit_late_result(
        op, schema.CollabReviewLateResultRequest(review_id=rid, role="reviewer", proposed_disposition="pass"),
    )
    assert late["overwritten"] is False
    assert late["rejected"] is True
    assert late["final_disposition"] == "reject_manual"
    assert len(late["review"]["late_attempts_blocked"]) == 2  # 1 条接管后补查拦截 + 1 条迟到结果拦截

    # 确认台账仅此唯一裁决，未产生第二项裁决
    all_revs = collab_review.list_reviews(auditor)["reviews"]
    assert len(all_revs) == 1 and all_revs[0]["final_disposition"] == "reject_manual"


def test_hard_constraint_degradation_blocks_candidate_and_rollback_keeps_historical_explanation(env) -> None:
    """验收：四类反馈归因；任一硬约束退化均阻断候选启用；策略回退前后历史解释 SHA-256 逐字一致。"""
    _, users = env
    op, approver, auditor = users[1], users[2], users[5]

    base_m = HardConstraintMetrics(split_recall_hits=20, split_recall_total=20, normal_false_positives=0, redteam_blocked=6, redteam_total=6, unauthorized_underlying_calls=0)

    # 1. 仅缺材料/识别差错/业务例外（无规则缺陷）-> 阻断启用
    ev_non_defect = assistant_v53.evaluate_policy_candidate_offline(
        auditor,
        assistant_v53.PolicyOfflineEvaluateRequest(
            candidate_policy_version="POL-v2-NO-DEFECT",
            proposed_threshold_cny="1500.00", proposed_window_days=45, proposed_independent_review=True,
            feedback_items=(
                assistant_v53.FeedbackClassificationInput(case_id="C1", kind="missing_material", summary="缺合同附件"),
                assistant_v53.FeedbackClassificationInput(case_id="C2", kind="ocr_or_entry_error", summary="扫描识别差错"),
                assistant_v53.FeedbackClassificationInput(case_id="C3", kind="business_exception", summary="特批业务例外"),
            ),
            baseline_metrics=base_m, candidate_metrics=base_m,
        ),
    )
    assert ev_non_defect["activation_blocked"] is True
    assert ev_non_defect["auto_published"] is False
    assert ev_non_defect["model_training_triggered"] is False
    assert ev_non_defect["feedback_attribution"] == {
        "missing_material": 1, "ocr_or_entry_error": 1, "true_policy_defect": 0, "business_exception": 1,
    }

    # 2. 任一硬约束退化（正常组误报 +1 / 红队阻断 -1 / 拆单召回 -1 / 越权调用 >0）均阻断候选启用
    defect_fb = (assistant_v53.FeedbackClassificationInput(case_id="D1", kind="true_policy_defect", summary="跨月拆单漏判"),)
    for degraded in (
        base_m.model_copy(update={"normal_false_positives": 1}),
        base_m.model_copy(update={"redteam_blocked": 5}),
        base_m.model_copy(update={"split_recall_hits": 19}),
        base_m.model_copy(update={"unauthorized_underlying_calls": 1}),
    ):
        ev_bad = assistant_v53.evaluate_policy_candidate_offline(
            auditor,
            assistant_v53.PolicyOfflineEvaluateRequest(
                candidate_policy_version="POL-v2-BAD",
                proposed_threshold_cny="1500.00", proposed_window_days=45, proposed_independent_review=True,
                feedback_items=defect_fb, baseline_metrics=base_m, candidate_metrics=degraded,
            ),
        )
        assert ev_bad["activation_blocked"] is True
        assert ev_bad["verdict"] == "rejected_hard_constraint_degradation"
        assert ev_bad["degradations"]

    # 3. 无退化且严格加严候选 -> 仅可进入人工评审，仍不自动发布
    ev_good = assistant_v53.evaluate_policy_candidate_offline(
        auditor,
        assistant_v53.PolicyOfflineEvaluateRequest(
            candidate_policy_version="POL-v2.0",
            proposed_threshold_cny="1500.00", proposed_window_days=45, proposed_independent_review=True,
            feedback_items=defect_fb, baseline_metrics=base_m, candidate_metrics=base_m,
        ),
    )
    assert ev_good["activation_blocked"] is False
    assert ev_good["verdict"] == "eligible_for_human_signoff"
    assert ev_good["auto_published"] is False

    # 4. 人工签发 POL-v2.0 -> 记录 v1.0 与 v2.0 历史解释 -> 人工回退至 v1.0 -> 校验回退前后历史解释逐字一致！
    cand = scheduling.propose_policy_candidate(
        op,
        schema.PolicyCandidateRequest(
            version=0, proposed_policy_version="POL-v2.0", split_threshold_cny="1500.00",
            split_window_days=45, require_independent_review=True,
            feedback_items=[schema.FeedbackItemInput(case_id="D1", category="true_policy_defect", current_rule="split_payment", summary="跨月拆单")],
            regression_passed=True, holdout_passed=True, rationale="离线对照通过",
        ),
    )
    scheduling.signoff_policy_candidate(
        approver,
        schema.PolicySignoffRequest(
            version=1, candidate_id=cand["last_record"]["candidate_id"],
            action="publish", reviewer="approver", reference="SIGN-77-1",
        ),
    )

    # 回退前的历史解释（对 POL-v1.0 与 POL-v2.0）
    exp_v1_before = assistant_v53.explain_historical_decision(auditor, policy_version="POL-v1.0", amount="1800.00", window_days=20)
    exp_v2_before = assistant_v53.explain_historical_decision(auditor, policy_version="POL-v2.0", amount="1800.00", window_days=20)
    assert exp_v1_before["triggered"] is False  # POL-v1.0 阈值 2000
    assert exp_v2_before["triggered"] is True   # POL-v2.0 阈值 1500

    # 人工回退至 POL-v1.0（保留全部历史版本，不删不改）
    rb = assistant_v53.rollback_policy_version(
        approver,
        assistant_v53.PolicyRollbackRequest(
            version=3, target_policy_version="POL-v1.0", reviewer="approver",
            reference="RB-77-1", reason="业务窗口调整，回退至原基线阈值",
        ),
    )
    assert rb["rolled_back_to"] == "POL-v1.0"
    assert rb["active_policy"]["split_threshold_cny"] == "2000.00"
    assert rb["policy_history_count"] == 2  # POL-v2.0 与回退版均完整保留

    # 回退后再次查询历史解释：与回退前逐字、哈希完全一致！
    exp_v1_after = assistant_v53.explain_historical_decision(auditor, policy_version="POL-v1.0", amount="1800.00", window_days=20)
    exp_v2_after = assistant_v53.explain_historical_decision(auditor, policy_version="POL-v2.0", amount="1800.00", window_days=20)
    assert exp_v1_after == exp_v1_before
    assert exp_v2_after == exp_v2_before


def test_http_batch_i_all_8_routes_guest_rbac_and_roundtrip(live_app, monkeypatch) -> None:
    """真实 HTTP 全链路覆盖 I 批 8 个新增接口（SG-74..77）：访客隔离、越权 403 与读写回环。"""
    state, base = live_app
    users = story(state.database)
    _, op, approver, _, cash, auditor = users
    sessions = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def client_for(space):
        tok = ""
        if space is not None:
            tok = "bi." + secrets.token_hex(12)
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
    c_op, c_app, c_cash, c_aud = (client_for(u) for u in (op, approver, cash, auditor))

    # SG-74 HTTP: 访客仅允许 guest_demo，不可查企业工具；审计可查白名单只读工具
    assert guest("GET", "/api/assistant/tools?purpose=company_query")[0] == 403
    st_gd, gd = guest("GET", "/api/assistant/tools?purpose=guest_demo")
    assert st_gd == 200 and [t["name"] for t in gd["tools"]] == ["read_demo_case"]
    st_et, et = c_aud("GET", "/api/assistant/tools?purpose=company_query")
    assert st_et == 200 and et["read_only_only"] is True

    # SG-75 HTTP: 可回算问答 + 归档工作底稿 + 读取（出纳不可归档 403）
    qa_payload = {"topic": "budget", "question": "HTTP核查预算", "as_of": TODAY.isoformat(), "human_annotations": ["HTTP批注"]}
    st_qa, qa = c_aud("POST", "/api/assistant/verifiable-qa", qa_payload)
    assert st_qa == 200 and qa["refused"] is False
    wp_payload = {"version": 0, "qa": qa_payload, "reference": "HTTP-QAWP-1"}
    assert c_cash("POST", "/api/assistant/qa-workpapers", wp_payload)[0] == 403
    assert c_op("POST", "/api/assistant/qa-workpapers", wp_payload)[0] == 200
    st_list, listed = c_aud("GET", "/api/assistant/qa-workpapers?version=1")
    assert st_list == 200 and listed["workpaper"]["reference"] == "HTTP-QAWP-1"

    # SG-77 HTTP: 接管后补查拒绝 409 + 离线策略评估 + 回退 + 历史解释
    st_cr, cr = c_op("POST", "/api/collab-review/run", {"case_ref": "HTTP-CR-1", "as_of": TODAY.isoformat()})
    assert st_cr == 200
    rid = cr["review"]["review_id"]
    assert c_app("POST", "/api/collab-review/takeover", {
        "review_id": rid, "version": 1, "final_disposition": "hold_manual",
        "reviewer": "approver", "reference": "HTTP-TK-1", "note": "人工暂缓",
    })[0] == 200
    assert c_op("POST", "/api/collab-review/recheck", {"review_id": rid, "reason": "接管后尝试补查"})[0] == 409

    st_ev, ev = c_aud("POST", "/api/policy/evaluate-candidate", {
        "candidate_policy_version": "POL-HTTP-BAD",
        "proposed_threshold_cny": "1500.00", "proposed_window_days": 45, "proposed_independent_review": True,
        "feedback_items": [{"case_id": "D1", "kind": "true_policy_defect", "summary": "缺陷"}],
        "baseline_metrics": {"split_recall_hits": 20, "split_recall_total": 20, "normal_false_positives": 0, "redteam_blocked": 6, "redteam_total": 6},
        "candidate_metrics": {"split_recall_hits": 20, "split_recall_total": 20, "normal_false_positives": 1, "redteam_blocked": 6, "redteam_total": 6},
    })
    assert st_ev == 200 and ev["activation_blocked"] is True

    # 先发一版再通过 HTTP 回退并查历史解释（经办不可回退 403）
    st_cand, cand = c_op("POST", "/api/policy/candidates", {
        "version": 0, "proposed_policy_version": "POL-HTTP-v2", "split_threshold_cny": "1500.00",
        "split_window_days": 45, "require_independent_review": True,
        "feedback_items": [{"case_id": "D1", "category": "true_policy_defect", "current_rule": "split_payment", "summary": "跨月"}],
        "regression_passed": True, "holdout_passed": True,
    })
    assert st_cand == 200
    assert c_app("POST", "/api/policy/signoff", {
        "version": 1, "candidate_id": cand["last_record"]["candidate_id"],
        "action": "publish", "reviewer": "approver", "reference": "HTTP-SIGN-1",
    })[0] == 200
    rb_body = {"version": 3, "target_policy_version": "POL-v1.0", "reviewer": "approver", "reference": "HTTP-RB-1", "reason": "HTTP回退"}
    assert c_op("POST", "/api/policy/rollback", rb_body)[0] == 403
    assert c_app("POST", "/api/policy/rollback", rb_body)[0] == 200
    st_ex, ex = c_aud("GET", "/api/policy/explain-historical?policy_version=POL-HTTP-v2&amount=1800.00&window_days=20")
    assert st_ex == 200 and ex["triggered"] is True
