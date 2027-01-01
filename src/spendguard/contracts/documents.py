"""五类单据的数据契约。

设计原则（很重要，改动前先读）：
1. **不可变**：全部 `frozen=True`，改数据靠新建版本，杜绝就地篡改（AGENTS.md #8）。
2. **只描述结构，不裁决业务**：校验层只保证"结构合法 + 引用自洽"。
   金额不符、数量不符、税率不符等**业务异常不在这里报错**——它们由 `match/` 产出 Finding。
   否则你会分不清"数据坏了"和"业务不对"。
3. **金额一律 Money（Decimal）**，数量用 4 位小数的 Decimal。
4. 每份单据必须带 `source_hash`（sha256），保证可追溯、可复现。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import ClauseKind, DocType, PaymentTrigger
from .money import Currency, Money, q2

# ---------------------------------------------------------------- 基础类型

Qty = Annotated[Decimal, Field(max_digits=12, decimal_places=4)]
Ratio = Annotated[Decimal, Field(ge=0, le=1, max_digits=6, decimal_places=4)]
Rate = Annotated[Decimal, Field(ge=0, le=1, max_digits=6, decimal_places=4)]

_USCC = r"^[0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10}$"
_SHA256 = r"^[0-9a-f]{64}$"

_SUFFIX = re.compile(r"(股份有限公司|有限责任公司|有限公司|集团|公司)$")


def normalize_party_name(name: str) -> str:
    """主体名归一：全角转半角、去空白、去标点、去公司后缀、转小写。

    仅用于**比对**，不用于展示或写库。
    """
    s = unicodedata.normalize("NFKC", name).lower()
    s = re.sub(r"[\s（）()\[\]【】·.,，。\-—_]+", "", s)
    s = _SUFFIX.sub("", s)
    return s


def content_hash(payload: Mapping[str, Any]) -> str:
    """对一份单据的原始内容取 sha256，用于可复现与去重。"""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 通用组件


class Party(BaseModel):
    """交易主体。比对用 `normalized`，展示用 `name`。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    uscc: str | None = Field(default=None, pattern=_USCC)
    aliases: tuple[str, ...] = ()

    @property
    def normalized(self) -> str:
        return normalize_party_name(self.name)

    def same_as(self, other: "Party") -> bool:
        """主体同一性判定：统一社会信用代码优先，其次归一化名称与别名。"""
        if self.uscc and other.uscc:
            return self.uscc == other.uscc
        mine = {self.normalized, *(normalize_party_name(a) for a in self.aliases)}
        theirs = {other.normalized, *(normalize_party_name(a) for a in other.aliases)}
        return bool(mine & theirs)


class Clause(BaseModel):
    """合同条款。`page` 用于前端证据跳转。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    clause_no: str = Field(min_length=1, max_length=32)
    title: str = ""
    text: str = Field(min_length=1)
    page: int | None = Field(default=None, ge=1)
    kind: ClauseKind = ClauseKind.OTHER


class LineItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    line_no: int = Field(ge=1)
    line_id: str | None = Field(default=None, min_length=1, max_length=64)
    po_line_id: str | None = Field(default=None, min_length=1, max_length=64)
    description: str = ""
    sku: str | None = None
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    quantity: Qty = Field(gt=0)
    unit_price: Money
    tax_rate: Rate | None = None

    @property
    def subtotal(self) -> Money:
        return Money(amount=q2(self.unit_price.amount * self.quantity), currency=self.unit_price.currency)


class PaymentTerm(BaseModel):
    """付款条件：比例、计划额、上限、触发事件、月度锚点与触发后天数。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=1)
    ratio: Ratio
    trigger: PaymentTrigger
    days_after_trigger: int = Field(default=0, ge=0, le=3650)
    planned_amount: Money | None = Field(
        default=None,
        description="明确计划付款金额（与 cap_amount 上限分别表达）",
    )
    cap_amount: Money | None = None
    per_period_cap: Money | None = Field(
        default=None,
        description="按月履约时单期支付上限（与计划金额独立）",
    )
    anchor_date: date | None = Field(
        default=None,
        description="FIXED_DATE / MONTHLY 类条款的锚点日期（如首期基准日或租赁期满日）；无锚点则无法计入应付",
    )
    monthly_start: date | None = Field(default=None, description="月度履约起始锚点")
    monthly_end: date | None = Field(default=None, description="月度履约截止锚点")
    installment_count: int | None = Field(default=None, ge=1, le=600, description="分期期数")
    tail_allocation: Literal["last", "first"] = "last"

    @model_validator(mode="after")
    def _check_term(self) -> "PaymentTerm":
        monies = [m for m in (self.planned_amount, self.cap_amount, self.per_period_cap) if m is not None]
        for m in monies:
            if m.amount <= 0:
                raise ValueError(f"付款条件第 {self.seq} 项金额或上限须为正数")
        if len({m.currency for m in monies}) > 1:
            raise ValueError(f"付款条件第 {self.seq} 项计划金额与上限币种不一致")
        start = self.monthly_start or self.anchor_date
        if start is not None and self.monthly_end is not None and self.monthly_end < start:
            raise ValueError(f"付款条件第 {self.seq} 项月度截止日期早于起始锚点")
        return self


