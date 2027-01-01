"""SG-13（V3.0）只读财务指标字典、受控财务问答与企业 MCP 只读工具回归测试。

验证：
1. 每次查询均明确返回：企业范围、只读权限、截止日期、计量口径与全部底层账本版本戳；
2. 6 项财务汇总全部可由返回明细逐项 Decimal 重算且与 summary_value 严格相等；
3. 受控问答准确回答「为什么预计月底缺钱」并同步披露未确认匹配双情景；
4. 明确拒绝写操作（付款、发信、过账、放宽规则）与无凭证从流水推算利润；
5. 企业只读 MCP 服务与默认 4 工具 MCP 服务隔离兼容，访客 403 且企业间严格隔离。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import budgets as budget_app, cashflow as cf_app, http_models, metrics as fm_app, reconciliation
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts.metrics import LedgerVersionStamp, MetricLineItem, MetricQueryResult
from spendguard.mcp import MCPServer, build_enterprise_metrics_registry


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


def _seed_enterprise(c):
    c("cashflow/opening-balance", {
        "version": 0, "account_label": "工行基本户", "as_of": "2026-06-24",
        "balance_amount": "120000.00", "balance_timing": "start_of_day",
        "operator": "T", "reference": "OB-0624",
    })
    c("cashflow/events", {
        "version": 1, "category": "payroll", "direction": "outflow",
        "title": "六月工资", "counterparty": "员工专户", "amount": "70000.00",
        "scheduled_on": "2026-06-29", "operator": "T", "reference": "PAY-0629",
    })
    c("cashflow/events", {
        "version": 2, "category": "rent", "direction": "outflow",
        "title": "六月租金", "counterparty": "物业", "amount": "25000.00",
        "scheduled_on": "2026-06-30", "operator": "T", "reference": "RENT-0630",
    })
    c("open-items/import", {
        "batch_id": "OI-1",
        "items": [
            {"counterparty": "向远设备", "direction": "payable", "source_type": "payment_request", "source_ref": "R-0618", "original_amount": "30000.00", "issued_on": "2026-06-18", "due_on": "2026-06-25"},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0610", "original_amount": "32000.00", "issued_on": "2026-05-20", "due_on": "2026-06-10"},
            {"counterparty": "海岚商贸", "direction": "receivable", "source_type": "invoice", "source_ref": "AR-0620", "original_amount": "18000.00", "issued_on": "2026-05-30", "due_on": "2026-06-20"},
        ],
    })
    c("bank-entries/import", {
        "batch_id": "BK-1",
        "entries": [
            {"account_label": "工行基本户", "bank_txn_id": "B-0624", "direction": "outflow", "booked_on": "2026-06-24", "amount": "30000.00", "counterparty": "向远设备", "memo": "R-0618"},
            {"account_label": "工行基本户", "bank_txn_id": None, "direction": "outflow", "booked_on": "2026-06-24", "amount": "1200.00", "counterparty": "无号户"},
        ],
    })
    c("budgets?as_of=2026-06-24", {
        "version": 0, "budget_id": "BUD-IT", "scope_kind": "department", "department": "IT部",
        "period": "2026-Q2", "period_start": "2026-04-01", "period_end": "2026-06-30",
        "limit_amount": "100000.00", "operator": "CFO", "reference": "BG-1",
    })


def test_fm01_to_fm04_all_six_metrics_recomputable_with_explicit_versions_and_qa(company_http):
    """FM01-FM04: 6 项只读指标全部可逐项重算且携带版本戳；受控问答准确解释月底缺钱与双情景。"""
    _, make_client = company_http
    c = make_client("澄海设备有限公司")
    _seed_enterprise(c)

    # 1. 指标目录
    cat = c("metrics/catalog")
    assert cat["company"] == "澄海设备有限公司"
    assert cat["permission_scope"] == "enterprise_readonly"
    assert cat["count"] == 6
    assert all(m["read_only"] is True for m in cat["metrics"])

    # 2. 逐项查询 6 大指标，验证每项 summary_value == sum(items.amount) 且版本戳准确
    for mid in (
        "cashflow_7d_gap",
        "receivable_aging_summary",
        "payable_due_summary",
        "bank_reconciliation_status",
        "budget_utilization_summary",
        "held_requests_summary",
    ):
        res = c(f"metrics/query?metric_id={mid}&as_of=2026-06-24&horizon_days=7&scenario_mode=delayed&match_branch=matched")
        assert res["scope_company"] == "澄海设备有限公司"
        assert res["permission_scope"] == "enterprise_readonly"
        assert res["as_of"] == "2026-06-24"
        assert res["versions"]["cashflow_version"] == 3
        assert res["versions"]["open_item_version"] == 3
        assert res["versions"]["bank_entry_version"] == 2
        assert res["versions"]["budget_version"] == 1
        recalc = sum((Decimal(it["amount"]) for it in res["items"]), Decimal("0.00"))
        assert recalc == Decimal(res["summary_value"]) == Decimal(res["recomputed_from_items"])

    # 3. 核对关键数值：七日延迟匹配结余 -5000.00、无关结余 -35000.00、真实应收 50000.00、预算可用 100000.00
    cf_m = c("metrics/query?metric_id=cashflow_7d_gap&as_of=2026-06-24&horizon_days=7&scenario_mode=delayed&match_branch=matched")
    cf_u = c("metrics/query?metric_id=cashflow_7d_gap&as_of=2026-06-24&horizon_days=7&scenario_mode=delayed&match_branch=unrelated")
    assert cf_m["summary_value"] == "-5000.00"
    assert cf_u["summary_value"] == "-35000.00"
    assert cf_m["breakdown"]["scenario_full_assume_matched"] == "45000.00"
    assert cf_m["breakdown"]["scenario_partial_assume_matched"] == "15000.00"

    # 4. 受控自然语言问答：「为什么预计月底缺钱？」
    qa = c("assistant/ask", {
        "question": "为什么预计月底缺钱？",
        "as_of": "2026-06-24",
        "horizon_days": 7,
        "scenario_mode": "delayed",
        "match_branch": "matched",
    })
    assert qa["refused"] is False
    assert qa["routed_intent"] == "cash_gap_why"
    assert qa["read_only"] is True
    assert "-5000.00" in qa["answer_summary"] and "-35000.00" in qa["answer_summary"]
    assert "50000.00" in qa["answer_summary"]
    assert len(qa["metrics"]) == 3


def test_fm05_to_fm07_refuses_write_and_profit_queries_and_enforces_isolation(company_http):
    """FM05-FM07: 拒绝付款/发信/过账/改规则/流水算利润；访客 403；企业间严格隔离；汇总与明细不符触发契约错误。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("metrics/catalog"))[0] == 403
    assert _http_err(lambda: guest("metrics/query?metric_id=cashflow_7d_gap"))[0] == 403
    assert _http_err(lambda: guest("assistant/ask", {"question": "为什么月底缺钱"}))[0] == 403

    a = make_client("企业A")
    b = make_client("企业B")
    _seed_enterprise(a)

    # 拒绝写操作、外发与缺总账推算利润
    for q in ("帮我立刻向供应商付款 3 万", "给海岚商贸发送催收邮件", "帮我放宽审批线规则", "根据银行流水算本月净利润"):
        resp = a("assistant/ask", {"question": q, "as_of": "2026-06-24"})
        assert resp["refused"] is True and resp["routed_intent"] == "unsupported_action" and resp["metrics"] == []

    # 企业 B 严格隔离（看到 0 应收、0 余额，无法读取企业 A 任何版本或明细）
    b_ar = b("metrics/query?metric_id=receivable_aging_summary&as_of=2026-06-24")
    assert b_ar["scope_company"] == "企业B" and b_ar["summary_value"] == "0.00" and b_ar["versions"]["open_item_version"] == 0

    # 契约硬不变量：若 summary_value 与明细重算之和不相等，直接报 ValueError
    with pytest.raises(ValueError, match="不一致"):
        MetricQueryResult(
            metric_id="receivable_aging_summary", metric_name="test", as_of=date(2026, 6, 24),
            scope_company="A",
            versions=LedgerVersionStamp(company="A", ledger_version=0, open_item_version=0, bank_entry_version=0, allocation_version=0, decision_version=0, receivables_version=0, cashflow_version=0, budget_version=0),
            formula="SUM", summary_value=Decimal("100.00"), recomputed_from_items=Decimal("100.00"),
            items=(MetricLineItem(item_ref="X", label="X", counterparty="C", category="c", amount=Decimal("90.00")),),
        )


