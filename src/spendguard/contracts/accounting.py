"""F 批（V5.0 · SG-62 至 SG-65）：独立合成账套、科目、期间、期初、凭证与冲销契约。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额严格使用 Money / Decimal，禁止 float。
2. 合成账套默认关闭（enabled=False），与旧付款台账/月结底稿完全隔离，不自动转为总账。
3. 核算能力（prepare_voucher / review_voucher / post_voucher / close_period / confirm_opening）
   独立于既有五岗和付款审批权限，无明确核算授权的管理员与审批人均不得制单、复核、过账或关期。
4. 原已过账凭证不可修改或删除，仅已过账的反向/替代凭证影响余额；草稿绝不改变余额。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .money import Money, q2

STRICT = ConfigDict(frozen=True, extra="forbid")

AccountCategory = Literal["asset", "liability", "equity", "revenue", "expense"]
NormalSide = Literal["debit", "credit"]
AccountingDim = Literal["counterparty", "department", "project"]
AccountingCapability = Literal[
    "prepare_voucher",
    "review_voucher",
    "post_voucher",
    "close_period",
    "confirm_opening",
]
PeriodStatus = Literal["open", "closed"]
LedgerEventAction = Literal[
    "create_ledger",
    "set_enabled",
    "upsert_account",
    "add_period",
    "set_period_status",
    "set_grant",
]
OpeningStatus = Literal["pending_second_confirm", "confirmed"]
VoucherStatus = Literal["draft", "reviewed", "rejected", "posted"]
VoucherCorrectionKind = Literal["normal", "reversal", "partial_reversal", "replacement"]
VoucherEventAction = Literal["create_draft", "review_approve", "review_reject", "post"]


class GLAccount(BaseModel):
    """合成账套科目定义（支持层级、余额方向、辅助核算维度与启停状态）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    code: str = Field(pattern=r"^[0-9]{4,16}(?:\.[0-9]{2,6})*$")
    name: str = Field(min_length=1, max_length=100)
    category: AccountCategory
    normal_side: NormalSide
    parent_code: str | None = Field(default=None, pattern=r"^[0-9]{4,16}(?:\.[0-9]{2,6})*$")
    required_dims: tuple[AccountingDim, ...] = ()
    active: bool = True
    version: int = Field(default=1, ge=1)


class GLPeriod(BaseModel):
    """合成账套会计期间（YYYY-MM，严格无交叠日期区间）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    start_date: date
    end_date: date
    status: PeriodStatus = "open"

    @model_validator(mode="after")
    def _check_dates(self) -> "GLPeriod":
        if self.end_date < self.start_date:
            raise ValueError("期间结束日不得早于开始日")
        return self


class GLActorGrant(BaseModel):
    """独立于五岗和付款审批的核算专项授权。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    actor: str = Field(min_length=1, max_length=64)
    capabilities: tuple[AccountingCapability, ...] = ()
    member_version: int | None = Field(default=None, ge=1)
    active: bool = True
    granted_by: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)


class GLLedgerEvent(BaseModel):
    """写入 sg_gl_ledgers 的不可变配置事件。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    ledger_id: str = Field(min_length=1, max_length=64)
    action: LedgerEventAction
    name: str | None = Field(default=None, min_length=1, max_length=120)
    base_currency: Literal["CNY"] = "CNY"
    synthetic_only: Literal[True] = True
    enabled: bool | None = None
    account: GLAccount | None = None
    period: GLPeriod | None = None
    period_key: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    period_status: PeriodStatus | None = None
    grant: GLActorGrant | None = None
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class GLLedgerState(BaseModel):
    """按事件重放得到的合成账套当前状态（默认关闭 enabled=False）。"""

    model_config = STRICT

    ledger_id: str
    name: str
    base_currency: Literal["CNY"] = "CNY"
    synthetic_only: Literal[True] = True
    enabled: bool = False
    version: int = Field(ge=0)
    accounts: dict[str, GLAccount] = Field(default_factory=dict)
    periods: dict[str, GLPeriod] = Field(default_factory=dict)
    grants: dict[str, GLActorGrant] = Field(default_factory=dict)

    def has_capability(self, actor: str, cap: AccountingCapability) -> bool:
        g = self.grants.get(actor)
        return bool(g and g.active and cap in g.capabilities)


class GLOpeningLine(BaseModel):
    """单行合成期初余额（严格单边非零，支持辅助维度）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    account_code: str = Field(pattern=r"^[0-9]{4,16}(?:\.[0-9]{2,6})*$")
    side: NormalSide
    amount: Money
    counterparty: str | None = Field(default=None, min_length=1, max_length=120)
    department: str | None = Field(default=None, min_length=1, max_length=80)
    project: str | None = Field(default=None, min_length=1, max_length=80)
    note: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def _check_amount(self) -> "GLOpeningLine":
        if self.amount.currency != "CNY":
            raise ValueError("合成账套本位币仅支持 CNY")
        if self.amount.amount <= Decimal("0.00"):
            raise ValueError("期初行金额须为正数")
        return self


