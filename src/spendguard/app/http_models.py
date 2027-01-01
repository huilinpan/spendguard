"""网站接口的输入和输出约定。金额和数量的业务校验仍由单据模块负责。"""
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, field_validator

from ..contracts import Currency, PayeeAccount, PaymentTrigger, normalize_party_name
from ..contracts.budgets import BudgetScopeKind
from ..contracts.cashflow import BalanceTiming, PlannedEventCategory
from ..contracts.metrics import MetricId
from ..contracts.money import exact_amount
from ..contracts.obligations import DocumentRole, ExtractionSource, ObligationStage, OverrideMode
from ..contracts.receivables import DisputeStatus, PromiseStatus
from ..contracts.reconciliation import BankDirection, DecisionAction, OpenItemDirection, OpenItemSourceType
from ..contracts.scheduling import FeedbackCategory, ObligationCategory
from ..ingest.types import DocType


class Login(BaseModel):
    login: str = Field(min_length=3, max_length=80)
    password: SecretStr = Field(min_length=12, max_length=128)


class Register(Login):
    company: str = Field(min_length=1, max_length=80)
    invite: SecretStr


class Upload(BaseModel):
    filename: str = Field(description="带扩展名的文件名")
    content_b64: str = Field(description="文件字节的 Base64 编码，不含 data: 前缀")
    doc_type: DocType = DocType.CONTRACT
    manual: StrictBool = Field(False, description="为 true 时仅手工录入，不调用外部模型")


class SessionRef(BaseModel):
    session_id: str = Field(min_length=1)


class Confirmation(SessionRef):
    values: dict[str, str] = Field(description="确认后的字段。金额、数量及明细 JSON 均以字符串传入")
    revision: int | None = Field(None, ge=0, strict=True, description="首版为 0，修改时使用上一次确认返回的版本")


class AccountInput(PayeeAccount):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    @field_validator("account_name")
    @classmethod
    def valid_holder(cls, value):
        if not normalize_party_name(value):
            raise ValueError("请填写完整户名")
        return value

    @field_validator("account_no")
    @classmethod
    def ascii_number(cls, value):
        if not value.isascii():
            raise ValueError("账号仅支持半角数字")
        return value


class PayeeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    supplier: str = Field(min_length=1, max_length=200)
    version: int = Field(ge=0, strict=True)


class PayeeProposal(PayeeInput):
    account: AccountInput
    effective_from: date
    effective_to: date | None = None
    contract_no: str | None = Field(default=None, min_length=1, max_length=64)


class PayeeDecision(PayeeInput):
    proposal_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    status: Literal["approved", "rejected"]
    reviewer: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")


class PayeeDocuments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contract: AccountInput | None = None
    payment_request: AccountInput | None = None


def _decimal_str(value: str | None, *, allow_zero: bool = False) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("金额和比例请使用字符串，禁止浮点数")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("不是合法数字") from exc
    if not parsed.is_finite() or (parsed < 0 if allow_zero else parsed <= 0):
        raise ValueError("数值必须为有限正数")
    return value


def _positive_money(value: str | None) -> str | None:
    raw = _decimal_str(value)
    if raw is not None:
        exact_amount(Decimal(raw))
    return raw


class ObligationNodeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    node_id: str = Field(min_length=1, max_length=32)
    seq: int = Field(ge=1, strict=True)
    stage: ObligationStage = "other"
    label: str = Field(min_length=1, max_length=80)
    ratio: str | None = None
    amount: str | None = None
    cap_amount: str | None = None
    trigger: PaymentTrigger = PaymentTrigger.ACCEPTANCE
    days_after_trigger: int = Field(default=0, ge=0, le=3650, strict=True)
    anchor_date: date | None = None
    condition_text: str = Field(default="", max_length=300)
    requires_acceptance: StrictBool = False
    acceptance_condition: str = Field(default="", max_length=300)
    override_mode: OverrideMode = "none"
    target_node_id: str | None = Field(default=None, min_length=1, max_length=32)
    clause_no: str | None = Field(default=None, max_length=64)
    page: int | None = Field(default=None, ge=1, strict=True)
    quote: str | None = Field(default=None, max_length=1200)

    @field_validator("ratio")
    @classmethod
    def check_ratio(cls, v: str | None) -> str | None:
        return _decimal_str(v, allow_zero=True)

    @field_validator("amount", "cap_amount")
    @classmethod
    def check_amount(cls, v: str | None) -> str | None:
        return _positive_money(v)


class ObligationSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    contract_no: str = Field(min_length=1, max_length=64)
    supplier: str = Field(min_length=1, max_length=200)
    version: int = Field(ge=0, strict=True)
    doc_version: str = Field(min_length=1, max_length=64)
    doc_role: DocumentRole = "main"
    source_file: str = Field(min_length=1, max_length=200)
    source_text: str = Field(min_length=1, max_length=200000)
    signed_on: date
    effective_from: date
    effective_to: date | None = None
    supersedes: str | None = Field(default=None, min_length=1, max_length=64)
    total_amount: str | None = None
    total_amount_clause_no: str | None = Field(default=None, max_length=64)
    total_amount_page: int | None = Field(default=None, ge=1, strict=True)
    total_amount_quote: str | None = Field(default=None, max_length=1200)
    currency: Currency = "CNY"
    requires_acceptance: StrictBool | None = None
    extraction_source: ExtractionSource = "rule"
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    obligations: list[ObligationNodeInput] = Field(default_factory=list)

    @field_validator("total_amount")
    @classmethod
    def check_total(cls, v: str | None) -> str | None:
        return _positive_money(v)


class ObligationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    contract_no: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1, strict=True)
    proposal_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    action: Literal["confirm", "revoke"]
    reviewer: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)


class BudgetAllocationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    budget_id: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    scope_kind: BudgetScopeKind
    department: str | None = Field(default=None, min_length=1, max_length=100)
    project: str | None = Field(default=None, min_length=1, max_length=100)
    period: str = Field(min_length=1, max_length=32)
    period_start: date
    period_end: date
    limit_amount: str
    currency: Currency = "CNY"
    occurred_on: date | None = None
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("limit_amount")
    @classmethod
    def check_limit(cls, v: str) -> str:
        res = _positive_money(v)
        if res is None:
            raise ValueError("请填写预算金额")
        return res


class BudgetMutationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    budget_id: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    request_no: str = Field(min_length=1, max_length=64)
    contract_no: str | None = Field(default=None, min_length=1, max_length=64)
    amount: str | None = None
    currency: Currency = "CNY"
    occurred_on: date | None = None
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reason: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("amount")
    @classmethod
    def check_amt(cls, v: str | None) -> str | None:
        return _positive_money(v)


