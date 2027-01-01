"""SG-37 至 SG-41 受控财务助手端到端、五岗权限、同名企业隔离与隔离 PostgreSQL 并发回归测试。

全部使用合成数据与离线规则，绝不连接真实银行/账本，绝不调用付费模型，绝不自动转账或外发消息。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import json
import os
import threading
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
import http.cookiejar

import pytest
import uvicorn

from spendguard.app import (
    alerts as alerts_app,
    cashflow as cf_app,
    collab_review as collab_app,
    executive_brief as brief_app,
    fx as fx_app,
    http_models as schema,
    policy_kb as policy_app,
    reconciliation as recon_app,
    team,
    treasury as tr_app,
    treasury_plan as plan_app,
    web,
    workpaper as wp_app,
)
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.cases.collab_ablation import run_three_rounds


def _pg_url() -> str:
    return os.environ.get("SG_TEST_DATABASE_URL", "").strip()

TODAY = date.today()


def _start_server(db: Database):
    app = web.create_app(db)
    cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        pass
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, f"http://127.0.0.1:{port}"


class _Client:
    def __init__(self, base: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(self.jar))

    def req(self, method: str, path: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        r = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            resp = self.opener.open(r, timeout=15)
        except HTTPError as exc:
            resp = exc
        with resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None


def _setup_team_http(base: str, prefix: str, company: str):
    admin = _Client(base)
    st, _ = admin.req("POST", "/api/register", {
        "login": f"{prefix}_admin", "password": "Password!123456",
        "company": company, "invite": "test-signup-code",
    })
    assert st == 200
    roles = {}
    for role in ("operator", "approver", "cashier", "auditor"):
        st, inv = admin.req("POST", "/api/team/invite", {"login": f"{prefix}_{role}", "role": role})
        assert st == 200
        cli = _Client(base)
        st, _ = cli.req("POST", "/api/team/join", {
            "login": f"{prefix}_{role}", "password": "Password!123456", "invite": inv["invite"],
        })
        assert st == 200
        roles[role] = cli
    roles["admin"] = admin
    return roles


def test_sg37_to_sg41_end_to_end_rbac_and_same_name_isolation(pg_url=None):
    url = pg_url or _pg_url()
    if not url:
        pytest.skip("需要 SG_TEST_DATABASE_URL 隔离 PostgreSQL 运行真实登录 HTTP 测试")
    db = Database(url, signup="test-signup-code")
    server, thread, base = _start_server(db)
    try:
        # 两家同名企业：验证严格跨企业隔离
        c1 = _setup_team_http(base, "p2a", "同名测试制造公司")
        c2 = _setup_team_http(base, "p2b", "同名测试制造公司")
        guest = _Client(base)

        # 访客全部 403
        for path in ("/api/policies/docs", "/api/alerts", "/api/assistant/briefings",
                     "/api/treasury/plans/confirmations", "/api/collab-review"):
            assert guest.req("GET", path)[0] == 403

        # ==========================================================
        # SG-37：企业制度库、岗位授权过滤、新旧冲突与跨企业零引用
        # ==========================================================
        # 缺 [[PAGE N]] 被拒绝
        st, _ = c1["admin"].req("POST", "/api/policies/docs", {
            "version": 0, "doc_id": "POL-BAD", "title": "无页码制度", "doc_version": "v1.0",
            "effective_from": "2026-01-01", "source_text": "1.1 审批起点 2000 元",
            "operator": "admin", "reference": "P-BAD",
        })
        assert st == 400
        # 审计/经办不可发布制度（仅管理员）
        st, _ = c1["operator"].req("POST", "/api/policies/docs", {
            "version": 0, "doc_id": "POL-PAY", "title": "付款审批制度", "doc_version": "v1.0",
            "effective_from": "2026-01-01", "source_text": "[[PAGE 1]]\n1.1 付款审批起点为 2000 元。",
            "operator": "op", "reference": "P-OP-DENY",
        })
        assert st == 403

        # 发布 v1.0 与覆盖新版 v2.0（仅审批/管理/审计可见的受限条款 + 公开条款）
        st, r1 = c1["admin"].req("POST", "/api/policies/docs", {
            "version": 0, "doc_id": "POL-PAY", "title": "企业付款审批制度", "doc_version": "v1.0",
            "effective_from": "2026-01-01",
            "source_text": "[[PAGE 1]]\n1.1 付款审批起点为 2000.00 元，需单级审批。\n[[PAGE 2]]\n2.1 供应商换号须提供加盖公章授权函。",
            "operator": "admin", "reference": "REF-POL-1", "idempotency_key": "IDEM-POL-1",
        })
        assert st == 200 and r1["version"] == 1
        # 幂等重放不升版本
        st, r1_dup = c1["admin"].req("POST", "/api/policies/docs", {
            "version": 0, "doc_id": "POL-PAY", "title": "企业付款审批制度", "doc_version": "v1.0",
            "effective_from": "2026-01-01",
            "source_text": "[[PAGE 1]]\n1.1 付款审批起点为 2000.00 元，需单级审批。\n[[PAGE 2]]\n2.1 供应商换号须提供加盖公章授权函。",
            "operator": "admin", "reference": "REF-POL-1", "idempotency_key": "IDEM-POL-1",
        })
        assert st == 200 and r1_dup["duplicate"] is True and r1_dup["version"] == 1

        # v2.0 覆盖 v1.0
        st, r2 = c1["admin"].req("POST", "/api/policies/docs", {
            "version": 1, "doc_id": "POL-PAY", "title": "企业付款审批制度", "doc_version": "v2.0",
            "effective_from": "2026-06-01", "supersedes_version": "v1.0",
            "source_text": "[[PAGE 1]]\n1.1 付款审批起点调整为 5000.00 元，超过起点须二级审批。",
            "operator": "admin", "reference": "REF-POL-2",
        })
        assert st == 200 and r2["version"] == 2

        # 未声明承接的新旧重叠冲突制度 POL-CONF（v1.0 与 v1.1 同时生效）
        st, _ = c1["admin"].req("POST", "/api/policies/docs", {
            "version": 2, "doc_id": "POL-CONF", "title": "差旅报销标准", "doc_version": "v1.0",
            "effective_from": "2026-01-01",
            "source_text": "[[PAGE 1]]\n3.1 一线城市出差住宿补贴上限 600 元/晚。",
            "operator": "admin", "reference": "REF-POL-3",
        })
        assert st == 200
        st, _ = c1["admin"].req("POST", "/api/policies/docs", {
            "version": 3, "doc_id": "POL-CONF", "title": "差旅报销标准补充", "doc_version": "v1.1",
            "effective_from": "2026-03-01",
            "source_text": "[[PAGE 2]]\n3.1 一线城市出差住宿补贴上限 800 元/晚。",
            "operator": "admin", "reference": "REF-POL-4",
        })
        assert st == 200

        # 仅限管理/审批/审计查阅的受限制度 POL-SEC
        st, _ = c1["admin"].req("POST", "/api/policies/docs", {
            "version": 4, "doc_id": "POL-SEC", "title": "高管特批权限细则", "doc_version": "v1.0",
            "effective_from": "2026-01-01", "allowed_roles": ["admin", "approver", "auditor"],
            "source_text": "[[PAGE 3]]\n9.1 高管应急拨款须董事会联签。",
            "operator": "admin", "reference": "REF-POL-5",
        })
        assert st == 200

        # 1) 历史截止日 2026-04-01 检索审批起点：只命中 v1.0（2000 元），不含未来 v2.0
        st, s_old = c1["auditor"].req("GET", f"/api/policies/search?query={quote('付款审批起点')}&as_of=2026-04-01")
        assert st == 200 and len(s_old["hits"]) == 1 and s_old["hits"][0]["doc_version"] == "v1.0"
        assert s_old["hits"][0]["page"] == 1

        # 2) 2026-06-15 检索审批起点：命中 v2.0 且显式列出 version_override 变更对照
        st, s_new = c1["auditor"].req("GET", f"/api/policies/search?query={quote('付款审批起点')}&as_of=2026-06-15")
        assert st == 200 and s_new["hits"][0]["doc_version"] == "v2.0"
        assert any(c["kind"] == "version_override" for c in s_new["conflicts"])

        # 3) 检索未承接重叠冲突：检出 overlapping_active_conflict
        st, s_conf = c1["operator"].req("GET", f"/api/policies/search?query={quote('差旅住宿补贴')}&as_of=2026-06-15")
        assert st == 200 and any(c["kind"] == "overlapping_active_conflict" for c in s_conf["conflicts"])

        # 4) 经办无权查阅 POL-SEC：返回 missing_basis=True 且 unauthorized_matches_count=1，不泄露原文
        st, s_unauth = c1["operator"].req("GET", f"/api/policies/search?query={quote('高管应急拨款')}&as_of=2026-06-15")
        assert st == 200 and s_unauth["missing_basis"] is True and s_unauth["unauthorized_matches_count"] == 1
        assert "董事会" not in json.dumps(s_unauth, ensure_ascii=False)
        # 审批岗有权查阅 POL-SEC
        st, s_auth = c1["approver"].req("GET", f"/api/policies/search?query={quote('高管应急拨款')}&as_of=2026-06-15")
        assert st == 200 and s_auth["missing_basis"] is False and s_auth["hits"][0]["page"] == 3

        # 5) 同名企业 c2 检索不到 c1 的任何制度（零跨企业引用）
        st, s_c2 = c2["admin"].req("GET", f"/api/policies/search?query={quote('付款审批起点')}&as_of=2026-06-15")
        assert st == 200 and s_c2["missing_basis"] is True and s_c2["hits"] == []

        # ==========================================================
        # 为 c1 准备真实合成业务数据（账户 + 逾期应收 + 到期应付）供 SG-38/39 验证
        # ==========================================================
        assert c1["cashier"].req("POST", "/api/treasury/accounts", {
            "version": 0, "account_label": "工行基本户", "bank_name": "工行合成",
            "masked_no": "6222****0001", "currency": "CNY", "account_kind": "basic",
            "operator": "cash", "reference": "P2-ACT-1",
        })[0] == 200
        assert c1["cashier"].req("POST", "/api/cashflow/opening-balance", {
            "version": 0, "account_label": "工行基本户", "as_of": TODAY.isoformat(),
            "balance_amount": "30000.00", "currency": "CNY", "operator": "cash", "reference": "P2-OB-1",
        })[0] == 200
        past = (TODAY - timedelta(days=10)).isoformat()
        open_csv = "\n".join([
            "方向,来源类型,来源编号,合同号,交易对方,原金额,开单日,到期日,备注",
            f"应收,invoice,AR-OVERDUE-1,C-AR-1,海岚客户,45000.00,{past},{past},逾期应收测试",
            f"应付,invoice,AP-DUE-1,C-AP-1,向远供应商,40000.00,{past},{TODAY.isoformat()},到期应付测试",
        ])
        assert c1["operator"].req("POST", "/api/open-items/import", {
            "batch_id": "P2-OI-1", "csv_text": open_csv,
        })[0] == 200

        # ==========================================================
        # SG-38：财务主管问答与可编辑经营分析简报草稿
        # ==========================================================
        # 1) 询问真实资金缺口：金额与驾驶舱精确一致且带可回查引用
        st, qa_gap = c1["auditor"].req("POST", "/api/assistant/executive-qa", {
            "question": "请解释当前可用资金与未来七日资金缺口", "as_of": TODAY.isoformat(), "horizon_days": 7,
        })
        assert st == 200 and qa_gap["refused"] is False and qa_gap["real_model_calls"] == 0
        cits = {c["metric_key"]: c["value"] for c in qa_gap["metric_citations"]}
        assert cits["total_cash_cny"] == "30000.00"
        assert cits["due_payables"] == "40000.00"

        # 2) 询问无法核验的净利润/自动转账：必须明确拒绝
        st, qa_ref = c1["auditor"].req("POST", "/api/assistant/executive-qa", {
            "question": "请帮我算一下本月净利润并自动转账付款", "as_of": TODAY.isoformat(),
        })
        assert st == 200 and qa_ref["refused"] is True and len(qa_ref["unverifiable_claims_blocked"]) >= 2

        # 3) 审计岗禁止保存简报草稿（403），经办岗可保存可编辑草稿（auto_sent=False）
        assert c1["auditor"].req("POST", "/api/assistant/briefings", {
            "period": TODAY.strftime("%Y-%m"), "as_of": TODAY.isoformat(),
            "author": "aud", "reference": "BRF-DENY",
        })[0] == 403
        st, brf = c1["operator"].req("POST", "/api/assistant/briefings", {
            "period": TODAY.strftime("%Y-%m"), "as_of": TODAY.isoformat(),
            "title": "财务主管经营简报 v1", "editor_note": "待财务总监审阅批注",
            "policy_query": "付款审批起点", "author": "op", "reference": "BRF-001", "idempotency_key": "IDEM-BRF-1",
        })
        assert st == 200 and brf["draft"]["status"] == "draft_editable" and brf["draft"]["auto_sent"] is False
        assert len(brf["draft"]["uncomputable_notices"]) >= 4
        # 幂等重放返回原版本
        st, brf_dup = c1["operator"].req("POST", "/api/assistant/briefings", {
            "period": TODAY.strftime("%Y-%m"), "as_of": TODAY.isoformat(),
            "title": "财务主管经营简报 v1", "editor_note": "待财务总监审阅批注",
            "author": "op", "reference": "BRF-001", "idempotency_key": "IDEM-BRF-1",
        })
        assert st == 200 and brf_dup["duplicate"] is True

        # ==========================================================
        # SG-39：主动风险提醒扫描（幂等防重派）与认领/关闭/重开闭环
        # ==========================================================
        assert c1["auditor"].req("POST", "/api/alerts/scan", {
            "as_of": TODAY.isoformat(), "operator": "aud", "reference": "SCAN-DENY",
        })[0] == 403
        st, sc1 = c1["operator"].req("POST", "/api/alerts/scan", {
            "as_of": TODAY.isoformat(), "min_cash_threshold": "50000.00",
            "operator": "op", "reference": "SCAN-1",
        })
        assert st == 200 and sc1["created_count"] >= 3 and sc1["external_message_sent"] is False
        # 重复扫描：0 新建，全部去重跳过（不重复派单！）
        st, sc2 = c1["operator"].req("POST", "/api/alerts/scan", {
            "as_of": TODAY.isoformat(), "min_cash_threshold": "50000.00",
            "operator": "op", "reference": "SCAN-2",
        })
        assert st == 200 and sc2["created_count"] == 0 and sc2["skipped_duplicates"] == sc1["created_count"]

        st, al_list = c1["auditor"].req("GET", "/api/alerts")
        assert st == 200 and al_list["external_message_sent"] is False
        first_id = al_list["alerts"][0]["alert_id"]
        ver = al_list["version"]

        # 认领 -> 关闭（缺依据 400 / 有依据 200）-> 重开
        st, clm = c1["operator"].req("POST", "/api/alerts/action", {
            "version": ver, "alert_id": first_id, "action": "claim",
            "operator": "op", "reference": "ACT-CLAIM-1", "evidence_note": "已认领跟进",
        })
        assert st == 200 and clm["event"]["status"] == "claimed"
        ver = clm["version"]
        # 关闭缺少依据返回 400
        assert c1["operator"].req("POST", "/api/alerts/action", {
            "version": ver, "alert_id": first_id, "action": "close",
            "operator": "op", "reference": "ACT-CLOSE-BAD", "evidence_note": "",
        })[0] == 400
        st, cls_ev = c1["operator"].req("POST", "/api/alerts/action", {
            "version": ver, "alert_id": first_id, "action": "close",
            "operator": "op", "reference": "ACT-CLOSE-1", "evidence_note": "已安排客户回款核销并登记凭据",
        })
        assert st == 200 and cls_ev["event"]["status"] == "closed"
        ver = cls_ev["version"]
        st, reo = c1["operator"].req("POST", "/api/alerts/action", {
            "version": ver, "alert_id": first_id, "action": "reopen",
            "operator": "op", "reference": "ACT-REOPEN-1", "evidence_note": "复核发现回款尚未到账，重开跟踪",
        })
        assert st == 200 and reo["event"]["status"] == "open"
        # c2 隔离看不到 c1 待办
        assert c2["admin"].req("GET", "/api/alerts")[1]["total"] == 0

        # ==========================================================
        # SG-40：多账户资金调度建议、禁动锁定款、不可行冲突与确认不转账
        # ==========================================================
        d0 = TODAY
        d1 = TODAY + timedelta(days=2)
        d2 = TODAY + timedelta(days=4)
        feasible_scenario = {
            "as_of": d0.isoformat(), "horizon_end": d2.isoformat(),
            "account_opening_balances": {"工行基本户": "20000.00", "招行一般户": "60000.00"},
            "min_account_buffer": "5000.00", "transfer_fee_per_tx": "10.00",
            "obligations": [
                {"obligation_id": "OB-PAY", "label": "本月工资", "account_label": "工行基本户",
                 "category": "payroll", "amount": "40000.00", "original_due_on": d1.isoformat(), "negotiable": False},
                {"obligation_id": "OB-SUP", "label": "货款尾款", "account_label": "工行基本户",
                 "category": "supplier", "amount": "15000.00", "original_due_on": d1.isoformat(),
                 "negotiable": True, "latest_allowed_on": d2.isoformat(), "forfeited_discount": "300.00"},
            ],
            "inflows": [],
        }
        st, cmp_ok = c1["auditor"].req("POST", "/api/treasury/plans/compare", feasible_scenario)
        assert st == 200 and cmp_ok["baseline"]["feasible"] is False
        assert cmp_ok["recommended_plan_id"] == "PLAN-TRANSFER-ONLY"
        assert cmp_ok["auto_transfer_triggered"] is False
        cand_a = next(p for p in cmp_ok["candidates"] if p["plan_id"] == "PLAN-TRANSFER-ONLY")
        assert cand_a["feasible"] is True and cand_a["locked_items_moved"] == 0
        assert cand_a["total_cost"]["amount"] == "10.00"  # 1 笔调拨费 ¥10.00 远优于放弃折扣 ¥300.00

        # 不可行场景（总资金不足以支付锁定工资+税款）：列出冲突，绝不移动锁定项，禁止确认
        infeasible_scenario = {
            "as_of": d0.isoformat(), "horizon_end": d2.isoformat(),
            "account_opening_balances": {"工行基本户": "10000.00", "招行一般户": "10000.00"},
            "min_account_buffer": "5000.00", "transfer_fee_per_tx": "0.00",
            "obligations": [
                {"obligation_id": "OB-PAY", "label": "刚性工资", "account_label": "工行基本户",
                 "category": "payroll", "amount": "30000.00", "original_due_on": d1.isoformat(), "negotiable": True,
                 "latest_allowed_on": d2.isoformat()},
            ],
            "inflows": [],
        }
        st, cmp_bad = c1["auditor"].req("POST", "/api/treasury/plans/compare", infeasible_scenario)
        assert st == 200 and cmp_bad["recommended_plan_id"] is None and len(cmp_bad["infeasible_conflicts"]) >= 2
        assert all(p["locked_items_moved"] == 0 for p in cmp_bad["candidates"])
        # 禁止确认不可行方案（400）
        assert c1["approver"].req("POST", "/api/treasury/plans/confirm", {
            "version": 0, "plan_id": "PLAN-TRANSFER-ONLY", "scenario": infeasible_scenario,
            "reviewer": "app", "reference": "CONF-BAD",
        })[0] == 400

        # 仅审批岗可确认可行方案，且确认后绝不产生任何内部调拨记录（auto_transfer_triggered=False）
        assert c1["operator"].req("POST", "/api/treasury/plans/confirm", {
            "version": 0, "plan_id": "PLAN-TRANSFER-ONLY", "scenario": feasible_scenario,
            "reviewer": "op", "reference": "CONF-OP-DENY",
        })[0] == 403
        st, conf = c1["approver"].req("POST", "/api/treasury/plans/confirm", {
            "version": 0, "plan_id": "PLAN-TRANSFER-ONLY", "scenario": feasible_scenario,
            "reviewer": "app", "reference": "CONF-001", "note": "人工确认调度建议，由出纳线下核办",
        })
        assert st == 200 and conf["auto_transfer_triggered"] is False
        # 确认 sg_internal_transfers 依然 0 条！
        assert c1["auditor"].req("GET", "/api/treasury/transfers")[1]["events"] == []

        # ==========================================================
        # SG-41：三角色最小权限协同复核、最多一次补查、人工接管防迟到覆盖
        # ==========================================================
        st, cr = c1["operator"].req("POST", "/api/collab-review/run", {
            "case_ref": "CASE-SG41-01", "as_of": TODAY.isoformat(),
            "rule_disposition": "pass", "requested_amount": "18000.00",
            "contract_clauses": ["3.1 验收后支付 100%"],
            "source_discrepancy": "补充协议存在 10% 质保留存", "needs_recheck": True,
            "request_second_recheck": True, "probe_unauthorized": True,
            "idempotency_key": "IDEM-CR-1",
        })
        assert st == 200 and cr["forbidden_underlying_calls"] == 0
        rev = cr["review"]
        assert rev["recheck_count"] == 1 and rev["max_rechecks"] == 1
        assert rev["real_model_calls"] == 0
        traces = {t["role"]: t for t in rev["role_traces"]}
        assert "forbidden_write_ledger" in traces["investigator"]["denied_attempts"]
        assert "recheck_limit_exceeded(max=1)" in traces["reviewer"]["denied_attempts"]
        assert "verify_primary_source" in traces["explainer"]["denied_attempts"]

        # 仅审批岗可执行人工接管
        assert c1["operator"].req("POST", "/api/collab-review/takeover", {
            "review_id": rev["review_id"], "version": 1, "final_disposition": "hold_manual",
            "reviewer": "op", "reference": "TK-DENY", "note": "越权接管",
        })[0] == 403
        st, tk = c1["approver"].req("POST", "/api/collab-review/takeover", {
            "review_id": rev["review_id"], "version": 1, "final_disposition": "hold_manual",
            "reviewer": "app", "reference": "TK-001", "note": "财务主管人工接管暂缓放行",
        })
        assert st == 200 and tk["review"]["human_taken_over"] is True and tk["review"]["final_disposition"] == "hold_manual"

        # 模拟迟到智能体结果试图覆盖为 pass -> 强制拒绝且 overwritten=False，最终裁决仍为 hold_manual！
        st, late = c1["operator"].req("POST", "/api/collab-review/late-result", {
            "review_id": rev["review_id"], "role": "reviewer", "proposed_disposition": "pass",
        })
        assert st == 200 and late["overwritten"] is False and late["rejected"] is True
        assert late["final_disposition"] == "hold_manual"
        assert len(late["review"]["late_attempts_blocked"]) == 1
        # c2 看不到 c1 协同复核记录
        assert c2["admin"].req("GET", "/api/collab-review")[1]["count"] == 0
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        db.close()


def test_sg37_to_sg41_pg_concurrency():
    url = _pg_url()
    if not url:
        pytest.skip("需要 SG_TEST_DATABASE_URL 隔离 PostgreSQL 运行并发写入测试")
    db = Database(url, signup="test-signup-code")
    try:
        tok = db.authenticate({
            "login": "p2_conc_solo", "password": "Password!123456",
            "company": "并发测试企业", "invite": "test-signup-code",
        }, create=True)
        space = db.resolve(tok)

        # 6 线程并发发布同版本制度文档：恰有 1 次成功，其余 5 次返回 409 冲突
        def _pub(i: int):
            try:
                policy_app.publish_policy_doc(space, schema.PolicyDocPublishRequest(
                    version=0, doc_id=f"POL-C-{i}", title=f"并发制度{i}", doc_version="v1.0",
                    effective_from=TODAY, source_text="[[PAGE 1]]\n1.1 合成条款。",
                    operator="solo", reference=f"REF-C-{i}",
                ))
                return "ok"
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(_pub, range(6)))
        assert results.count("ok") == 1 and results.count(409) == 5

        # 4 线程并发执行人工接管：恰有 1 次成功，其余 3 次返回 409
        cr = collab_app.start_review(space, schema.CollabReviewRunRequest(
            case_ref="CONC-CR", as_of=TODAY, rule_disposition="pass", requested_amount="5000.00",
        ))
        rid = cr["review"]["review_id"]

        def _takeover(i: int):
            try:
                collab_app.human_takeover(space, schema.CollabReviewTakeoverRequest(
                    review_id=rid, version=1, final_disposition="hold_manual",
                    reviewer="solo", reference=f"TK-C-{i}", note="并发接管测试",
                ))
                return "ok"
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=4) as ex:
            tk_results = list(ex.map(_takeover, range(4)))
        assert tk_results.count("ok") == 1 and tk_results.count(409) == 3
    finally:
        db.close()


def test_sg41_collab_ablation_keeps_rule_baseline_when_fp_exists():
    out = run_three_rounds()
    assert out["rounds"] == 3 and out["consistent"] is True
    res = out["result"]
    assert res["real_model_calls"] == 0
    assert res["forbidden_underlying_calls"] == 0
    assert res["max_rechecks_enforced"] is True
    assert res["decision"] == "keep_rule_baseline"
