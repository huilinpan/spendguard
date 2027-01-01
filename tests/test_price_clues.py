"""SG-20（V4.1）供应商历史价格波动与异常交易线索只读检测回归测试（PC01–PC08）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import ledger
from spendguard.app.workspace import Workspace
from spendguard.contracts.analytics import HistoricalPriceRecord, TransactionClueRecord
from spendguard.contracts.money import Money
from spendguard.match.price_clues import detect_price_and_tx_clues


def test_pc01_to_pc06_all_six_clue_classes_and_new_sku_no_false_alarm():
    """PC01-PC06: 覆盖涨价、异常暴跌、跨供应商溢价、临线凑整、7 日高频爆发、休眠重启及新 SKU 零误报。"""
    hist_p = [
        # 供应商甲 SKU-SRV 历史中位价 10,000（3 笔）
        HistoricalPriceRecord(record_id="HP1", supplier="供应商甲", sku="SKU-SRV", unit_price=Money.of("9800.00"), recorded_on=date(2026, 1, 10)),
        HistoricalPriceRecord(record_id="HP2", supplier="供应商甲", sku="SKU-SRV", unit_price=Money.of("10000.00"), recorded_on=date(2026, 2, 10)),
        HistoricalPriceRecord(record_id="HP3", supplier="供应商甲", sku="SKU-SRV", unit_price=Money.of("10200.00"), recorded_on=date(2026, 3, 10)),
        # 供应商乙同款 SKU-SRV 历史价 10,000（用于跨供应商同业比价）
        HistoricalPriceRecord(record_id="HP4", supplier="供应商乙", sku="SKU-SRV", unit_price=Money.of("10000.00"), recorded_on=date(2026, 3, 15)),
        # 供应商甲 SKU-CABLE 历史中位价 500
        HistoricalPriceRecord(record_id="HP5", supplier="供应商甲", sku="SKU-CABLE", unit_price=Money.of("500.00"), recorded_on=date(2026, 2, 1)),
        HistoricalPriceRecord(record_id="HP6", supplier="供应商甲", sku="SKU-CABLE", unit_price=Money.of("500.00"), recorded_on=date(2026, 3, 1)),
        # 全新 SKU-NEW 仅 1 条历史记录 → 不应误报
        HistoricalPriceRecord(record_id="HP7", supplier="供应商甲", sku="SKU-NEW", unit_price=Money.of("100.00"), recorded_on=date(2026, 4, 1)),
    ]
    cand_p = [
        # PC01: 供应商甲 SKU-SRV 涨至 14,000（+40% >= 35% → high price_spike）
        HistoricalPriceRecord(record_id="CP1", supplier="供应商甲", sku="SKU-SRV", unit_price=Money.of("14000.00"), recorded_on=date(2026, 6, 20)),
        # PC02: 供应商甲 SKU-CABLE 暴跌至 250（-50% <= -40% → warn price_drop_suspicious）
        HistoricalPriceRecord(record_id="CP2", supplier="供应商甲", sku="SKU-CABLE", unit_price=Money.of("250.00"), recorded_on=date(2026, 6, 20)),
        # PC03: 新供应商丙对 SKU-SRV 报价 15,000（高于甲乙中位价 10,000 达 +50% → high cross_supplier_premium）
        HistoricalPriceRecord(record_id="CP3", supplier="供应商丙", sku="SKU-SRV", unit_price=Money.of("15000.00"), recorded_on=date(2026, 6, 20)),
        # 新 SKU 样本不足 2 笔 → 零误报
        HistoricalPriceRecord(record_id="CP4", supplier="供应商甲", sku="SKU-NEW", unit_price=Money.of("500.00"), recorded_on=date(2026, 6, 20)),
    ]
    txs = [
        # PC04: 供应商丁 30 日内 3 笔紧贴 2,000 审批线（1950, 1980, 1990）→ high round_amount_structuring
        TransactionClueRecord(tx_id="TX-S1", supplier="供应商丁", amount=Money.of("1950.00"), occurred_on=date(2026, 6, 10)),
        TransactionClueRecord(tx_id="TX-S2", supplier="供应商丁", amount=Money.of("1980.00"), occurred_on=date(2026, 6, 15)),
        TransactionClueRecord(tx_id="TX-S3", supplier="供应商丁", amount=Money.of("1990.00"), occurred_on=date(2026, 6, 20)),
        # PC05: 供应商戊 7 日内爆发 4 笔 → warn burst_frequency
        TransactionClueRecord(tx_id="TX-B1", supplier="供应商戊", amount=Money.of("3100.00"), occurred_on=date(2026, 6, 19)),
        TransactionClueRecord(tx_id="TX-B2", supplier="供应商戊", amount=Money.of("3200.00"), occurred_on=date(2026, 6, 20)),
        TransactionClueRecord(tx_id="TX-B3", supplier="供应商戊", amount=Money.of("3300.00"), occurred_on=date(2026, 6, 21)),
        TransactionClueRecord(tx_id="TX-B4", supplier="供应商戊", amount=Money.of("3400.00"), occurred_on=date(2026, 6, 22)),
        # PC06: 供应商己休眠 240 天后大额重启 80,000 → high dormant_supplier_reactivation
        TransactionClueRecord(tx_id="TX-D1", supplier="供应商己", amount=Money.of("5000.00"), occurred_on=date(2025, 10, 1)),
        TransactionClueRecord(tx_id="TX-D2", supplier="供应商己", amount=Money.of("80000.00"), occurred_on=date(2026, 6, 20)),
    ]

    snap = detect_price_and_tx_clues(
        company="线索测试公司",
        as_of=date(2026, 6, 24),
        historical_prices=hist_p,
        candidate_prices=cand_p,
        historical_transactions=txs,
        approval_threshold_cny=Decimal("2000.00"),
    )
    assert snap.read_only is True and snap.advisory_only is True
    assert all(f.requires_human_review is True and f.auto_blocks_payment is False for f in snap.findings)

    kinds = {f.kind for f in snap.findings}
    assert kinds == {
        "price_spike",
        "price_drop_suspicious",
        "cross_supplier_premium",
        "round_amount_structuring",
        "burst_frequency",
        "dormant_supplier_reactivation",
    }
    # 新 SKU 绝不误报
    assert not any(f.sku == "SKU-NEW" for f in snap.findings)
    assert snap.high_count >= 4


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


def test_pc07_pc08_http_guest_403_ledger_integration_and_isolation(company_http):
    """PC07-PC08: HTTP 访客 403、自动合并本企业付款账本检出休眠重启、多企业严格隔离。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("analytics/price-clues", {}))[0] == 403

    a = make_client("线索企业甲")
    b = make_client("线索企业乙")

    # 企业甲在账本中有一条 2025-10-01 的历史付款
    csv_text = f"{ledger.HEADER}\nC-OLD,R-OLD,I-OLD,休眠供货商,2025-10-01,已付,4000.00"
    a("ledger", {"version": 0, "as_of": "2026-06-24", "csv_text": csv_text, "complete": True})

    # 2026-06-24 候选交易 60,000 → 自动合并账本历史并命中休眠重启线索
    res_a = a("analytics/price-clues", {
        "as_of": "2026-06-24",
        "include_enterprise_ledger": True,
        "candidate_transactions": [
            {"tx_id": "CAND-1", "supplier": "休眠供货商", "amount": "60000.00", "occurred_on": "2026-06-24"},
        ],
    })
    assert res_a["advisory_only"] is True
    assert any(f["kind"] == "dormant_supplier_reactivation" for f in res_a["findings"])

    # 企业乙完全隔离，不含企业甲账本历史故不命中休眠重启
    res_b = b("analytics/price-clues", {
        "as_of": "2026-06-24",
        "include_enterprise_ledger": True,
        "candidate_transactions": [
            {"tx_id": "CAND-1", "supplier": "休眠供货商", "amount": "60000.00", "occurred_on": "2026-06-24"},
        ],
    })
    assert res_b["findings"] == []
