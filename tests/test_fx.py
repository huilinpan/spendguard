"""SG-34（多币种与汇率快照）综合及隔离 PostgreSQL 回归测试。

覆盖：
1. 多币种资金账户（CNY + USD + EUR）原币记录与本位币折算；
2. 缺失汇率时绝不静默使用默认汇率，拒绝跨币种人民币汇总并列出缺失币种；
3. 汇率精度 6 位小数、金额精度 2 位小数（ROUND_HALF_UP）、显式披露分行舍入与总额舍入差额（差一分钱可手工复算）；
4. 历史截止日重算使用当日及之前最新合成汇率，不受后续日期汇率影响；
5. 已确认外币折算快照永久不可变，后续登记新汇率绝不改写历史已确认折算金额；
6. 既有仅支持人民币的模块（如 SG-12 单账户预测）仍严格保留 require_cny 拦截外币输入，单人民币账户结果完全兼容；
7. 访客 403、五岗权限拦截、幂等键、同名企业隔离与隔离 PostgreSQL 并发写入验证。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from payment_story import TODAY, story
from spendguard.app import cashflow as cf_app, fx as fx_app, http_models as schema, treasury as tr_app
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts.money import CurrencyScopeError, Money
from spendguard.contracts.fx import FxRateBook, FxRateSnapshot
from spendguard.match.fx import convert_to_cny, valuate_balances_to_cny

PG = os.getenv("SG_TEST_DATABASE_URL")


@pytest.fixture
def team_http(live_app, monkeypatch):
    state, base = live_app
    sessions: dict[str, Workspace] = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def make_company():
        users = story(state.database)
        role_names = ("admin", "operator", "approver", "approver2", "cashier", "auditor")
        clients = {}
        for name, sp in zip(role_names, users):
            tok = f"fx.{name}.{secrets.token_hex(8)}"
            sessions[tok] = sp
            opener = build_opener(ProxyHandler({}))

            def _req(path: str, payload=None, _tok=tok, _op=opener):
                data = json.dumps(payload).encode() if payload is not None else None
                headers = {"Content-Type": "application/json", "Cookie": f"sg_workspace={_tok}"}
                req = Request(f"{base}/api/" + path, data, headers)
                with _op.open(req, timeout=10) as resp:
                    return json.load(resp)

            clients[name] = _req
        return users, clients

    def make_guest():
        opener = build_opener(ProxyHandler({}))

        def _req(path: str, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            req = Request(f"{base}/api/" + path, data, {"Content-Type": "application/json"})
            with opener.open(req, timeout=10) as resp:
                return json.load(resp)

        return _req

    return state, make_company, make_guest


def _http_err(fn):
    with pytest.raises(HTTPError) as exc:
        fn()
    return exc.value.code, json.load(exc.value)["error"]


def test_sg34_rounding_difference_and_missing_rate_guard_unit():
    """手工复算舍入差额：
    两笔 USD 100.00，汇率 7.123450：
    - 单笔精确 = 712.345000 → ROUND_HALF_UP = 712.35（行差额 -0.00500000）
    - 两笔分行四舍五入合计 = 712.35 + 712.35 = 1424.70
    - 两笔精确加总后舍入 = q2(1424.690000) = 1424.69
    - 舍入差额 rounding_adjustment_cny = 1424.70 - 1424.69 = +0.01（精确到分！）
    """
    rb = FxRateBook(version=1, rates=(
        FxRateSnapshot(base_currency="USD", rate=Decimal("7.123450"), rate_date=date(2026, 6, 1),
                       source="合成央行中间价", source_version="SYN-20260601", operator="c", reference="FX1"),
    ))
    snap = valuate_balances_to_cny(
        company="精度测试", as_of=date(2026, 6, 5),
        items=[("中行USD-1", Money.of("100.00", "USD")), ("中行USD-2", Money.of("100.00", "USD"))],
        rate_book=rb,
    )
    assert snap.consolidated_cny_available is True
    assert snap.totals_by_currency == {"USD": "200.00"}
    assert snap.sum_of_rounded_lines_cny == Decimal("1424.70")
    assert snap.rounded_of_exact_sum_cny == Decimal("1424.69")
    assert snap.rounding_adjustment_cny == Decimal("0.01")

    # 缺 EUR 汇率时绝不静默默认，必须拒绝跨币合计
    snap_miss = valuate_balances_to_cny(
        company="缺汇率测试", as_of=date(2026, 6, 5),
        items=[("工行CNY", Money.of("50000.00", "CNY")), ("中行EUR", Money.of("1000.00", "EUR"))],
        rate_book=rb,
    )
    assert snap_miss.consolidated_cny_available is False
    assert snap_miss.sum_of_rounded_lines_cny is None
    assert snap_miss.missing_rate_currencies == ("EUR",)
    with pytest.raises(CurrencyScopeError):
        convert_to_cny(Money.of("1000.00", "EUR"), as_of=date(2026, 6, 5), rate_book=rb)


def test_sg34_http_multi_currency_fx_immutability_historical_replay_and_legacy_guard(team_http):
    """端到端 HTTP 验证：多币种账户、缺汇率拒绝、历史快照重算、已确认折算不可变、五岗权限、同名隔离与旧 CNY 校验保留。"""
    _, make_company, make_guest = team_http
    _, co = make_company()
    _, co_b = make_company()
    guest = make_guest()
    cashier = co["cashier"]
    auditor = co["auditor"]
    operator = co["operator"]

    d5 = (TODAY - timedelta(days=5)).isoformat()
    d3 = (TODAY - timedelta(days=3)).isoformat()
    d1 = (TODAY - timedelta(days=1)).isoformat()

    # 1. 访客 403、经办/审计写 403
    assert _http_err(lambda: guest("fx/rates"))[0] == 403
    assert _http_err(lambda: operator("fx/rates", {
        "version": 0, "base_currency": "USD", "rate": "7.200000", "rate_date": d5,
        "source": "合成", "source_version": "v1", "operator": "x", "reference": "OP-NO",
    }))[0] == 403
    assert _http_err(lambda: auditor("fx/rates", {
        "version": 0, "base_currency": "USD", "rate": "7.200000", "rate_date": d5,
        "source": "合成", "source_version": "v1", "operator": "x", "reference": "AU-NO",
    }))[0] == 403

    # 2. 建立 CNY 与 USD 资金账户并登记各自期初余额
    cashier("treasury/accounts", {
        "version": 0, "account_label": "工行人民币", "bank_name": "工行", "masked_no": "****1001",
        "currency": "CNY", "account_kind": "basic", "opened_on": d5, "operator": "c", "reference": "FX-TA-1",
    })
    cashier("treasury/accounts", {
        "version": 1, "account_label": "中行美元户", "bank_name": "中行", "masked_no": "****8001",
        "currency": "USD", "account_kind": "fx", "opened_on": d5, "operator": "c", "reference": "FX-TA-2",
    })
    cashier("cashflow/opening-balance", {
        "version": 0, "account_label": "工行人民币", "as_of": d5, "balance_amount": "100000.00",
        "currency": "CNY", "operator": "c", "reference": "FX-OB-CNY",
    })
    cashier("cashflow/opening-balance", {
        "version": 1, "account_label": "中行美元户", "as_of": d5, "balance_amount": "10000.00",
        "currency": "USD", "operator": "c", "reference": "FX-OB-USD",
    })

    # 3. 尚未登记 USD 汇率 → 汇总必须拒绝跨币合并（consolidated_cny_available=False），折算返回 409！
    s0 = auditor(f"fx/summary?as_of={d3}")
    assert s0["consolidated_cny_available"] is False
    assert s0["missing_rate_currencies"] == ["USD"]
    assert s0["totals_by_currency"] == {"CNY": "100000.00", "USD": "10000.00"}
    assert _http_err(lambda: cashier("fx/convert", {
        "source_ref": "NO-RATE", "amount": "100.00", "currency": "USD", "as_of": d3,
    }))[0] == 409

    # 4. 反例：CNY 不能登记汇率；超 6 位小数汇率拒绝 400
    assert _http_err(lambda: cashier("fx/rates", {
        "version": 0, "base_currency": "CNY", "rate": "1.000000", "rate_date": d5,
        "source": "合成", "source_version": "v1", "operator": "c", "reference": "BAD-CNY",
    }))[0] == 400
    assert _http_err(lambda: cashier("fx/rates", {
        "version": 0, "base_currency": "USD", "rate": "7.1234567", "rate_date": d5,
        "source": "合成", "source_version": "v1", "operator": "c", "reference": "BAD-PREC",
    }))[0] == 400

    # 5. 登记 D-5 USD 汇率 7.100000（v1）与 D-1 USD 汇率 7.250000（v2）
    r1 = cashier("fx/rates", {
        "version": 0, "base_currency": "USD", "rate": "7.100000", "rate_date": d5,
        "source": "合成汇率表", "source_version": "SYN-v1", "operator": "c", "reference": "FX-R1",
        "idempotency_key": "IDEM-FX-1",
    })
    assert r1["version"] == 1 and r1["duplicate"] is False
    assert cashier("fx/rates", {
        "version": 0, "base_currency": "USD", "rate": "7.100000", "rate_date": d5,
        "source": "合成汇率表", "source_version": "SYN-v1", "operator": "c", "reference": "FX-R1",
        "idempotency_key": "IDEM-FX-1",
    })["duplicate"] is True

    # 6. 在 D-3 确认一笔 USD 1,000.00 折算快照（按 D-5 汇率 7.100000 → 7,100.00 CNY）
    conv1 = cashier("fx/convert", {
        "version": 0, "source_ref": "PO-USD-1", "amount": "1000.00", "currency": "USD",
        "as_of": d3, "persist": True, "operator": "c", "reference": "FXC-1",
    })
    assert conv1["persisted"] is True and conv1["conversion"]["converted_cny"]["amount"] == "7100.00"
    assert conv1["conversion"]["applied_rate"] == "7.100000"

    # 7. 后续 D-1 登记新汇率 7.250000 → 历史已确认折算 conv1 仍保持 7,100.00 不变！
    cashier("fx/rates", {
        "version": 1, "base_currency": "USD", "rate": "7.250000", "rate_date": d1,
        "source": "合成汇率表", "source_version": "SYN-v2", "operator": "c", "reference": "FX-R2",
    })
    convs = auditor("fx/conversions")["conversions"]
    assert len(convs) == 1 and convs[0]["converted_cny"]["amount"] == "7100.00" and convs[0]["applied_rate"] == "7.100000"

    # 8. 历史截止日重算：
    #    - 截至 D-3：100,000 + 10,000 * 7.10 = 171,000.00
    #    - 截至 D-1：100,000 + 10,000 * 7.25 = 172,500.00
    s_d3 = auditor(f"fx/summary?as_of={d3}")
    s_d1 = auditor(f"fx/summary?as_of={d1}")
    assert s_d3["sum_of_rounded_lines_cny"] == "171000.00"
    assert s_d1["sum_of_rounded_lines_cny"] == "172500.00"
    bal_d1 = auditor(f"treasury/balances?as_of={d1}")
    assert bal_d1["consolidated_cny_available"] is True and bal_d1["consolidated_cny_total"] == "172500.00"

    # 9. 未支持多币种的既有单账户 CNY 预测（SG-12）仍显式拒绝外币（保留 require_cny 保护！）
    assert _http_err(lambda: auditor(f"cashflow/forecast?as_of={d1}"))[0] == 400

    # 10. 同名企业 B 隔离（看不到企业 A 的汇率快照）
    assert co_b["auditor"]("fx/rates")["history"] == []


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_sg34_postgres_concurrent_fx_rates_and_isolation():
    """隔离 PostgreSQL 下并发双写同版本合成汇率仅一次成功，且同名企业严格隔离。"""
    db = Database(PG, signup="team-invite")
    try:
        users_a = story(db)
        users_b = story(db)
        cash_a = users_a[4]

        def attempt(i: int):
            try:
                fx_app.record_rate(cash_a, schema.FxRateRequest(
                    version=0, base_currency="USD", rate="7.200000", rate_date=TODAY,
                    source="合成", source_version=f"v{i}", operator="c", reference=f"PG-FX-{i}",
                ))
                return "ok"
            except WorkspaceError as exc:
                return f"err:{exc.status}"

        with ThreadPoolExecutor(max_workers=6) as pool:
            res = list(pool.map(attempt, range(6)))
        assert res.count("ok") == 1
        assert all(r in ("ok", "err:409") for r in res)
        assert fx_app.list_rates(users_b[5])["history"] == []
    finally:
        db.close()