class PayeeAccount(BaseModel):
    """收款账户。比对用 account_no + 归一化户名，展示一律脱敏。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    bank_name: str = Field(min_length=1, max_length=100)
    account_no: str = Field(pattern=r"^\d{8,32}$")
    account_name: str = Field(min_length=1, max_length=200)

    @property
    def masked(self) -> str:
        tail = self.account_no[-4:]
        return "*" * max(0, len(self.account_no) - 4) + tail

    def same_as(self, other: "PayeeAccount") -> bool:
        return (
            self.account_no == other.account_no
            and normalize_party_name(self.account_name) == normalize_party_name(other.account_name)
        )


class ReceiptLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    line_no: int = Field(ge=1)
    line_id: str | None = Field(default=None, min_length=1, max_length=64)
    po_line_id: str | None = Field(default=None, min_length=1, max_length=64)
    description: str = ""
    sku: str | None = None
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    qty_ordered: Qty = Field(ge=0)
    qty_received: Qty = Field(ge=0)
    qty_rejected: Qty = Field(default=Decimal("0"), ge=0)
    qty_returned: Qty = Field(default=Decimal("0"), ge=0)
    note: str = ""

    @property
    def qty_accepted(self) -> Decimal:
        return self.qty_received - self.qty_rejected - self.qty_returned

    @model_validator(mode="after")
    def _rejected_not_exceed_received(self) -> "ReceiptLine":
        if self.qty_rejected + self.qty_returned > self.qty_received:
            raise ValueError(
                f"第 {self.line_no} 行拒收与退货合计 {self.qty_rejected + self.qty_returned} 大于实收 {self.qty_received}"
            )
        return self


class PriorFulfillment(BaseModel):
    """历史已消耗的收货行记录，防止分批履约时同一收货行被重复结算。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_line_key: str = Field(min_length=1, max_length=128)
    po_line_key: str | None = Field(default=None, min_length=1, max_length=128)
    quantity: Qty = Field(gt=0)
    request_no: str = Field(default="", max_length=64)
    invoice_no: str = Field(default="", max_length=64)


# ---------------------------------------------------------------- 单据基类


