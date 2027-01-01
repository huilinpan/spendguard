"""SG-71：外币原值、估值与敞口（100 USD 7.10->7.20=+10.00 原值不变、缺汇率、同日多版、负余额、舍入差、JPY 精度与权限隔离）。"""
from __future__ import annotations

from datetime import date

import pytest

from payment_story import story
from spendguard.app import fx, http_models as schema, treasury_v52
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.contracts.fx import FxRateBook
from spendguard.contracts.money import CurrencyScopeError, Money, require_cny
from spendguard.match.treasury_v52 import valuate_fx_exposures

D01 = date(2026, 6, 1)
D15 = date(2026, 6, 15)
D30 = date(2026, 6, 30)


@pytest.fixture
def env():
    db = Database()
    try:
        users = story(db)
        yield db, users
    finally:
        db.close()


def _add_rate(cash, ver: int, cur: str, rate: str, day: date, ver_tag: str, ref: str) -> dict:
    return fx.record_rate(
        cash,
        schema.FxRateRequest(
            version=ver,
            base_currency=cur,
            rate=rate,
            rate_date=day,
            source="SYNTH-CFETS",
            source_version=ver_tag,
            operator="cashier",
            reference=ref,
        ),
    )


def test_usd_100_valuation_710_to_720_preserves_original_and_partial_settlement(env) -> None:
    """验收核心：100.00 USD 确认 7.10->710.00，期末 7.20->720.00，估值变动 +10.00 且确认日原值绝不被改写；区分结算日已实现损益。"""
    _, users = env
    op, cash, auditor = users[1], users[4], users[5]

    _add_rate(cash, 0, "USD", "7.100000", D01, "v1", "FX-D01")
    _add_rate(cash, 1, "USD", "7.250000", D15, "v1", "FX-D15")
    _add_rate(cash, 2, "USD", "7.200000", D30, "v1", "FX-D30")

    # 1. D01 确认 100.00 USD 应收敞口（按 7.100000 -> 710.00 CNY）
    rec = treasury_v52.recognize_fx_exposure(
        cash,
        treasury_v52.FxExposureRecognizeRequest(
            version=0,
            exposure_id="EXP-USD-1",
            direction="receivable",
            source_ref="INV-USD-001",
            counterparty="合成海外买方",
            currency="USD",
            foreign_amount="100.00",
            recognized_on=D01,
            reference="REF-REC-1",
            idempotency_key="idem-rec-1",
        ),
    )
    assert rec["auto_fx_settlement_triggered"] is False
    assert rec["auto_posted_to_gl"] is False
    assert rec["event"]["cny_amount"] == "710.00"

    # 期末 D30（未结算情形）估值：100.00 * 7.20 = 720.00，未实现估值变动 +10.00，原值仍 710.00
    v_open = treasury_v52.get_fx_exposures(auditor, as_of=D30)
    assert v_open["original_value_preserved"] is True
    assert v_open["auto_fx_settlement_triggered"] is False
    assert v_open["auto_posted_to_gl"] is False
    row = v_open["exposures"][0]
    assert row["original_foreign"] == "100.00"
    assert row["remaining_foreign"] == "100.00"
    assert row["original_cny_book_value"] == "710.00"
    assert row["valuation_cny"] == "720.00"
    assert row["unrealized_valuation_change_cny"] == "10.00"
    assert row["valuation_rate"] == "7.200000"
    assert row["valuation_rate_source"] == "SYNTH-CFETS"

    # 2. D15 部分结算 40.00 USD（按 7.25 -> 290.00，原账面 40*7.10=284.00，已实现汇兑 +6.00）
    settle = treasury_v52.settle_fx_exposure(
        cash,
        treasury_v52.FxExposureSettleRequest(
            version=1,
            exposure_id="EXP-USD-1",
            settled_foreign_amount="40.00",
            settled_on=D15,
            reference="REF-SET-1",
        ),
    )
    assert settle["event"]["cny_amount"] == "290.00"
    assert settle["event"]["realized_fx_diff_cny"] == "6.00"

    # 3. 结算后再看期末 D30：原确认值仍 100.00 USD / 710.00 CNY；剩余 60.00 USD 账面 426.00 CNY，期末估值 432.00 CNY，未实现 +6.00，已实现 +6.00
    v_after = treasury_v52.get_fx_exposures(auditor, as_of=D30)
    row2 = v_after["exposures"][0]
    assert row2["original_foreign"] == "100.00"
    assert row2["original_cny_book_value"] == "710.00"
    assert row2["remaining_foreign"] == "60.00"
    assert row2["remaining_cny_book_value"] == "426.00"
    assert row2["valuation_cny"] == "432.00"
    assert row2["unrealized_valuation_change_cny"] == "6.00"
    assert row2["realized_fx_diff_cny"] == "6.00"

    # 确认日 D01 历史回放不受 D15 结算与 D30 汇率影响
    v_d01 = treasury_v52.get_fx_exposures(auditor, as_of=D01)
    assert v_d01["exposures"][0]["remaining_foreign"] == "100.00"
    assert v_d01["exposures"][0]["valuation_cny"] == "710.00"
    assert v_d01["exposures"][0]["unrealized_valuation_change_cny"] == "0.00"

    # 越权经办不能登记外币敞口 (403)
    with pytest.raises(WorkspaceError) as e_role:
        treasury_v52.recognize_fx_exposure(
            op,
            treasury_v52.FxExposureRecognizeRequest(
                version=2, exposure_id="EXP-NO", direction="payable", source_ref="S",
                counterparty="C", currency="USD", foreign_amount="10.00", recognized_on=D01, reference="R-NO",
            ),
        )
    assert e_role.value.status == 403

    # 历史仅支持人民币的原有 require_cny 校验未被削弱
    with pytest.raises(CurrencyScopeError):
        require_cny("USD")
    assert Money.of("10.00").currency == "CNY"


