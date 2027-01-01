"""业务规则的执行范围。命中与资料齐备程度分别记录。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from ..contracts import DocumentSet, History, PaymentTrigger
from .anomaly import AnomalyCode as Code, EXCEPTION_CODES, spec
from .schedule import is_reliable_monthly_term
from .split import SplitWindow, split_window

if TYPE_CHECKING:
    from .engine import MatchConfig

Status = Literal["checked", "partial", "needs_data", "not_applicable", "not_run"]
LABELS = {
    "checked": "已检查", "partial": "部分检查", "needs_data": "待补资料",
    "not_applicable": "不适用", "not_run": "未检查",
}


class RuleCheck(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    title: str
    status: Status
    reason: str
    hit: bool = False

    @property
    def label(self) -> str:
        return LABELS[self.status]

    def row(self) -> dict:
        return {**self.model_dump(), "label": self.label}


def unexecuted() -> tuple[RuleCheck, ...]:
    return tuple(
        RuleCheck(code=c.value, title=spec(c).title, status="not_run", reason="单据组装失败")
        for c in sorted(EXCEPTION_CODES, key=lambda c: spec(c).priority)
    )


def limited(checks: tuple[RuleCheck, ...]) -> bool:
    return any(c.status not in ("checked", "not_applicable") for c in checks)


def scope(code: Code, ds: DocumentSet, hist: History, cfg: MatchConfig,
          ledger_ok: bool, *, split: SplitWindow | None = None) -> tuple[Status, str]:
    contract, request = ds.contract, ds.payment_request
    if code == Code.TAX_RATE_MISMATCH and contract.tax_rate is None:
        return "needs_data", "合同未提供税率"
    if code == Code.PAYEE_MISMATCH and (not contract.payee_account or not request.payee_account):
        return "needs_data", "合同或付款申请缺少收款账户"
    if code == Code.MISSING_ACCEPTANCE and not contract.requires_acceptance:
        return "not_applicable", "合同不要求验收"
    receipts = ds.all_goods_receipts()
    if code == Code.TIME_ORDER_VIOLATION and not receipts and contract.requires_acceptance:
        return "partial", "已核对现有单据日期，缺收货日期"
    if code == Code.QTY_MISMATCH:
        if not receipts and ds.allow_partial_fulfillment:
            return "partial", "分批履约缺少本批收货明细，须人工核对可付数量"
        if not receipts:
            if not contract.requires_acceptance:
                return "not_applicable", "合同不要求验收且无收货单"
            return "needs_data", "缺少收货单，无法比对数量"
        if not sum(item.quantity for item in ds.invoice.line_items):
            return "partial", "仅核对订单与实收，缺少有效开票数量"
    if code in (Code.CUMULATIVE_OVER_CONTRACT, Code.PAYMENT_TERM_VIOLATION) and not ledger_ok:
        return "needs_data", "合同账本记录冲突" if hist.available else "历史账本未接入"
    if code == Code.PAYMENT_TERM_VIOLATION:
        if not contract.payment_terms:
            return "partial", "缺少付款条件，到期额度按零计算"
        if any((t.trigger == PaymentTrigger.MONTHLY and not is_reliable_monthly_term(t)) or
               (t.trigger == PaymentTrigger.FIXED_DATE and t.anchor_date is None)
               for t in contract.payment_terms):
            return "partial", "月付或缺少锚点日期的条款未计入到期额度"
    if code == Code.DUPLICATE_PAYMENT and not ledger_ok:
        return "partial", "已查本次申请，" + ("历史记录冲突" if hist.available else "历史账本未接入")
    if code == Code.SPLIT_PAYMENT:
        if request.requested_amount.amount >= cfg.split_approval_line:
            return "not_applicable", "本次申请已达到审批线"
        if not hist.available and not hist.records:
            return "needs_data", "历史账本未接入"
        issues = list((split or split_window(ds, hist, cfg)).issues)
        if not hist.available:
            issues.append("仅核对现有记录，历史账本未接入")
        elif not ledger_ok:
            issues.append("本合同账本记录冲突")
        if issues:
            return "partial", "，".join(issues)
    return "checked", ""