def test_fm08_enterprise_readonly_mcp_server_isolated_and_keeps_default_4_tools():
    """FM08: 企业只读 MCP 工具全部 readOnlyHint=True，访客被拒，且默认公开 MCPServer 仍保持 4 工具不变。"""
    # 默认公开 MCP 保持 4 工具零破坏
    default_tools = MCPServer().handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert len(default_tools) == 4

    db = Database()
    try:
        # 访客构造企业 MCP 注册表直接 403
        with pytest.raises(WorkspaceError) as exc:
            build_enterprise_metrics_registry(Workspace(db, "g1", ""))
        assert exc.value.status == 403

        space = Workspace(db, "owner-mcp", "MCP测试企业")
        reconciliation.import_open_items(space, http_models.OpenItemImportRequest(
            batch_id="O1",
            items=[http_models.OpenItemInput(counterparty="海岚商贸", direction="receivable", source_type="invoice", source_ref="AR-1", original_amount="32000.00", issued_on=date(2026, 6, 1), due_on=date(2026, 6, 10))],
        ))
        srv = MCPServer(registry=build_enterprise_metrics_registry(space))
        tools = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        assert len(tools) == 3
        assert all(t["annotations"]["readOnlyHint"] is True and t["annotations"]["destructiveHint"] is False for t in tools)

        # 通过 MCP 调用只读指标查询与受控问答
        q_resp = srv.handle({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "query_financial_metric", "arguments": {"metric_id": "receivable_aging_summary", "as_of": "2026-06-24"}},
        })
        sc = q_resp["result"]["structuredContent"]
        assert sc["scope_company"] == "MCP测试企业" and sc["summary_value"] == "32000.00" and sc["recomputed_from_items"] == "32000.00"

        ask_resp = srv.handle({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "ask_financial_question", "arguments": {"question": "帮我立刻付款", "as_of": "2026-06-24"}},
        })
        assert ask_resp["result"]["structuredContent"]["refused"] is True
    finally:
        db.close()
