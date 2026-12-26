"""调查（investigation）层的冻结数据契约。

设计要点（对应 docs/agent-upgrade/00、01、02、08）：

1. **模型看不到 Scope**。Scope 由服务端构建，含 owner、企业、报告版本、账本版本、
   允许的工具；模型只收到脱敏问题、工具 schema 与已验证观察。
2. **证据号与来源 ref 严格分开**：`Evidence.id` 形如 `e1`，只在本轮调查内有效；
   `Observation.aliases` 形如 `p1`，是账本记录的**模型可见别名**，永远不能当证据号用。
3. **金额一律两位小数位字符串**，禁止 float；比较时再转 Decimal。
4. **一切只读**：类型里没有任何写操作，`Transition` 只描述"要执行什么"，
   由执行器预扣/检查后真正调用。

错误分层：
- 结构错误（未知字段、类型不符、越界）→ pydantic `ValidationError`
- 语义错误（伪造 owner、别名串用、证据越界）→ `InvestigationError` + `ErrorCode`
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator, model_serializer

STRICT = ConfigDict(frozen=True, extra="forbid")

# 金额：固定两位小数字符串（内部转 Decimal）。禁止 float 进入。
AmountStr = Annotated[str, StringConstraints(pattern=r"^\d{1,12}\.\d{2}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16,64}$")]
EvidenceId = Annotated[str, StringConstraints(pattern=r"^e[1-9][0-9]{0,3}$")]
Alias = Annotated[str, StringConstraints(pattern=r"^p[1-9][0-9]{0,3}$")]

# 模型绝对不能自己传入的字段（身份、范围、版本、连接信息）
RESERVED_ARGUMENTS = frozenset(
    {
        "owner",
        "company",
        "company_id",
        "report_id",
        "report_key",
        "run_id",
        "version",
        "ledger_version",
        "path",
        "url",
        "sql",
        "token",
        "api_key",
        "scope",
        "provider",
    }
)


class ErrorCode(str, Enum):
    INVALID_ACTION = "invalid_action"
    UNKNOWN_TOOL = "unknown_tool"
    UNAUTHORIZED = "unauthorized"
    BAD_ARGUMENT = "bad_argument"
    ALIAS_UNKNOWN = "alias_unknown"
    ALIAS_REUSED = "alias_reused"
    EVIDENCE_UNKNOWN = "evidence_unknown"
    STALE_SOURCE = "stale_source"
    BUDGET = "budget"
    CANCELLED = "cancelled"
    DEADLINE = "deadline"
    DUPLICATE_CALL = "duplicate_call"
    INVALID_OUTPUT = "invalid_output"
    UNVERIFIED_CLAIM = "unverified_claim"
    OUT_OF_SCOPE = "out_of_scope"


class InvestigationError(ValueError):
    def __init__(self, code: ErrorCode, message: str, *, diagnostic: str | None = None) -> None:
        super().__init__(f"[{code.value}] {message}")
        self.code = code
        self.message = message
        # 可选、仅含短码的脱敏诊断；不得放供应商原文、异常堆栈或隐藏推理。
        self.diagnostic = diagnostic


class DocKind(str, Enum):
    CONTRACT = "contract"
    PURCHASE_ORDER = "purchase_order"
    GOODS_RECEIPT = "goods_receipt"
    INVOICE = "invoice"
    PAYMENT_REQUEST = "payment_request"


class ToolName(str, Enum):
    INSPECT_REPORT = "inspect_report"
    READ_FIELD = "read_field"
    LOOKUP_LEDGER = "lookup_ledger"
    TRACE_PAYMENT = "trace_payment"
    SEARCH_CONTRACT = "search_contract"
    FETCH_CLAUSE = "fetch_clause"


class ObservationStatus(str, Enum):
    OK = "ok"
    EMPTY = "empty"
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    ERROR = "error"


class ClaimKind(str, Enum):
    FINDING = "finding"
    PAYMENT_STATUS = "payment_status"
    CONTRACT_QUOTE = "contract_quote"
    COVERAGE_GAP = "coverage_gap"
    BALANCE = "balance"


class GapKind(str, Enum):
    CONTRACT_SOURCE = "contract_source"
    UNREADABLE = "unreadable"
    LEDGER_UNAVAILABLE = "ledger_unavailable"
    OUT_OF_SCOPE = "out_of_scope"
    NOT_FOUND = "not_found"


class EvidenceKind(str, Enum):
    """证据用途必须分开：判定、发现、额度、付款、缺口、合同原文。

    R2 审查：旧版统一叫 report/ledger，导致"原判定"可以被引用成"余额"。
    """

    VERDICT = "verdict"
    FINDING = "finding"
    QUOTA = "quota"
    PAYMENT = "payment"
    CONTRACT = "contract"
    GAP = "gap"


class RunStatus(str, Enum):
    RUNNING = "running"
    WAITING_INPUT = "waiting_input"
    COMPLETED = "completed"
    STOPPED = "stopped"
    FAILED = "failed"


class StopReason(str, Enum):
    COMPLETED = "completed"
    WAITING_INPUT = "waiting_input"
    BUDGET = "budget"
    INVALID_OUTPUT = "invalid_output"
    INVALID_ACTION = "invalid_action"
    REPEATED_CALL = "repeated_call"
    CANCELLED = "cancelled"
    DEADLINE = "deadline"
    UNVERIFIED_CLAIM = "unverified_claim"
    DENIED = "denied"
    MODEL_ERROR = "model_error"


class EffectKind(str, Enum):
    REQUEST_MODEL = "request_model"
    EXECUTE_TOOL = "execute_tool"
    PERSIST_ANSWER = "persist_answer"
    NONE = "none"


# ---------------------------------------------------------------- 证据与观察


class Evidence(BaseModel):
    """一条可展示给用户的证据。`id` 只在本轮调查内有效。"""

    model_config = STRICT

    id: EvidenceId
    kind: EvidenceKind
    locator: str = Field(min_length=1, max_length=200)
    digest: Digest
    display_value: str = Field(min_length=1, max_length=500)
    scope_key: str = Field(min_length=1, max_length=200, description="内部范围键，不展示")


class Observation(BaseModel):
    """一次工具调用的结构化结果（模型可见）。"""

    model_config = STRICT

    tool: ToolName
    status: ObservationStatus
    facts: tuple[dict[str, Any], ...] = ()
    evidence: tuple[Evidence, ...] = ()
    aliases: tuple[Alias, ...] = ()
    truncated: bool = False
    gap: GapKind | None = None
    message: str = ""

    @model_validator(mode="after")
    def _consistent(self) -> "Observation":
        ids = [item.id for item in self.evidence]
        if len(ids) != len(set(ids)):
            raise ValueError("同一观察内证据号重复")
        if len(self.aliases) != len(set(self.aliases)):
            raise ValueError("同一观察内别名重复")
        if self.status is ObservationStatus.OK and self.gap is not None:
            raise ValueError("状态为 ok 时不应带缺口")
        if self.status in {ObservationStatus.UNAVAILABLE, ObservationStatus.EMPTY} and not self.gap:
            raise ValueError("不可用或空结果必须说明缺口")
        return self


# ---------------------------------------------------------------- 范围


class Scope(BaseModel):
    """服务端持有，绝不进入模型上下文。"""

    model_config = STRICT

    run_id: str = Field(min_length=1, max_length=64)
    owner: str = Field(min_length=1, max_length=64)
    company: str = Field(min_length=1, max_length=64)
    report_key: str = Field(min_length=1, max_length=64)
    report_as_of: date
    ledger_version: int | None = Field(default=None, ge=0)
    ledger_available: bool = False
    contract_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{16,64}$")
    allowed_tools: tuple[ToolName, ...] = ()

    @model_validator(mode="after")
    def _consistency(self) -> "Scope":
        if len(self.allowed_tools) != len(set(self.allowed_tools)):
            raise ValueError("允许工具列表有重复")
        if not self.ledger_available and self.ledger_version is not None:
            raise ValueError("账本不可用时不得带版本")
        if self.ledger_available and self.ledger_version is None:
            raise ValueError("账本可用时必须固定版本")
        return self

    def check_binding(self, *, owner: str, company: str) -> None:
        """工具入口统一检查：模型永远传不进这些值，只做服务端自检。"""
        if owner != self.owner or company != self.company:
            raise InvestigationError(ErrorCode.UNAUTHORIZED, "调查范围与企业不符")


# ---------------------------------------------------------------- 动作


class CallAction(BaseModel):
    model_config = STRICT

    type: Literal["call"] = "call"
    name: ToolName
    arguments: dict[str, Any] = Field(default_factory=dict)
    call_id: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _no_reserved(self) -> "CallAction":
        bad = RESERVED_ARGUMENTS & set(self.arguments)
        if bad:
            raise ValueError(f"模型不得传入受限参数：{sorted(bad)}")
        return self


class Claim(BaseModel):
    """模型给出的主张：只有类型与证据号，**没有数值**。

    展示文案由服务端按证据生成，因此模型无法编造金额。
    """

    model_config = STRICT

    kind: ClaimKind
    refs: tuple[EvidenceId, ...] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def _unique(self) -> "Claim":
        if len(self.refs) != len(set(self.refs)):
            raise ValueError("主张引用的证据号重复")
        return self


class FinishAction(BaseModel):
    model_config = STRICT

    type: Literal["finish"] = "finish"
    claims: tuple[Claim, ...] = Field(default_factory=tuple, max_length=5)
    missing: tuple[GapKind, ...] = Field(default_factory=tuple, max_length=5)
    sufficiency: Literal["sufficient", "insufficient", "contradicted"] = "sufficient"

    @model_serializer(mode="wrap")
    def serialize_finish(self, handler):
        data = handler(self)
        if "sufficiency" not in self.model_fields_set:
            data.pop("sufficiency", None)
        return data


class NeedInputAction(BaseModel):
    model_config = STRICT

    type: Literal["need_input"] = "need_input"
    missing: tuple[GapKind, ...] = Field(min_length=1, max_length=5)


Action = CallAction | FinishAction | NeedInputAction
_ACTION_ADAPTER: TypeAdapter[Action] = TypeAdapter(
    Annotated[Action, Field(discriminator="type")]
)


def parse_action(payload: Any) -> Action:
    """严格解析模型输出；普通文本、缺 type、多字段都拒绝。"""
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json")
    if not isinstance(payload, dict):
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "模型输出必须是对象")
    try:
        return _ACTION_ADAPTER.validate_python(payload)
    except Exception as exc:  # noqa: BLE001 - pydantic 错误统一转成调查层错误
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, f"模型输出不合法：{exc}") from exc


# ---------------------------------------------------------------- 账本视图


class MoneyView(BaseModel):
    """对外金额视图：只接受两位小数字符串，拒绝 float。"""

    model_config = STRICT

    amount: AmountStr
    currency: Literal["CNY"] = "CNY"


class LedgerRecord(BaseModel):
    """账本记录（脱敏后给模型）。"""

    model_config = STRICT

    alias: Alias
    request_no: str = Field(min_length=1, max_length=64)
    invoice_no: str = Field(min_length=1, max_length=64)
    contract_no: str = Field(min_length=1, max_length=64)
    status: Literal["paid", "in_flight"]
    paid_on: date
    amount: MoneyView
    same_contract: bool


# ---------------------------------------------------------------- 状态与转移


class RunEvent(BaseModel):
    model_config = STRICT

    run_id: str = Field(min_length=1, max_length=64)
    turn: int = Field(ge=0, le=64)
    seq: int = Field(ge=1)
    kind: str = Field(min_length=1, max_length=40)
    created: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _no_private(self) -> "RunEvent":
        banned = {"thinking", "chain_of_thought", "reasoning", "cot", "raw", "prompt"}
        leaked = banned & set(self.payload)
        if leaked:
            raise ValueError(f"事件里不得保存模型私有内容：{sorted(leaked)}")
        return self


class RunState(BaseModel):
    """可序列化状态；恢复时由服务端重新绑定 Scope 与客户端。"""

    model_config = STRICT

    run_id: str = Field(min_length=1, max_length=64)
    turn: int = Field(default=0, ge=0, le=64, description="用户轮次")
    tool_steps: int = Field(default=0, ge=0, le=128, description="本用户轮次内的工具步数")
    corrections: int = Field(default=0, ge=0, le=16, description="独立记录的纠正次数")
    status: RunStatus = RunStatus.RUNNING
    question: str = Field(min_length=1, max_length=500)
    observations: tuple[Observation, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    aliases: tuple[Alias, ...] = ()
    attempts: int = Field(default=0, ge=0, le=32)
    stop_reason: StopReason | None = None

    @model_validator(mode="after")
    def _unique_ids(self) -> "RunState":
        ids = [item.id for item in self.evidence]
        if len(ids) != len(set(ids)):
            raise ValueError("调查内证据号重复")
        if len(self.aliases) != len(set(self.aliases)):
            raise ValueError("调查内别名重复")
        if self.status not in {RunStatus.RUNNING, RunStatus.WAITING_INPUT} and self.stop_reason is None:
            raise ValueError("非运行状态必须给出停止原因")
        return self


class PendingEffect(BaseModel):
    model_config = STRICT

    kind: EffectKind = EffectKind.NONE
    tool: ToolName | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    call_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _shape(self) -> "PendingEffect":
        if self.kind is EffectKind.EXECUTE_TOOL and self.tool is None:
            raise ValueError("执行工具效果必须带工具名")
        if self.kind is not EffectKind.EXECUTE_TOOL and self.tool is not None:
            raise ValueError("非工具效果不应带工具名")
        return self


class Transition(BaseModel):
    model_config = STRICT

    next_state: RunState
    events: tuple[RunEvent, ...] = ()
    pending_effect: PendingEffect = Field(default_factory=PendingEffect)


__all__ = [
    "Action",
    "Alias",
    "AmountStr",
    "CallAction",
    "Claim",
    "ClaimKind",
    "Digest",
    "DocKind",
    "EffectKind",
    "ErrorCode",
    "Evidence",
    "EvidenceId",
    "EvidenceKind",
    "FinishAction",
    "GapKind",
    "InvestigationError",
    "LedgerRecord",
    "MoneyView",
    "NeedInputAction",
    "Observation",
    "ObservationStatus",
    "PendingEffect",
    "RESERVED_ARGUMENTS",
    "RunEvent",
    "RunState",
    "RunStatus",
    "Scope",
    "StopReason",
    "ToolName",
    "Transition",
    "parse_action",
]
