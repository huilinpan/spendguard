"""SG-19（V4.1）预算执行偏差分析与分级预警回归测试（BV01–BV08）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app.workspace import Workspace
from spendguard.contracts.budgets import BudgetBook, BudgetEvent, BudgetLine
from spendguard.contracts.money import Money
from spendguard.match.budget_variance import build_budget_variance


def _sample_book() -> BudgetBook:
    # 期间统一为 2026-04-01 至 2026-06-30（共 91 天）
    # 当 as_of = 2026-05-15 时，elapsed = 45 天，elapsed_ratio = 45/91 ≈ 0.4945
    l_norm = BudgetLine(
        budget_id="BUD-NORM", scope_kind="department", department="研发部", period="2026-Q2",
        period_start=date(2026, 4, 1), period_end=date(2026, 6, 30), limit_amount=Money.of("100000.00"),
    )
    l_watch = BudgetLine(
        budget_id="BUD-WATCH", scope_kind="department", department="市场部", period="2026-Q2",
        period_start=date(2026, 4, 1), period_end=date(2026, 6, 30), limit_amount=Money.of("100000.00"),
    )
    l_warn = BudgetLine(
        budget_id="BUD-WARN", scope_kind="project", project="PRJ-ERP", period="2026-Q2",
        period_start=date(2026, 4, 1), period_end=date(2026, 6, 30), limit_amount=Money.of("100000.00"),
    )
    l_future = BudgetLine(
        budget_id="BUD-Q3", scope_kind="company", period="2026-Q3",
        period_start=date(2026, 7, 1), period_end=date(2026, 9, 30), limit_amount=Money.of("200000.00"),
    )
    return BudgetBook(
        version=7,
        events=(
            BudgetEvent(version=1, action="allocate", budget_id="BUD-NORM", amount=Money.of("100000.00"), occurred_on=date(2026, 4, 1), operator="CFO", reference="A1", budget_line=l_norm),
            BudgetEvent(version=2, action="allocate", budget_id="BUD-WATCH", amount=Money.of("100000.00"), occurred_on=date(2026, 4, 1), operator="CFO", reference="A2", budget_line=l_watch),
            BudgetEvent(version=3, action="allocate", budget_id="BUD-WARN", amount=Money.of("100000.00"), occurred_on=date(2026, 4, 1), operator="CFO", reference="A3", budget_line=l_warn),
            BudgetEvent(version=4, action="allocate", budget_id="BUD-Q3", amount=Money.of("200000.00"), occurred_on=date(2026, 4, 1), operator="CFO", reference="A4", budget_line=l_future),
            # 研发部占用 45,000（45% < 49.45% 时间进度 → normal）
            BudgetEvent(version=5, action="reserve", budget_id="BUD-NORM", request_no="R1", amount=Money.of("45000.00"), occurred_on=date(2026, 4, 20), operator="FIN", reference="R1"),
            # 市场部占用 62,000（62% 超前 49.45% 约 +12.55% → watch）
            BudgetEvent(version=6, action="reserve", budget_id="BUD-WATCH", request_no="R2", amount=Money.of("62000.00"), occurred_on=date(2026, 4, 22), operator="FIN", reference="R2"),
            # 项目 ERP 预占 30,000 + 已承诺 50,000 = 80,000（80% 超前 49.45% 约 +30.55% 且期末预计 161,777.78 超支 61,777.78 → warning）
            BudgetEvent(version=7, action="reserve", budget_id="BUD-WARN", request_no="R3", amount=Money.of("80000.00"), occurred_on=date(2026, 4, 25), operator="FIN", reference="R3"),
        ),
    )


def test_bv01_to_bv05_graded_alerts_pace_variance_overrun_and_future_exclusion():
    """BV01-BV05: 验证 normal / watch / warning / over_budget 四级预警、纯 Decimal 进度偏差与未来期间排除。"""
    book = _sample_book()
    snap = build_budget_variance(book, company="偏差测试公司", as_of=date(2026, 5, 15))
    assert snap.read_only is True
    # 未来期间 BUD-Q3 不纳入当期偏差
    by_id = {x.budget_id: x for x in snap.lines}
    assert set(by_id) == {"BUD-NORM", "BUD-WATCH", "BUD-WARN"}

    # BV01: normal
    assert by_id["BUD-NORM"].alert_level == "normal"
    assert by_id["BUD-NORM"].pace_variance_amount < Decimal("0.00")

    # BV02: watch（超前进度 >= 10% 且 < 20%）
    assert by_id["BUD-WATCH"].alert_level == "watch"
    assert by_id["BUD-WATCH"].pace_variance_ratio >= Decimal("0.1000")

    # BV03: warning（进度超前 >= 20% 且预计期末超支 > 0）
    assert by_id["BUD-WARN"].alert_level == "warning"
    assert by_id["BUD-WARN"].projected_overrun_amount.amount > Decimal("60000.00")
    assert by_id["BUD-WARN"].independent_of_contract_quota is True

    # BV04: 部门/项目筛选
    only_dept = build_budget_variance(book, company="偏差测试公司", as_of=date(2026, 5, 15), department="市场部")
    assert [x.budget_id for x in only_dept.lines] == ["BUD-WATCH"]

    # BV05: 调低预算总额导致超支 → over_budget
    over_line = BudgetLine(
        budget_id="BUD-OVER", scope_kind="department", department="运维部", period="2026-Q2",
        period_start=date(2026, 4, 1), period_end=date(2026, 6, 30), limit_amount=Money.of("50000.00"),
    )
    over_line_cut = over_line.model_copy(update={"limit_amount": Money.of("40000.00")})
    over_book = BudgetBook(
        version=3,
        events=(
            BudgetEvent(version=1, action="allocate", budget_id="BUD-OVER", amount=Money.of("50000.00"), occurred_on=date(2026, 4, 1), operator="CFO", reference="O1", budget_line=over_line),
            BudgetEvent(version=2, action="reserve", budget_id="BUD-OVER", request_no="RO1", amount=Money.of("45000.00"), occurred_on=date(2026, 4, 10), operator="FIN", reference="O2"),
            BudgetEvent(version=3, action="allocate", budget_id="BUD-OVER", amount=Money.of("40000.00"), occurred_on=date(2026, 5, 1), operator="CFO", reference="O3", budget_line=over_line_cut),
        ),
    )
    over_snap = build_budget_variance(over_book, company="超支公司", as_of=date(2026, 5, 15))
    assert over_snap.over_budget_count == 1
    assert over_snap.lines[0].alert_level == "over_budget"
    assert any("预算已超支 ¥5000.00" in r for r in over_snap.lines[0].alert_reasons)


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


def test_bv06_to_bv08_http_variance_guest_403_isolation_and_reserve_commit_no_double_count(company_http):
    """BV06-BV08: HTTP 访客 403、预占转承诺不重复计入占用、多企业严格隔离。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("budgets/variance?as_of=2026-05-15"))[0] == 403

    a = make_client("预算偏差企业甲")
    b = make_client("预算偏差企业乙")
    a("budgets?as_of=2026-04-01", {
        "version": 0, "budget_id": "BUD-IT", "scope_kind": "department", "department": "IT部",
        "period": "2026-Q2", "period_start": "2026-04-01", "period_end": "2026-06-30",
        "limit_amount": "100000.00", "occurred_on": "2026-04-01", "operator": "CFO", "reference": "BV-A1",
    })
    a("budgets/reserve?as_of=2026-04-10", {
        "version": 1, "budget_id": "BUD-IT", "request_no": "R-IT-1", "amount": "90000.00",
        "occurred_on": "2026-04-10", "operator": "FIN", "reference": "BV-R1",
    })
    # 转承诺后总占用仍为 90,000（绝不翻倍成 180,000）
    a("budgets/commit?as_of=2026-04-15", {
        "version": 2, "budget_id": "BUD-IT", "request_no": "R-IT-1", "amount": "90000.00",
        "occurred_on": "2026-04-15", "operator": "FIN", "reference": "BV-C1",
    })
    v = a("budgets/variance?as_of=2026-05-15")
    assert v["warning_count"] == 1 and v["over_budget_count"] == 0
    line = v["lines"][0]
    assert line["reserved_amount"]["amount"] == "0.00"
    assert line["committed_amount"]["amount"] == "90000.00"
    assert line["total_utilized"]["amount"] == "90000.00"
    assert line["utilization_ratio"] == "0.9000"

    # 企业 B 隔离
    vb = b("budgets/variance?as_of=2026-05-15")
    assert vb["lines"] == [] and vb["total_limit"]["amount"] == "0.00"
