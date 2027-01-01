"""Enterprise read-only projections. No draft, approval or payment state is changed."""
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from ..contracts import Money, PaymentTerm
from ..contracts.documents import LineItem, PriorFulfillment, ReceiptLine
from ..match.engine import default_config
from ..match.line_match import analyze_lines
from ..match.schedule import evaluate_monthly_term
from .workspace import WorkspaceError

Ref = Annotated[str, Field(min_length=1, max_length=64)]
Amount = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]
Quantity = Annotated[str, Field(pattern=r"^[0-9]{1,8}(?:\.[0-9]{1,4})?$")]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class _Line(_Input):
    line_id: Ref | None = None
    po_line_id: Ref | None = None
    sku: Ref | None = None
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    description: str = Field(default="", max_length=200)


class _PurchaseLine(_Line):
    quantity: Quantity
    unit_price: Amount

    def line(self, index):
        return LineItem(**self.model_dump(exclude={"unit_price"}), line_no=index, unit_price=Money.of(self.unit_price))


class _ReceiptLine(_Line):
    qty_ordered: Quantity
    qty_received: Quantity
    qty_rejected: Quantity = "0"
    qty_returned: Quantity = "0"


class _Consumed(_Input):
    receipt_line_key: str = Field(min_length=1, max_length=128)
    po_line_key: Ref | None = None
    quantity: Quantity
    request_no: Ref


# Narrow input views for the shared matcher. These are not confirmed five-document bundles.
class _Order(NamedTuple):
    po_no: str
    line_items: tuple[LineItem, ...]


class _Invoice(NamedTuple):
    invoice_no: str
    line_items: tuple[LineItem, ...]


class _Receipt(NamedTuple):
    gr_no: str
    lines: tuple[ReceiptLine, ...]

    @property
    def total_accepted(self):
        return sum((line.qty_accepted for line in self.lines), Decimal("0"))


class LineReview(_Input):
    po_no: Ref
    gr_no: Ref
    invoice_no: Ref
    request_no: Ref
    orders: tuple[_PurchaseLine, ...] = Field(min_length=1, max_length=100)
    receipts: tuple[_ReceiptLine, ...] = Field(max_length=100)
    invoices: tuple[_PurchaseLine, ...] = Field(max_length=100)
    prior: tuple[_Consumed, ...] = Field(default=(), max_length=100)
    partial: StrictBool = False

    @property
    def purchase_order(self):
        return _Order(self.po_no, tuple(row.line(i) for i, row in enumerate(self.orders, 1)))

    @property
    def invoice(self):
        return _Invoice(self.invoice_no, tuple(row.line(i) for i, row in enumerate(self.invoices, 1)))

    def all_goods_receipts(self):
        lines = tuple(ReceiptLine(**row.model_dump(), line_no=i) for i, row in enumerate(self.receipts, 1))
        return (_Receipt(self.gr_no, lines),) if lines else ()

    @property
    def allow_partial_fulfillment(self):
        return self.partial

    @property
    def prior_fulfillments(self):
        return tuple(PriorFulfillment(**row.model_dump()) for row in self.prior)

    @property
    def payment_request(self):
        return self

    def review(self):
        if not self.partial and (not self.receipts or not self.invoices):
            raise WorkspaceError("整单核对需要收货和发票明细", 400)
        try:
            result = analyze_lines(self, default_config())
        except ValueError as exc:
            raise WorkspaceError("请核对行数量、单价、拒收与退货数量", 400) from exc
        return dict(mapping_status=result.mapping_status, mapping_reason=result.mapping_reason,
                    expected_partial_amount=format(result.expected_partial_amount, ".2f")
                    if result.expected_partial_amount is not None and not result.findings else None,
                    findings=[dict(field=f.field_path, message=f.message, disposition=f.disposition.value,
                                   expected=f.expected, actual=f.actual) for f in result.findings])


def schedule_view(plan):
    return dict(reliable=plan.reliable and not plan.over_contract, reason=plan.reason,
                total_planned=format(plan.total_planned, ".2f"), total_effective=format(plan.total_effective, ".2f"),
                due_amount=format(plan.due_amount, ".2f"), rows=[row.to_dict() for row in plan.installments])


class MonthlyReview(_Input):
    total: Amount
    planned: Amount
    cap: Amount | None = None
    per_cap: Amount | None = None
    start: date | None = None
    end: date | None = None
    count: int | None = Field(default=None, ge=1, le=600, strict=True)
    days: int = Field(default=0, ge=0, le=3650, strict=True)
    tail: Literal["first", "last"] = "last"
    as_of: date

    @model_validator(mode="after")
    def valid(self):
        if Decimal(self.total) <= 0 or Decimal(self.planned) <= 0:
            raise ValueError("合同及计划金额须大于零")
        if self.start and self.end and self.start > self.end:
            raise ValueError("结束日早于起始日")
        return self

    def review(self):
        if Decimal(self.planned) > Decimal(self.total):
            return dict(reliable=False, reason="计划金额超过合同总额，请核实条款", rows=[], due_amount=None)
        try:
            term = PaymentTerm(seq=1, ratio=Decimal("1"), trigger="monthly", planned_amount=Money.of(self.planned),
                               monthly_start=self.start, monthly_end=self.end, installment_count=self.count,
                               days_after_trigger=self.days, tail_allocation=self.tail,
                               cap_amount=Money.of(self.cap) if self.cap else None,
                               per_period_cap=Money.of(self.per_cap) if self.per_cap else None)
            return schedule_view(evaluate_monthly_term(term, Decimal(self.total), self.as_of))
        except (ValueError, OverflowError) as exc:
            raise WorkspaceError("请核对月付条款日期、期数和金额", 400) from exc