class DocBase(BaseModel):
    """所有单据的公共字段。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    doc_id: str = Field(min_length=1, max_length=64)
    source_hash: str = Field(pattern=_SHA256, description="原始文件 sha256")
    issued_on: date


# ---------------------------------------------------------------- 五类单据


class Contract(DocBase):
    doc_type: Literal[DocType.CONTRACT] = DocType.CONTRACT

    contract_no: str = Field(min_length=1, max_length=64)
    title: str = ""
    supplier: Party
    buyer: Party
    signed_on: date
    effective_from: date
    effective_to: date | None = None
    total_amount: Money
    tax_included: bool = True
    tax_rate: Rate | None = None
    payment_terms: tuple[PaymentTerm, ...] = ()
    requires_acceptance: bool = True
    payee_account: PayeeAccount | None = Field(
        default=None, description="合同约定的收款账户；付款账户与它不一致是重点风控项"
    )
    clauses: tuple[Clause, ...] = ()
    line_items: tuple[LineItem, ...] = ()

    @model_validator(mode="after")
    def _check_contract(self) -> "Contract":
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("合同失效日早于生效日")
        if self.signed_on > self.effective_from:
            raise ValueError("签署日晚于生效日，属于补签，需人工确认")
        if self.payment_terms:
            total = sum((t.ratio for t in self.payment_terms), Decimal("0"))
            if total > Decimal("1.0001"):
                raise ValueError(f"付款条件比例合计 {total} > 1")
            seqs = [t.seq for t in self.payment_terms]
            if len(set(seqs)) != len(seqs):
                raise ValueError("付款条件 seq 重复")
        nos = [c.clause_no for c in self.clauses]
        if len(set(nos)) != len(nos):
            raise ValueError("条款编号重复")
        return self

    def clause(self, clause_no: str) -> Clause | None:
        for c in self.clauses:
            if c.clause_no == clause_no:
                return c
        return None

    def clauses_of(self, kind: ClauseKind) -> tuple[Clause, ...]:
        return tuple(c for c in self.clauses if c.kind is kind)


class PurchaseOrder(DocBase):
    doc_type: Literal[DocType.PURCHASE_ORDER] = DocType.PURCHASE_ORDER

    po_no: str = Field(min_length=1, max_length=64)
    contract_no: str | None = None
    supplier: Party
    buyer: Party
    created_on: date
    approved_on: date | None = None
    line_items: tuple[LineItem, ...] = Field(min_length=1)
    total_amount: Money
    cost_center: str = ""
    requester: str = ""

    @model_validator(mode="after")
    def _check_po(self) -> "PurchaseOrder":
        lines = sum((li.subtotal.amount for li in self.line_items), Decimal("0"))
        if abs(lines - self.total_amount.amount) > Decimal("0.01"):
            raise ValueError(
                f"订单行合计 {lines} 与总额 {self.total_amount.amount} 相差超过 0.01"
            )
        if self.approved_on is not None and self.approved_on < self.created_on:
            raise ValueError("订单审批日早于创建日")
        return self


class GoodsReceipt(DocBase):
    doc_type: Literal[DocType.GOODS_RECEIPT] = DocType.GOODS_RECEIPT

    gr_no: str = Field(min_length=1, max_length=64)
    po_no: str = Field(min_length=1, max_length=64)
    contract_no: str | None = None
    received_on: date
    lines: tuple[ReceiptLine, ...] = Field(min_length=1)
    signed_by: str = ""

    @property
    def total_accepted(self) -> Decimal:
        return sum((ln.qty_accepted for ln in self.lines), Decimal("0"))


class Invoice(DocBase):
    doc_type: Literal[DocType.INVOICE] = DocType.INVOICE

    invoice_no: str = Field(min_length=1, max_length=64)
    invoice_code: str | None = None
    issued_on: date
    seller: Party
    buyer: Party
    amount_excl_tax: Money
    tax_amount: Money
    amount_incl_tax: Money
    tax_rate: Rate
    po_no: str | None = None
    contract_no: str | None = None
    line_items: tuple[LineItem, ...] = ()
    remark: str = ""

    @model_validator(mode="after")
    def _check_invoice(self) -> "Invoice":
        currency = self.amount_incl_tax.currency
        if self.amount_excl_tax.currency != currency or self.tax_amount.currency != currency:
            raise ValueError("发票三个金额字段币种不一致")
        diff = abs((self.amount_excl_tax + self.tax_amount).amount - self.amount_incl_tax.amount)
        if diff > Decimal("0.01"):
            raise ValueError(
                f"不含税 + 税额 = {self.amount_excl_tax.amount + self.tax_amount.amount}，"
                f"与价税合计 {self.amount_incl_tax.amount} 差 {diff} 超过 0.01"
            )
        expected_tax = q2(self.amount_excl_tax.amount * self.tax_rate)
        if abs(expected_tax - self.tax_amount.amount) > Decimal("0.02"):
            raise ValueError(
                f"按税率 {self.tax_rate} 计算的税额 {expected_tax} 与票面 {self.tax_amount.amount} 不符"
            )
        return self


class PaymentRequest(DocBase):
    doc_type: Literal[DocType.PAYMENT_REQUEST] = DocType.PAYMENT_REQUEST

    request_no: str = Field(min_length=1, max_length=64)
    kind: Literal["payment", "reimbursement"] = "payment"
    applicant: str = ""
    cost_center: str = ""
    submitted_on: date
    invoice_nos: tuple[str, ...] = ()
    po_no: str | None = None
    contract_no: str | None = None
    requested_amount: Money
    bank_account_tail: str | None = Field(default=None, pattern=r"^\d{4}$")
    payee_account: PayeeAccount | None = Field(
        default=None, description="本次实际要打款的账户；与合同约定不一致需拦截"
    )


# ---------------------------------------------------------------- 单据集


class DocumentSet(BaseModel):
    """一次审核的完整输入：合同 → 订单 → 收货 → 发票 → 付款申请。

    只校验**引用完整性**（外键能不能对上），不校验金额是否一致——
    金额不一致是业务异常，交给 `match/` 产出 Finding。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str = Field(min_length=1, max_length=64)
    as_of: date = Field(description="审核时点，晚于该日期的证据不可用")
    contract: Contract
    purchase_order: PurchaseOrder
    goods_receipt: GoodsReceipt | None = Field(
        default=None, description="服务类合同可能没有收货单；缺失本身由 match/ 判为 missing_acceptance"
    )
    goods_receipts: tuple[GoodsReceipt, ...] = Field(
        default=(), description="分批验收时的多张收货单；与 goods_receipt 兼容并存"
    )
    prior_fulfillments: tuple[PriorFulfillment, ...] = Field(
        default=(), description="历史已消耗的收货行，避免同一收货行被重复消耗"
    )
    allow_partial_fulfillment: bool = Field(
        default=False, description="是否按分批履约口径核对本批收货与开票"
    )
    invoice: Invoice
    payment_request: PaymentRequest

    def all_goods_receipts(self) -> tuple[GoodsReceipt, ...]:
        if self.goods_receipt is not None and self.goods_receipts:
            return (self.goods_receipt, *self.goods_receipts)
        if self.goods_receipt is not None:
            return (self.goods_receipt,)
        return self.goods_receipts

    @model_validator(mode="after")
    def _check_refs(self) -> "DocumentSet":
        po = self.purchase_order
        if po.contract_no is not None and po.contract_no != self.contract.contract_no:
            raise ValueError(f"订单关联合同 {po.contract_no} ≠ {self.contract.contract_no}")
        for gr in self.all_goods_receipts():
            if gr.po_no != po.po_no:
                raise ValueError("收货单关联订单号与订单不一致")
            if gr.contract_no is not None and gr.contract_no != self.contract.contract_no:
                raise ValueError("收货单关联合同号与合同不一致")
        inv = self.invoice
        if inv.po_no is not None and inv.po_no != po.po_no:
            raise ValueError("发票关联订单号与订单不一致")
        if inv.contract_no is not None and inv.contract_no != self.contract.contract_no:
            raise ValueError("发票关联合同号与合同不一致")
        pay = self.payment_request
        if pay.po_no is not None and pay.po_no != po.po_no:
            raise ValueError("付款申请关联订单号与订单不一致")
        if pay.contract_no is not None and pay.contract_no != self.contract.contract_no:
            raise ValueError("付款申请关联合同号与合同不一致")
        unknown = set(pay.invoice_nos) - {inv.invoice_no}
        if unknown:
            raise ValueError(f"付款申请引用了未知发票：{sorted(unknown)}")
        return self

    def documents(self) -> tuple[DocBase, ...]:
        docs: tuple[DocBase, ...] = (self.contract, self.purchase_order, self.invoice, self.payment_request)
        receipts = self.all_goods_receipts()
        if receipts:
            docs = (*docs, *receipts)
        return docs
