"""SG-72：13 周滚动现金预测冻结快照与历史回测（晚到信息绝不进入早期预测、三情景分离、无后验仅报情景差额、不覆盖旧预测）。"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from payment_story import story
from spendguard.app import cashflow, http_models as schema, receivables, reconciliation, treasury, treasury_v52
from spendguard.app.workspace import Database, WorkspaceError

D01 = date(2026, 6, 1)
D05 = date(2026, 6, 5)
D10 = date(2026, 6, 10)
D15 = date(2026, 6, 15)


@pytest.fixture
def env():
    db = Database()
    try:
        users = story(db)
        yield db, users
    finally:
        db.close()


def test_13_week_forecast_freezes_information_and_backtests_with_and_without_posterior(env) -> None:
    """验收核心：早日冻结的 13 周预测不受晚到单据/流水影响；区分 confirmed/expected/stress；无后验仅报情景差额，有后验算误差/漏报/误报。"""
    db, users = env
    op, cash, auditor = users[1], users[4], users[5]

    # 1. D01 基础状态：账户余额 10000.00；应收 8000.00（其中争议 2000.00 -> 无争议净应收 6000.00，第 2 周到期）；应付 12000.00（第 1 周到期）
    treasury.register_account(
        cash,
        schema.TreasuryAccountRequest(
            version=0, account_label="工行基本户", bank_name="合成工行", masked_no="6222****0001",
            currency="CNY", account_kind="basic", operator="cashier", reference="ACCT-72",
        ),
    )
    cashflow.set_opening_balance(
        cash,
        schema.OpeningBalanceRequest(
            version=0, account_label="工行基本户", as_of=D01, balance_amount="10000.00",
            balance_timing="start_of_day", operator="cashier", reference="OB-72",
        ),
    )
    reconciliation.import_open_items(
        op,
        schema.OpenItemImportRequest(
            batch_id="OI-72-EARLY",
            items=[
                schema.OpenItemInput(
                    counterparty="供应商甲", direction="payable", source_type="payment_request",
                    source_ref="AP-WK1", original_amount="12000.00", issued_on=D01, due_on=D01 + timedelta(days=2),
                ),
                schema.OpenItemInput(
                    counterparty="客户乙", direction="receivable", source_type="invoice",
                    source_ref="AR-WK2", original_amount="8000.00", issued_on=D01, due_on=D01 + timedelta(days=9),
                ),
            ],
        ),
    )
    ar_item = next(it for it in reconciliation.read_open_items(cash).items if it.source_ref == "AR-WK2")
    receivables.record_dispute(
        op,
        schema.DisputeTicketRequest(
            version=0, open_item_id=ar_item.item_id, disputed_amount="2000.00",
            reason="质量核实争议", evidence_ref="EV-72", owner_person="op",
            deadline_on=D10, recorded_on=D01, reference="DISP-72",
        ),
    )

    # 2. 在 D01 冻结保存 v1 13 周预测
    f1_res = treasury_v52.create_weekly_forecast(
        cash,
        treasury_v52.WeeklyForecastCreateRequest(
            version=0, forecast_as_of=D01, horizon_weeks=13, reference="WF-V1", note="月初冻结快照",
            idempotency_key="idem-wf-v1",
        ),
    )
    assert f1_res["version"] == 1
    assert f1_res["duplicate"] is False
    f1 = f1_res["forecast"]
    assert f1["production_accuracy_promised"] is False
    assert len(f1["scenarios"]["confirmed"]["weeks"]) == 13
    assert f1["opening_balance_cny"] == "10000.00"
    assert f1["frozen_disputed_ar_cny"] == "2000.00"
    # Week 1: 10000 - 12000 = -2000 (confirmed & expected 均出现缺口 2000)
    assert f1["scenarios"]["confirmed"]["weeks"][0]["ending_balance"] == "-2000.00"
    assert f1["scenarios"]["expected"]["weeks"][0]["ending_balance"] == "-2000.00"
    # Week 2: expected 计入无争议应收 6000 -> -2000 + 6000 = +4000；confirmed 不计入未确认应收 -> 仍 -2000
    assert f1["scenarios"]["expected"]["weeks"][1]["ending_balance"] == "4000.00"
    assert f1["scenarios"]["confirmed"]["weeks"][1]["ending_balance"] == "-2000.00"

    # 3. 模拟晚到信息：D05 新导入一笔大额应付 50000.00 和一笔银行支出 3000.00
    reconciliation.import_open_items(
        op,
        schema.OpenItemImportRequest(
            batch_id="OI-72-LATE",
            items=[
                schema.OpenItemInput(
                    counterparty="晚到供应商", direction="payable", source_type="payment_request",
                    source_ref="AP-LATE", original_amount="50000.00", issued_on=D05, due_on=D10,
                ),
            ],
        ),
    )
    reconciliation.import_bank_entries(
        cash,
        schema.BankEntryImportRequest(
            batch_id="BK-72-LATE",
            entries=[
                schema.BankEntryInput(
                    account_label="工行基本户", bank_txn_id="TX-LATE-1", direction="outflow",
                    booked_on=D05, amount="3000.00", counterparty="临时扣款",
                ),
            ],
        ),
    )

    # 3a. 历史已冻结 v1 预测原样读取，绝对不被当前晚到状态覆盖
    reloaded_v1 = treasury_v52.list_weekly_forecasts(auditor, version=1)["forecast"]
    assert reloaded_v1 == f1

    # 3b. 即使现在回溯以 forecast_as_of=D01 再生成 v2，晚到信息（issued_on=D05 / booked_on=D05）仍绝不渗入 D01 预测！
    f2_back = treasury_v52.create_weekly_forecast(
        cash,
        treasury_v52.WeeklyForecastCreateRequest(
            version=1, forecast_as_of=D01, horizon_weeks=13, reference="WF-V2-REPLAY",
        ),
    )["forecast"]
    assert f2_back["opening_balance_cny"] == "10000.00"
    assert f2_back["scenarios"]["expected"]["weeks"][1]["ending_balance"] == "4000.00"
    assert "AP-LATE" not in f2_back["scenarios"]["expected"]["weeks"][1]["item_refs"]

    # 3c. 以 D05 生成 v3 预测，才反映 D05 当日可知的 3000 扣款（期初 7000）与 AP-LATE 50000
    f3 = treasury_v52.create_weekly_forecast(
        cash,
        treasury_v52.WeeklyForecastCreateRequest(
            version=2, forecast_as_of=D05, horizon_weeks=13, reference="WF-V3-D05",
        ),
    )["forecast"]
    assert f3["opening_balance_cny"] == "7000.00"
    assert "AP-LATE" in f3["scenarios"]["expected"]["weeks"][0]["item_refs"]

    # 4. 无后验样本回测：仅报告三情景差额，不输出虚假准确率
    bt_empty = treasury_v52.backtest_weekly_forecast_view(
        auditor,
        treasury_v52.WeeklyForecastBacktestRequest(forecast_version=1, scenario="expected"),
    )
    assert bt_empty["has_posterior_samples"] is False
    assert bt_empty["production_accuracy_promised"] is False
    assert bt_empty["weekly_backtest"] == []
    assert len(bt_empty["scenario_spreads"]) == 13
    assert bt_empty["scenario_spreads"][1]["expected_minus_confirmed"] == "6000.00"

    # 5. 有已知合成后验序列回测：
    # v1 expected: Week 1 pred=-2000.00, Week 2 pred=+4000.00, Week 3 pred=+4000.00
    # 合成实际：Week 1 actual=+500.00 (缺口误报 false_alarm=1, err=2500.00)
    #           Week 2 actual=-1000.00 (缺口漏报 missed=1, err=5000.00)
    #           Week 3 actual=+4500.00 (无漏无误, err=500.00)
    bt_real = treasury_v52.backtest_weekly_forecast_view(
        auditor,
        treasury_v52.WeeklyForecastBacktestRequest(
            forecast_version=1,
            scenario="expected",
            actual_weekly_endings={"1": "500.00", "2": "-1000.00", "3": "4500.00"},
        ),
    )
    assert bt_real["has_posterior_samples"] is True
    assert bt_real["production_accuracy_promised"] is False
    assert bt_real["evaluated_weeks"] == 3
    assert bt_real["gap_false_alarm_count"] == 1
    assert bt_real["gap_missed_count"] == 1
    assert bt_real["max_abs_balance_error"] == "5000.00"
    assert bt_real["mean_abs_balance_error"] == "2666.67"

    # 原有 7 日预测接口保持完全兼容
    legacy_7d = cashflow.get_forecast_view(auditor, as_of=D01, horizon_days=7)
    assert legacy_7d["horizon_days"] == 7

    # 跨企业隔离与越权拦截
    with pytest.raises(WorkspaceError) as e_role:
        treasury_v52.create_weekly_forecast(
            op,
            treasury_v52.WeeklyForecastCreateRequest(version=3, forecast_as_of=D01, reference="WF-NO"),
        )
    assert e_role.value.status == 403

    other = story(db)
    assert treasury_v52.list_weekly_forecasts(other[5])["version"] == 0