class GLOpeningEvent(BaseModel):
    """写入 sg_gl_openings 的不可变期初提交与双人确认事件。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    ledger_id: str = Field(min_length=1, max_length=64)
    opening_id: str = Field(min_length=1, max_length=64)
    action: Literal["submit", "confirm"]
    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    as_of: date
    batch_id: str = Field(min_length=1, max_length=80)
    ledger_version: int = Field(ge=1)
    lines: tuple[GLOpeningLine, ...] = ()
    total_debit: Money = Money(amount=Decimal("0.00"), currency="CNY")
    total_credit: Money = Money(amount=Decimal("0.00"), currency="CNY")
    digest: str = Field(min_length=16, max_length=64)
    actor: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class GLVoucherLine(BaseModel):
    """单条凭证分录（禁止双边同填，仅允许借方或贷方其一为正数）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    line_no: int = Field(ge=1, le=500)
    original_line_no: int | None = Field(default=None, ge=1, le=500, strict=True)
    account_code: str = Field(pattern=r"^[0-9]{4,16}(?:\.[0-9]{2,6})*$")
    debit: Decimal = Decimal("0.00")
    credit: Decimal = Decimal("0.00")
    currency: Literal["CNY"] = "CNY"
    counterparty: str | None = Field(default=None, min_length=1, max_length=120)
    department: str | None = Field(default=None, min_length=1, max_length=80)
    project: str | None = Field(default=None, min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _check_single_side(self) -> "GLVoucherLine":
        d = q2(self.debit)
        c = q2(self.credit)
        if d != self.debit or c != self.credit:
            raise ValueError("分录金额精度仅支持两位小数")
        if d < Decimal("0.00") or c < Decimal("0.00"):
            raise ValueError("分录金额不得为负数")
        if d > Decimal("0.00") and c > Decimal("0.00"):
            raise ValueError("单行分录禁止借贷双边同时填写")
        if d == Decimal("0.00") and c == Decimal("0.00"):
            raise ValueError("单行分录借方或贷方须有一侧为正数")
        return self


class GLVoucherEvent(BaseModel):
    """写入 sg_gl_vouchers 的不可变凭证生命周期事件（草稿→复核→过账，原凭证不可改删）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    ledger_id: str = Field(min_length=1, max_length=64)
    voucher_id: str = Field(min_length=1, max_length=64)
    voucher_no: str | None = Field(default=None, min_length=1, max_length=64)
    action: VoucherEventAction
    correction_request_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    voucher_date: date
    coa_version: int = Field(ge=1)
    source_event_key: str = Field(min_length=1, max_length=128)
    source_version: str = Field(min_length=1, max_length=128)
    correction_kind: VoucherCorrectionKind = "normal"
    reverses_voucher_id: str | None = Field(default=None, min_length=1, max_length=64)
    replaces_voucher_id: str | None = Field(default=None, min_length=1, max_length=64)
    lines: tuple[GLVoucherLine, ...] = ()
    total_amount: Money = Money(amount=Decimal("0.00"), currency="CNY")
    actor: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class GLVoucherRecord(BaseModel):
    """重放得到的单张凭证聚合状态（含已过账冲销净额追溯）。"""

    model_config = STRICT

    voucher_id: str
    voucher_no: str | None = None
    ledger_id: str
    period: str
    voucher_date: date
    status: VoucherStatus
    coa_version: int
    source_event_key: str
    source_version: str
    correction_kind: VoucherCorrectionKind
    reverses_voucher_id: str | None = None
    replaces_voucher_id: str | None = None
    lines: tuple[GLVoucherLine, ...]
    total_amount: Money
    posted_reversed_amount: Money = Money(amount=Decimal("0.00"), currency="CNY")
    net_amount: Money
    preparer: str
    reviewer: str | None = None
    poster: str | None = None
    reversal_voucher_ids: tuple[str, ...] = ()
    last_version: int
    reference: str
    note: str = ""


__all__ = [
    "AccountCategory",
    "AccountingCapability",
    "AccountingDim",
    "GLAccount",
    "GLActorGrant",
    "GLLedgerEvent",
    "GLLedgerState",
    "GLOpeningEvent",
    "GLOpeningLine",
    "GLPeriod",
    "GLVoucherEvent",
    "GLVoucherLine",
    "GLVoucherRecord",
    "LedgerEventAction",
    "NormalSide",
    "OpeningStatus",
    "PeriodStatus",
    "VoucherCorrectionKind",
    "VoucherEventAction",
    "VoucherStatus",
]