def test_missing_rate_same_day_versions_negative_balance_rounding_and_jpy_minor_units(env) -> None:
    """覆盖缺汇率拦截、同日多版本汇率指定、负余额敞口、多笔舍入差、JPY 0 位小数约束与跨企业隔离。"""
    db, users = env
    cash, auditor = users[4], users[5]

    # 1. 缺汇率拦截（无 EUR 汇率时确认返回 409，绝不静默默认 1.0）
    with pytest.raises(WorkspaceError) as e_miss:
        treasury_v52.recognize_fx_exposure(
            cash,
            treasury_v52.FxExposureRecognizeRequest(
                version=0, exposure_id="EXP-EUR-MISS", direction="payable", source_ref="PO-EUR",
                counterparty="欧洲供应商", currency="EUR", foreign_amount="50.00", recognized_on=D01, reference="R-MISS",
            ),
        )
    assert e_miss.value.status == 409

    # 2. 同日多版本 USD 汇率（v1=7.100000，v2=7.200000）+ 非整齐汇率触发舍入差（33.33 * 3 @ 7.123456）
    r1 = _add_rate(cash, 0, "USD", "7.100000", D01, "am-v1", "FX-AM")
    r2 = _add_rate(cash, 1, "USD", "7.200000", D01, "pm-v2", "FX-PM")
    _add_rate(cash, 2, "USD", "7.123456", D30, "eom-v1", "FX-EOM")
    _add_rate(cash, 3, "JPY", "0.047500", D01, "v1", "FX-JPY")

    # 3. JPY 最小单位为 0 位小数：100.5 JPY 被拒 (400)，10000 JPY 成功
    with pytest.raises(WorkspaceError) as e_jpy:
        treasury_v52.recognize_fx_exposure(
            cash,
            treasury_v52.FxExposureRecognizeRequest(
                version=0, exposure_id="EXP-JPY-BAD", direction="payable", source_ref="PO-JPY",
                counterparty="日本供应商", currency="JPY", foreign_amount="100.5", recognized_on=D01, reference="R-JPY-B",
            ),
        )
    assert e_jpy.value.status == 400

    # 4. 登记 JPY 整数敞口、负余额 USD 透支敞口、以及 3 笔 33.33 USD 检验逐笔舍入 vs 合计舍入差
    treasury_v52.recognize_fx_exposure(
        cash,
        treasury_v52.FxExposureRecognizeRequest(
            version=0, exposure_id="EXP-JPY-1", direction="payable", source_ref="PO-JPY-1",
            counterparty="日本供应商", currency="JPY", foreign_amount="10000", recognized_on=D01, reference="R-JPY-1",
        ),
    )
    treasury_v52.recognize_fx_exposure(
        cash,
        treasury_v52.FxExposureRecognizeRequest(
            version=1, exposure_id="EXP-USD-NEG", direction="cash_holding", source_ref="OD-USD",
            counterparty="合成外币透支户", currency="USD", foreign_amount="-100.00",
            recognized_on=D01, pin_rate_id=r1["rate"]["rate_id"], reference="R-NEG",
        ),
    )
    for idx in range(3):
        treasury_v52.recognize_fx_exposure(
            cash,
            treasury_v52.FxExposureRecognizeRequest(
                version=2 + idx, exposure_id=f"EXP-RND-{idx}", direction="receivable", source_ref=f"RND-{idx}",
                counterparty="舍入测试方", currency="USD", foreign_amount="33.33",
                recognized_on=D01, pin_rate_id=r2["rate"]["rate_id"], reference=f"R-RND-{idx}",
            ),
        )

    # D01 估值验证同日多版本计数 == 2，且可按 pin_rate_ids 固定选择 am-v1
    v_d01_latest = treasury_v52.get_fx_exposures(auditor, as_of=D01)
    neg_row = next(e for e in v_d01_latest["exposures"] if e["exposure_id"] == "EXP-USD-NEG")
    assert neg_row["same_day_rate_versions"] == 2
    assert neg_row["valuation_rate"] == "7.200000"
    assert neg_row["original_cny_book_value"] == "-710.00"
    assert neg_row["valuation_cny"] == "-720.00"
    assert neg_row["unrealized_valuation_change_cny"] == "-10.00"

    v_d01_pinned = treasury_v52.get_fx_exposures(auditor, as_of=D01, pin_rate_ids={"USD": r1["rate"]["rate_id"]})
    neg_pinned = next(e for e in v_d01_pinned["exposures"] if e["exposure_id"] == "EXP-USD-NEG")
    assert neg_pinned["valuation_rate"] == "7.100000"
    assert neg_pinned["unrealized_valuation_change_cny"] == "0.00"

    # D30 估值：3 * 33.33 * 7.123456 = 712.27436544，而单笔 33.33 * 7.123456 = 237.42478848 -> 237.42，3 笔合计 712.26；
    # 叠加 -100 * 7.123456 = -712.3456 -> -712.35 + JPY 475.00：精确合计与逐笔舍入合计出现可追溯舍入差
    v_d30 = treasury_v52.get_fx_exposures(auditor, as_of=D30)
    assert v_d30["consolidated_cny_available"] is True
    assert v_d30["totals_by_currency"]["JPY"] == "10000"
    assert v_d30["totals_by_currency"]["USD"] == "-0.01"
    assert v_d30["rounding_adjustment_cny"] != "0.00"

    # 缺估值汇率场景：有 EUR 敞口但在估值日无 EUR 汇率时，禁止汇总 CNY 并明示 missing_rate_currencies
    _add_rate(cash, 4, "EUR", "7.800000", D30, "v1", "FX-EUR")
    treasury_v52.recognize_fx_exposure(
        cash,
        treasury_v52.FxExposureRecognizeRequest(
            version=5, exposure_id="EXP-EUR-1", direction="receivable", source_ref="INV-EUR",
            counterparty="欧洲买方", currency="EUR", foreign_amount="50.00", recognized_on=D30, reference="R-EUR-1",
        ),
    )
    with db.transaction() as q:
        evs = treasury_v52._load_exposures(q, cash.owner)
    empty_rate_val = valuate_fx_exposures(
        company=cash.company, as_of=D30, events=evs, rate_book=FxRateBook(version=0, rates=()),
    )
    assert empty_rate_val["consolidated_cny_available"] is False
    assert set(empty_rate_val["missing_rate_currencies"]) == {"EUR", "JPY", "USD"}
    assert empty_rate_val["sum_of_rounded_valuation_cny"] is None

    # 跨企业隔离
    other = story(db)
    assert treasury_v52.get_fx_exposures(other[5], as_of=D30)["version"] == 0