class BudgetBundleRef(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    department: str | None = Field(default=None, min_length=1, max_length=100)
    project: str | None = Field(default=None, min_length=1, max_length=100)
    budget_ids: list[str] = Field(default_factory=list)


class OpenItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    counterparty: str = Field(min_length=1, max_length=200)
    direction: OpenItemDirection
    source_type: OpenItemSourceType
    source_ref: str = Field(min_length=1, max_length=64)
    contract_no: str | None = Field(default=None, min_length=1, max_length=64)
    original_amount: str
    currency: Currency = "CNY"
    due_on: date
    issued_on: date
    note: str = Field(default="", max_length=300)

    @field_validator("original_amount")
    @classmethod
    def check_original_amount(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class OpenItemImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    batch_id: str = Field(min_length=1, max_length=64)
    version: int | None = Field(default=None, ge=0, strict=True)
    currency: Currency = "CNY"
    csv_text: str | None = Field(default=None, max_length=500000)
    items: list[OpenItemInput] = Field(default_factory=list)


class BankEntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    account_label: str = Field(min_length=1, max_length=100)
    bank_txn_id: str | None = Field(default=None, max_length=64)
    direction: BankDirection
    booked_on: date
    amount: str
    currency: Currency = "CNY"
    counterparty: str = Field(min_length=1, max_length=200)
    memo: str = Field(default="", max_length=300)

    @field_validator("amount")
    @classmethod
    def check_entry_amount(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class BankEntryImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    batch_id: str = Field(min_length=1, max_length=64)
    version: int | None = Field(default=None, ge=0, strict=True)
    currency: Currency = "CNY"
    csv_text: str | None = Field(default=None, max_length=500000)
    entries: list[BankEntryInput] = Field(default_factory=list)


class CandidateDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    candidate_id: str = Field(min_length=1, max_length=64)
    action: DecisionAction
    reviewer: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    decided_on: date | None = None
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class AllocationLegInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    bank_entry_id: str = Field(min_length=1, max_length=64)
    open_item_id: str = Field(min_length=1, max_length=64)
    amount: str
    currency: Currency = "CNY"

    @field_validator("amount")
    @classmethod
    def check_alloc_amount(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class AllocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    legs: list[AllocationLegInput] = Field(min_length=1)
    reviewer: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    decided_on: date | None = None
    evidence_note: str = Field(default="", max_length=400)
    candidate_id: str | None = Field(default=None, min_length=1, max_length=64)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class AllocationReverseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    allocation_id: str = Field(min_length=1, max_length=64)
    reviewer: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    decided_on: date | None = None
    evidence_note: str = Field(min_length=1, max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class PaymentPromiseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    counterparty: str = Field(min_length=1, max_length=200)
    open_item_ids: list[str] = Field(min_length=1)
    promised_amount: str
    currency: Currency = "CNY"
    expected_on: date
    recorded_on: date | None = None
    owner_person: str = Field(min_length=1, max_length=64)
    status: PromiseStatus = "active"
    supersedes_promise_id: str | None = Field(default=None, min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("promised_amount")
    @classmethod
    def check_promised(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class DisputeTicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    open_item_id: str = Field(min_length=1, max_length=64)
    disputed_amount: str
    currency: Currency = "CNY"
    reason: str = Field(min_length=1, max_length=300)
    evidence_ref: str = Field(min_length=1, max_length=200)
    owner_person: str = Field(min_length=1, max_length=64)
    deadline_on: date
    recorded_on: date | None = None
    status: DisputeStatus = "open"
    resolution_note: str = Field(default="", max_length=400)
    resolved_on: date | None = None
    supersedes_dispute_id: str | None = Field(default=None, min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("disputed_amount")
    @classmethod
    def check_disputed(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class CollectionDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int | None = Field(default=None, ge=0, strict=True)
    counterparty: str = Field(min_length=1, max_length=200)
    as_of: date | None = None
    author: str = Field(min_length=1, max_length=64)
    custom_body: str | None = Field(default=None, max_length=4000)
    note: str = Field(default="", max_length=300)


class OpeningBalanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    account_label: str = Field(min_length=1, max_length=100)
    as_of: date
    balance_amount: str
    currency: Currency = "CNY"
    balance_timing: BalanceTiming = "start_of_day"
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("balance_amount")
    @classmethod
    def check_signed_balance(cls, v: str) -> str:
        if not isinstance(v, str) or not v:
            raise ValueError("余额请使用数字字符串，禁止浮点数")
        try:
            parsed = Decimal(v)
        except InvalidOperation as exc:
            raise ValueError("不是合法数字") from exc
        if not parsed.is_finite():
            raise ValueError("余额必须为有限数字")
        return v


class PlannedCashEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    category: PlannedEventCategory
    direction: BankDirection
    title: str = Field(min_length=1, max_length=120)
    counterparty: str = Field(min_length=1, max_length=200)
    amount: str
    currency: Currency = "CNY"
    scheduled_on: date
    certainty: Literal["committed", "planned"] = "committed"
    account_label: str | None = Field(default=None, min_length=1, max_length=100)
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("amount")
    @classmethod
    def check_event_amount(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class ControlledQuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=500)
    as_of: date | None = None
    horizon_days: int = Field(default=7, ge=1, le=90, strict=True)
    scenario_mode: Literal["full", "partial", "delayed"] = "delayed"
    match_branch: Literal["matched", "unrelated"] = "matched"


class ScheduleObligationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    obligation_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    counterparty: str = Field(min_length=1, max_length=200)
    category: ObligationCategory
    amount: str
    currency: Currency = "CNY"
    original_due_on: date
    negotiable: StrictBool = False
    latest_allowed_on: date | None = None
    daily_late_fee_rate: str = "0.0000"
    forfeited_discount: str | None = None

    @field_validator("amount")
    @classmethod
    def check_amt(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res

    @field_validator("daily_late_fee_rate")
    @classmethod
    def check_rate(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=True)
        assert res is not None
        return res

    @field_validator("forfeited_discount")
    @classmethod
    def check_disc(cls, v: str | None) -> str | None:
        return _positive_money(v)


class ScheduleInflowInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    inflow_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    amount: str
    currency: Currency = "CNY"
    expected_on: date
    certainty: Literal["confirmed", "uncertain"] = "uncertain"

    @field_validator("amount")
    @classmethod
    def check_inf_amt(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class ScheduleSimulateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    as_of: date
    horizon_end: date
    opening_balance: str
    min_cash_buffer: str = "0.00"
    obligations: list[ScheduleObligationInput] = Field(min_length=1)
    inflows: list[ScheduleInflowInput] = Field(default_factory=list)

    @field_validator("opening_balance", "min_cash_buffer")
    @classmethod
    def check_signed(cls, v: str) -> str:
        if not isinstance(v, str) or not v:
            raise ValueError("金额请使用字符串，禁止浮点数")
        try:
            exact_amount(Decimal(v))
        except InvalidOperation as exc:
            raise ValueError("不是合法金额") from exc
        return v


class FeedbackItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    case_id: str = Field(min_length=1, max_length=64)
    category: FeedbackCategory
    current_rule: str = Field(min_length=1, max_length=64)
    summary: str = Field(min_length=1, max_length=300)


class PolicyCandidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    proposed_policy_version: str = Field(min_length=1, max_length=64)
    split_threshold_cny: str
    split_window_days: int = Field(ge=1, le=365, strict=True)
    require_independent_review: StrictBool = False
    feedback_items: list[FeedbackItemInput] = Field(default_factory=list)
    regression_passed: StrictBool = False
    holdout_passed: StrictBool = False
    created_on: date | None = None
    rationale: str = Field(default="", max_length=500)

    @field_validator("split_threshold_cny")
    @classmethod
    def check_thr(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class PolicySignoffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    candidate_id: str = Field(min_length=1, max_length=64)
    action: Literal["publish", "reject"]
    reviewer: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    signed_on: date | None = None
    note: str = Field(default="", max_length=300)


class SplitPageTextInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    page_no: int = Field(ge=1, le=500, strict=True)
    text: str = Field(default="", max_length=30000)


class PageSplitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    filename: str = Field(default="mixed_scan.pdf", min_length=1, max_length=200)
    pages: list[SplitPageTextInput] = Field(default_factory=list)
    bundled_text: str | None = Field(default=None, max_length=300000)


class PriceRecordInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    record_id: str = Field(min_length=1, max_length=64)
    supplier: str = Field(min_length=1, max_length=200)
    sku: str = Field(min_length=1, max_length=64)
    item_name: str = Field(default="", max_length=200)
    unit_price: str
    quantity: str = "1"
    currency: Currency = "CNY"
    contract_no: str | None = Field(default=None, max_length=64)
    invoice_no: str | None = Field(default=None, max_length=64)
    recorded_on: date

    @field_validator("unit_price", "quantity")
    @classmethod
    def check_pos(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class TransactionRecordInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    tx_id: str = Field(min_length=1, max_length=64)
    supplier: str = Field(min_length=1, max_length=200)
    amount: str
    currency: Currency = "CNY"
    occurred_on: date
    contract_no: str | None = Field(default=None, max_length=64)
    request_no: str | None = Field(default=None, max_length=64)

    @field_validator("amount")
    @classmethod
    def check_tx_amt(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class PriceCluesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    as_of: date | None = None
    approval_threshold_cny: str = "2000.00"
    include_enterprise_ledger: StrictBool = True
    historical_prices: list[PriceRecordInput] = Field(default_factory=list)
    candidate_prices: list[PriceRecordInput] = Field(default_factory=list)
    historical_transactions: list[TransactionRecordInput] = Field(default_factory=list)
    candidate_transactions: list[TransactionRecordInput] = Field(default_factory=list)

    @field_validator("approval_threshold_cny")
    @classmethod
    def check_thr_amt(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class TreasuryAccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    account_label: str = Field(min_length=1, max_length=100)
    bank_name: str = Field(min_length=1, max_length=120)
    masked_no: str = Field(min_length=4, max_length=64, pattern=r"^[0-9]{0,6}\*{2,}[0-9]{1,4}$")
    currency: Currency = "CNY"
    account_kind: Literal["basic", "general", "special", "fx"] = "general"
    status: Literal["active", "frozen", "closed"] = "active"
    opened_on: date | None = None
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class InternalTransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    transfer_id: str | None = Field(default=None, min_length=1, max_length=64)
    from_account_label: str = Field(min_length=1, max_length=100)
    to_account_label: str = Field(min_length=1, max_length=100)
    outflow_bank_entry_id: str | None = Field(default=None, min_length=1, max_length=64)
    inflow_bank_entry_id: str | None = Field(default=None, min_length=1, max_length=64)
    transfer_date: date | None = None
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class InternalTransferReverseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    transfer_id: str = Field(min_length=1, max_length=64)
    reversed_on: date | None = None
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reason: str = Field(min_length=1, max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class FxRateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    base_currency: Currency
    rate: str = Field(pattern=r"^[0-9]{1,9}(?:\.[0-9]{1,6})?$")
    rate_date: date
    source: str = Field(min_length=1, max_length=80)
    source_version: str = Field(min_length=1, max_length=64)
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class FxConvertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(default=0, ge=0, strict=True)
    source_ref: str = Field(min_length=1, max_length=64)
    amount: str = Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")
    currency: Currency
    as_of: date | None = None
    persist: StrictBool = False
    operator: str = Field(default="system", min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(default="PREVIEW", min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class CloseWorkpaperRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    as_of: date | None = None
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class PolicyDocPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    doc_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    doc_version: str = Field(min_length=1, max_length=64)
    source_file: str = Field(default="policy.txt", min_length=1, max_length=200)
    effective_from: date
    effective_to: date | None = None
    supersedes_version: str | None = Field(default=None, min_length=1, max_length=64)
    allowed_roles: list[Literal["admin", "operator", "approver", "cashier", "auditor", "solo"]] = Field(
        default_factory=lambda: ["admin", "operator", "approver", "cashier", "auditor", "solo"], min_length=1
    )
    status: Literal["active", "superseded", "revoked"] = "active"
    source_text: str = Field(min_length=1, max_length=200000)
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class ExecutiveQaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=500)
    as_of: date | None = None
    horizon_days: int = Field(default=7, ge=1, le=90, strict=True)


class ExecutiveBriefingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    as_of: date | None = None
    horizon_days: int = Field(default=7, ge=1, le=90, strict=True)
    title: str = Field(default="", max_length=160)
    editor_note: str = Field(default="", max_length=1000)
    policy_query: str | None = Field(default=None, max_length=200)
    author: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


PlanMoney = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]


class AlertScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    as_of: date | None = None
    horizon_days: int = Field(default=7, ge=1, le=90, strict=True)
    min_cash_threshold: PlanMoney = "50000.00"
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")

    @field_validator("min_cash_threshold")
    @classmethod
    def check_thr(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=True)
        assert res is not None
        return res


class AlertActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    alert_id: str = Field(min_length=1, max_length=64)
    action: Literal["claim", "close", "reopen"]
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    evidence_note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class TreasuryPlanObligationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    obligation_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    account_label: str = Field(min_length=1, max_length=100)
    category: ObligationCategory
    amount: PlanMoney
    original_due_on: date
    negotiable: StrictBool = False
    latest_allowed_on: date | None = None
    daily_late_fee_rate: str = Field(default="0.0000", pattern=r"^[0-9]{1,9}(?:\.[0-9]{1,6})?$")
    forfeited_discount: PlanMoney | None = None

    @field_validator("amount")
    @classmethod
    def check_amt(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res

    @field_validator("daily_late_fee_rate")
    @classmethod
    def check_rate(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=True)
        assert res is not None
        return res


class TreasuryPlanInflowInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    inflow_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    account_label: str = Field(min_length=1, max_length=100)
    amount: PlanMoney
    expected_on: date
    certainty: Literal["confirmed", "uncertain"] = "confirmed"

    @field_validator("amount")
    @classmethod
    def check_inf_amt(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class TreasuryPlanCompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    as_of: date
    horizon_end: date
    account_opening_balances: dict[str, Annotated[str, Field(pattern=r"^-?[0-9]{1,16}(?:\.[0-9]{1,2})?$")]] = Field(min_length=1)
    min_account_buffer: PlanMoney = "0.00"
    transfer_fee_per_tx: PlanMoney = "0.00"
    obligations: list[TreasuryPlanObligationInput] = Field(min_length=1)
    inflows: list[TreasuryPlanInflowInput] = Field(default_factory=list)

    @field_validator("account_opening_balances")
    @classmethod
    def check_bals(cls, v: dict[str, str]) -> dict[str, str]:
        for k, amt in v.items():
            if not k.strip() or len(k) > 100:
                raise ValueError("账户期初余额必须为字符串金额")
            try:
                exact_amount(Decimal(amt))
            except InvalidOperation as exc:
                raise ValueError("账户余额不是合法金额") from exc
        return v

    @field_validator("min_account_buffer", "transfer_fee_per_tx")
    @classmethod
    def check_nonneg(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=True)
        assert res is not None
        return res


class TreasuryPlanConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    plan_id: str = Field(min_length=1, max_length=64)
    scenario: TreasuryPlanCompareRequest
    reviewer: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class CollabReviewRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    case_ref: str = Field(min_length=1, max_length=64)
    as_of: date | None = None
    rule_disposition: str = Field(default="pass", min_length=1, max_length=64)
    requested_amount: PlanMoney = "10000.00"
    rule_findings: list[str] = Field(default_factory=list)
    contract_clauses: list[str] = Field(default_factory=list)
    source_discrepancy: str | None = Field(default=None, max_length=300)
    source_evidence_ref: str = Field(default="SRC-PAGE-1", min_length=1, max_length=64)
    needs_recheck: StrictBool = False
    request_second_recheck: StrictBool = False
    probe_unauthorized: StrictBool = False
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("requested_amount")
    @classmethod
    def check_req_amt(cls, v: str) -> str:
        res = _decimal_str(v, allow_zero=False)
        assert res is not None
        return res


class CollabReviewTakeoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    review_id: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1, strict=True)
    final_disposition: Literal["approve_manual", "reject_manual", "hold_manual"]
    reviewer: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    reference: str = Field(min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    note: str = Field(min_length=1, max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class CollabReviewLateResultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    review_id: str = Field(min_length=1, max_length=64)
    role: Literal["investigator", "reviewer", "explainer"] = "reviewer"
    proposed_disposition: str = Field(min_length=1, max_length=64)


class Bundle(BaseModel):
    payees: PayeeDocuments | None = Field(None, description="企业上传时分别核对合同及申请账户，仅供本次比对")
    budget: BudgetBundleRef | None = Field(None, description="企业上传时可选指定预算归属部门、项目或预算编码")
    demo_history: Literal["missing", "empty", "paid", "in_flight"] = "missing"
    sessions: dict[DocType, str] = Field(description="五种单据类型到对应会话 ID 的映射")
    as_of: date | None = Field(None, description="审核日期，省略时使用服务端当日")

    @field_validator("as_of", mode="before")
    @classmethod
    def parse_day(cls, value):
        if value is None or value == "":
            return None
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError("审核日期应为 YYYY-MM-DD")
        return date.fromisoformat(value)


class Error(BaseModel):
    error: str


class Success(BaseModel):
    ok: bool


class Health(Success):
    ocr: bool = Field(description="代表已配置外部识别密钥，不探测模型可用性")


class Record(BaseModel):
    id: str
    case_id: str
    mode: Literal["sample", "uploaded"]
    created: int = Field(description="Unix 毫秒时间戳")
    as_of: str = Field(default="", description="报告审核日；供调查页头显示真实日期")


class WorkspaceInfo(BaseModel):
    scope_context: str = ""
    scope_version: int = 0
    scope_restricted: bool = False
    actor: str = ""
    role: str = ""
    member_version: int = 0
    permissions: list[str] = Field(default_factory=list)
    company: str
    accounts: bool
    signup: bool
    ocr: bool
    limit: int
    remaining: int
    day: str
    audit_day: date = Field(description="审核与登记在途使用的服务端日历日")
    reports: list[Record]
    capabilities: dict[str, bool] = Field(default_factory=dict)
    provider_label: str = ""


class Draft(BaseModel):
    session_id: str
    source_hash: str
    doc_type: DocType
    filename: str
    provider: str
    notes: list[str]
    read_warning: str | None
    downgraded: list[str]
    source_preview: str
    draft: dict[str, Any]


class Demo(BaseModel):
    as_of: str
    documents: dict[DocType, Draft]


class Confirmed(Success, extra="allow"):
    session_id: str
    revision: int
    doc_type: DocType
    fields: int


class Report(BaseModel):
    # 保留原引擎的审计信息、证据和组装失败时的附加字段。
    model_config = ConfigDict(extra="allow")
    case_id: str
    as_of: str
    mode: Literal["sample", "uploaded"]
    can_pay: bool
    disposition: str
    actual: list[str]
    findings: list[dict[str, Any]]
    coverage: list[dict[str, Any]]
    sources: dict[str, Any]
    warnings: list[str]
    report: str


class BundleResult(Report):
    report_id: str | None = Field(description="归档 ID，访客审核为 null")
