"""V4.1 只读企业分析服务（预算执行偏差分析 SG-19 & 历史价格与异常交易线索 SG-20）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from ..contracts.analytics import HistoricalPriceRecord, TransactionClueRecord
from ..contracts.money import Money
from ..match.budget_variance import build_budget_variance
from ..match.price_clues import detect_price_and_tx_clues
from . import budgets as budget_app, ledger as ledger_app
from .cashflow import _parse_pos_money
from .workspace import WorkspaceError


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("企业预算偏差与异常交易分析仅限已登录企业", 403)


def get_budget_variance_view(
    space,
    *,
    as_of: date | None = None,
    department: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """只读返回企业/部门/项目预算执行偏差与分级预警快照。"""
    _company(space)
    day = as_of or date.today()
    book = budget_app.read(space)
    snap = build_budget_variance(
        book,
        company=space.company,
        as_of=day,
        department=department,
        project=project,
    )
    return snap.model_dump(mode="json")


def analyze_price_and_tx_clues(space, body) -> dict[str, Any]:
    """只读检测供应商历史价格波动与异常交易线索（自动合并本企业账本历史，绝不改写账本）。"""
    _company(space)
    day = body.as_of or date.today()
    thr = _parse_pos_money(body.approval_threshold_cny, "CNY", "审批线").amount

    hist_prices = [
        HistoricalPriceRecord(
            record_id=p.record_id,
            supplier=p.supplier,
            sku=p.sku,
            item_name=p.item_name,
            unit_price=_parse_pos_money(p.unit_price, p.currency, f"历史价格 {p.record_id}"),
            quantity=Decimal(p.quantity),
            contract_no=p.contract_no,
            invoice_no=p.invoice_no,
            recorded_on=p.recorded_on,
        )
        for p in body.historical_prices
    ]
    cand_prices = [
        HistoricalPriceRecord(
            record_id=p.record_id,
            supplier=p.supplier,
            sku=p.sku,
            item_name=p.item_name,
            unit_price=_parse_pos_money(p.unit_price, p.currency, f"待核价格 {p.record_id}"),
            quantity=Decimal(p.quantity),
            contract_no=p.contract_no,
            invoice_no=p.invoice_no,
            recorded_on=p.recorded_on,
        )
        for p in body.candidate_prices
    ]
    hist_txs = [
        TransactionClueRecord(
            tx_id=t.tx_id,
            supplier=t.supplier,
            amount=_parse_pos_money(t.amount, t.currency, f"历史交易 {t.tx_id}"),
            occurred_on=t.occurred_on,
            contract_no=t.contract_no,
            request_no=t.request_no,
        )
        for t in body.historical_transactions
    ]
    # 可选合并企业已保存付款账本历史（只读）
    if body.include_enterprise_ledger:
        _, _, history = ledger_app.read(space, as_of=day)
        if history is not None:
            for idx, rec in enumerate(history.records, start=1):
                if rec.amount.amount <= Decimal("0.00"):
                    continue
                hist_txs.append(
                    TransactionClueRecord(
                        tx_id=f"LEDGER-{rec.request_no or idx}",
                        supplier=rec.supplier or "未填供应商",
                        amount=rec.amount,
                        occurred_on=rec.paid_on,
                        contract_no=rec.contract_no,
                        request_no=rec.request_no,
                    )
                )

    cand_txs = [
        TransactionClueRecord(
            tx_id=t.tx_id,
            supplier=t.supplier,
            amount=_parse_pos_money(t.amount, t.currency, f"待核交易 {t.tx_id}"),
            occurred_on=t.occurred_on,
            contract_no=t.contract_no,
            request_no=t.request_no,
        )
        for t in body.candidate_transactions
    ]

    snap = detect_price_and_tx_clues(
        company=space.company,
        as_of=day,
        historical_prices=hist_prices,
        candidate_prices=cand_prices,
        historical_transactions=hist_txs,
        candidate_transactions=cand_txs,
        approval_threshold_cny=thr,
    )
    return snap.model_dump(mode="json")


__all__ = ["analyze_price_and_tx_clues", "get_budget_variance_view"]
