"""SG-74：财务助手只读工具统一授权、企业/部门范围隔离、用途隔离与实时撤权网关。

硬约束：
1. 仅开放白名单只读工具，默认离线，严禁自由 SQL、写账、签发、自动付款或外发消息。
2. 统一校验工具身份、唯一企业 owner（区分同名企业）、部门/组织范围版本、用途（company_query / guest_demo / historical_replay / offline_eval）、共享预算与实时撤权。
3. 实时撤权检查在缓存命中与补查执行之前运行：执行前拒绝时底层调用为 0，执行后撤权时丢弃结果，拒绝原因完整留痕；已发生的真实费用事件（CostEvent）绝不随业务/检查点回滚抹去。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from threading import RLock
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from typing import Any, Callable, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field

from .governance import (
    Capability,
    CapabilityDenied,
    CapabilitySet,
    CapabilityToken,
    Checkpoint,
    CostEvent,
    Governor,
    ManualTakeover,
    PoolBudget,
    PoolExhausted,
    hash_of,
)
from .harness import ToolRegistry, ToolSpec

ToolPurpose = Literal["company_query", "guest_demo", "historical_replay", "offline_eval"]

# 严格禁止的非只读 / 越权能力黑名单
FORBIDDEN_CAPABILITIES: frozenset[str] = frozenset({
    "raw_sql",
    "execute_sql",
    "write_ledger",
    "post_voucher",
    "approve_payment",
    "signoff_policy",
    "send_message",
    "send_email",
    "auto_pay",
    "auto_transfer",
})


class ReadOnlyToolMeta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=300)
    read_only: Literal[True] = True
    allowed_purposes: tuple[ToolPurpose, ...]
    allowed_roles: tuple[str, ...]
    requires_company: bool = True
    requires_as_of_for_replay: bool = False


# 服务端唯一只读工具白名单目录（禁止自由 SQL、写账、签发、消息外发）
READ_ONLY_TOOL_CATALOG: tuple[ReadOnlyToolMeta, ...] = (
    ReadOnlyToolMeta(
        name="read_cash_overview",
        title="资金与缺口概览（只读）",
        description="按企业与截止日读取可复算资金余额、在途占用与预测缺口（不修改任何台账）。",
        allowed_purposes=("company_query", "historical_replay"),
        allowed_roles=("solo", "admin", "operator", "approver", "cashier", "auditor"),
        requires_as_of_for_replay=True,
    ),
    ReadOnlyToolMeta(
        name="read_budget_rolling",
        title="滚动预算与余额查询（只读）",
        description="按企业、部门范围与截止日查询原预算、在用预算、已执行与可用额度。",
        allowed_purposes=("company_query", "historical_replay"),
        allowed_roles=("solo", "admin", "operator", "approver", "cashier", "auditor"),
        requires_as_of_for_replay=True,
    ),
    ReadOnlyToolMeta(
        name="read_receivables_aging",
        title="应收账龄与未结项查询（只读）",
        description="按企业与截止日读取未结应收、逾期明细与核销余额。",
        allowed_purposes=("company_query", "historical_replay"),
        allowed_roles=("solo", "admin", "operator", "approver", "cashier", "auditor"),
        requires_as_of_for_replay=True,
    ),
    ReadOnlyToolMeta(
        name="read_policy_clauses",
        title="授权制度条款检索（只读）",
        description="按企业、岗位可见性与生效日检索制度条款与原始页码哈希。",
        allowed_purposes=("company_query", "historical_replay"),
        allowed_roles=("solo", "admin", "operator", "approver", "cashier", "auditor"),
        requires_as_of_for_replay=True,
    ),
    ReadOnlyToolMeta(
        name="read_management_statements",
        title="已授权合成管理样表查询（只读）",
        description="仅当账套启用且具备授权时读取可逐行追溯的合成管理报表，不推断未启用账套利润。",
        allowed_purposes=("company_query", "historical_replay"),
        allowed_roles=("solo", "admin", "approver", "auditor"),
        requires_as_of_for_replay=True,
    ),
    ReadOnlyToolMeta(
        name="read_demo_case",
        title="公开合成演示样例读取（只读）",
        description="仅限访客演示或离线评测读取公开合成样例，与真实企业数据完全隔离。",
        allowed_purposes=("guest_demo", "offline_eval"),
        allowed_roles=("guest", "solo", "admin", "operator", "approver", "cashier", "auditor", "evaluator"),
        requires_company=False,
    ),
    ReadOnlyToolMeta(
        name="verify_evidence_ref",
        title="本次会话证据引用复核（只读）",
        description="仅复核本次会话已签发且属于当前企业与部门范围的证据引用，拒绝伪造或跨企引用。",
        allowed_purposes=("company_query", "historical_replay", "offline_eval"),
        allowed_roles=("solo", "admin", "operator", "approver", "cashier", "auditor", "evaluator"),
        requires_company=False,
    ),
)

CATALOG_BY_NAME: dict[str, ReadOnlyToolMeta] = {m.name: m for m in READ_ONLY_TOOL_CATALOG}


class ToolPrincipalContext(BaseModel):
    """服务端解析的调用主体上下文（永不信任客户端自报企业或权限）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    owner: str = Field(min_length=1, max_length=128)
    company_name: str = Field(default="", max_length=120)
    actor: str = Field(min_length=1, max_length=128)
    role: str = Field(min_length=1, max_length=32)
    member_version: int = Field(ge=0)
    scope_version: int = Field(default=0, ge=0)
    enterprise: bool = True
    departments: tuple[str, ...] = ()
    purpose: ToolPurpose = "company_query"
    session_epoch: int = Field(default=0, ge=0)


class ToolDenialRecord(BaseModel):
    """每次工具被拒绝时的不可变审计留痕（区分执行前拒绝与执行后丢弃）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=1)
    owner: str
    company_name: str
    actor: str
    role: str
    purpose: ToolPurpose
    tool: str
    reason_code: str
    reason_detail: str
    underlying_calls: Literal[0, 1] = 0
    cache_bypassed_on_denial: bool = True
    recorded_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))


class ToolAuthorizationError(PermissionError):
    """工具授权、范围隔离、用途隔离、伪造引用或实时撤权拦截异常。"""

    def __init__(self, code: str, detail: str, status: int = 403, *, executed: bool = False) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status


RevocationChecker = Callable[[ToolPrincipalContext], tuple[bool, str]]


def db_revocation_checker(db) -> RevocationChecker:
    """基于工作区实时数据库校验成员有效态、岗位版本与组织部门范围版本是否已被撤销或变更。"""

    def _check(ctx: ToolPrincipalContext) -> tuple[bool, str]:
        if ctx.purpose in ("guest_demo", "offline_eval"):
            return True, ""
        with db.transaction() as q:
            row = q(
                "SELECT owner,role,version,active FROM sg_members WHERE actor=?",
                (ctx.actor,),
            ).fetchone()
            if not row:
                # 兼容测试中无 sg_members 行的独立 solo Workspace
                acct = q("SELECT id FROM sg_accounts WHERE id=?", (ctx.owner,)).fetchone()
                if acct and ctx.role == "solo" and ctx.actor == ctx.owner:
                    return True, ""
                return False, "成员资格不存在或已失效"
            live_owner, live_role, live_ver, active = row
            if not active:
                return False, "成员账号已被停用，实时撤销全部工具访问权"
            if live_owner != ctx.owner:
                return False, "成员所属企业已变更"
            if live_role != ctx.role or live_ver != ctx.member_version:
                return False, f"成员岗位或版本已变更（原 {ctx.role}/v{ctx.member_version}，现 {live_role}/v{live_ver}）"
            from ..app import scopes as scope_app
            pol = scope_app.policy(q, ctx.owner)
            acc = scope_app.access(pol, ctx.actor, live_ver)
            if acc.version != ctx.scope_version:
                return False, f"企业组织范围版本已更新（原 v{ctx.scope_version}，现 v{acc.version}），需重新授权"
            if acc.version > 0:
                if acc.enterprise != ctx.enterprise or tuple(sorted(acc.departments)) != tuple(sorted(ctx.departments)):
                    return False, "成员部门调岗或可见范围已变更，实时撤销原范围访问"
        return True, ""

    return _check


def list_tools_for_principal(principal: ToolPrincipalContext) -> list[dict[str, Any]]:
    """仅返回当前主体在当前用途下有权访问的白名单只读工具（绝不暴露写工具或越权工具）。"""
    out: list[dict[str, Any]] = []
    for meta in READ_ONLY_TOOL_CATALOG:
        if principal.purpose not in meta.allowed_purposes:
            continue
        if principal.role not in meta.allowed_roles:
            continue
        if meta.requires_company and not principal.company_name:
            continue
        out.append(meta.model_dump(mode="json"))
    return out


@dataclass
class AssistantToolGateway:
    """SG-74 统一只读工具网关：封装 Governor + 实时撤权 + 企业/部门/用途隔离 + 防伪造引用 + 不可抹除费用日志。"""

    handlers: Mapping[str, Callable[..., Any]]
    budget: PoolBudget = field(default_factory=lambda: PoolBudget(max_calls=24, max_tokens=20_000, max_cost_cny=Decimal("0.50")))
    revocation_checker: RevocationChecker | None = None
    denials: list[ToolDenialRecord] = field(default_factory=list)
    underlying_call_counts: dict[str, int] = field(default_factory=dict)
    _issued_refs: dict[str, dict[str, Any]] = field(default_factory=dict)
    _cache: dict[str, Any] = field(default_factory=dict)
    _tokens: dict[str, CapabilityToken] = field(default_factory=dict)
    _governor: Governor = field(init=False)
    _state_lock: RLock = field(default_factory=RLock, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        reg = ToolRegistry()
        for name, fn in self.handlers.items():
            if name in FORBIDDEN_CAPABILITIES or name not in CATALOG_BY_NAME:
                raise ValueError(f"工具 {name} 不在只读白名单目录内，禁止挂载")

            def _make_wrapped(tname: str, inner: Callable[..., Any]) -> Callable[..., Any]:
                def _wrapped(**kwargs: Any) -> Any:
                    with self._state_lock:
                        self.underlying_call_counts[tname] = self.underlying_call_counts.get(tname, 0) + 1
                    return inner(**kwargs)
                return _wrapped

            meta = CATALOG_BY_NAME[name]
            reg.register(ToolSpec(name=name, description=meta.description, read_only=True), _make_wrapped(name, fn))

        # 按角色构造最小权限能力集
        role_tools: dict[str, set[str]] = {}
        for meta in READ_ONLY_TOOL_CATALOG:
            if meta.name in self.handlers:
                for role in meta.allowed_roles:
                    role_tools.setdefault(role, set()).add(meta.name)
        caps = CapabilitySet([Capability(role, frozenset(tools)) for role, tools in role_tools.items()])
        self._governor = Governor(
            registry=reg, capabilities=caps, budget=self.budget,
            cache_enabled=False, _state_lock=self._state_lock,
        )

    def register_evidence_ref(
        self,
        ref_id: str,
        *,
        owner: str,
        department: str | None = None,
        purpose: ToolPurpose = "company_query",
        digest: str = "",
    ) -> None:
        """由服务端受信任查询结果登记本次会话合法证据引用，供防伪造引用核验。"""
        with self._state_lock:
            self._issued_refs[ref_id] = {
                "owner": owner,
                "department": department,
                "purpose": purpose,
                "digest": digest,
            }

    def checkpoint(self, label: str = "biz") -> Checkpoint:
        """创建业务/决策检查点（回滚时不抹去已发生的 cost_events 与 denials）。"""
        with self._state_lock:
            return self._governor.checkpoint(label)

    def rollback(self, cp: Checkpoint) -> None:
        """回滚业务检查点：缓存退回，但已发生真实费用事件 cost_events 与拒绝审计 denials 永久保留。"""
        with self._state_lock:
            self._governor.rollback(cp)
            self._governor.epoch += 1
            self._cache.clear()

    def takeover(self, operator: str) -> None:
        with self._state_lock:
            self._governor.takeover(operator)

    def incurred_cost(self) -> dict[str, Any]:
        """返回不可抹除的真实费用汇总（不受 rollback 影响）。"""
        with self._state_lock:
            return self._governor.incurred_cost()

    @property
    def cost_events(self) -> list[CostEvent]:
        with self._state_lock:
            return list(self._governor.cost_events)

    def _deny(self, principal: ToolPrincipalContext, tool: str, code: str, detail: str, status: int = 403, *, executed: bool = False) -> None:
        with self._state_lock:
            self.denials.append(
                ToolDenialRecord(
                    seq=len(self.denials) + 1,
                    owner=principal.owner,
                    company_name=principal.company_name,
                    actor=principal.actor,
                    role=principal.role,
                    purpose=principal.purpose,
                    tool=tool,
                    reason_code=code,
                    underlying_calls=1 if executed else 0,
                    reason_detail=detail,
                )
            )
            raise ToolAuthorizationError(code, detail, status=status)

    def _token_for_role(self, role: str) -> CapabilityToken:
        if role not in self._tokens:
            self._tokens[role] = self._governor.issue(role)
        return self._tokens[role]

    def _check_access(self, principal: ToolPrincipalContext, tool: str, *, executed: bool = False) -> None:
        if self.revocation_checker is not None:
            ok, reason = self.revocation_checker(principal)
            if not ok:
                self._deny(principal, tool, "revoked_or_scope_changed",
                           reason or "权限已撤销或组织范围已变更", executed=executed)

    def invoke(
        self,
        principal: ToolPrincipalContext,
        tool: str,
        *,
        source_owner: str | None = None,
        source_department: str | None = None,
        evidence_ref: str | None = None,
        as_of: date | None = None,
        tokens: int = 0,
        cost_cny: Decimal = Decimal("0.00"),
        use_cache: bool = True,
        **kwargs: Any,
    ) -> Any:
        """执行统一授权与隔离检查（先于缓存命中与底层调用），通过后经 Governor 记账调用。"""
        # 1. 白名单只读硬约束（绝不开放自由 SQL / 写账 / 签发 / 发消息）
        if tool in FORBIDDEN_CAPABILITIES or tool not in CATALOG_BY_NAME or tool not in self.handlers:
            self._deny(principal, tool, "forbidden_non_readonly_tool", f"工具 {tool} 不在只读白名单内，严禁执行")

        meta = CATALOG_BY_NAME[tool]

        # 2. 用途隔离（分开企业查询、访客演示、历史回放、离线评测）
        if principal.purpose not in meta.allowed_purposes:
            self._deny(
                principal,
                tool,
                "purpose_isolation_denied",
                f"用途 {principal.purpose} 禁止调用工具 {tool}（仅允许 {','.join(meta.allowed_purposes)}）",
            )
        if meta.requires_company and not principal.company_name:
            self._deny(principal, tool, "guest_enterprise_denied", f"访客或无企业上下文禁止调用企业工具 {tool}")
        if principal.purpose == "historical_replay" and meta.requires_as_of_for_replay and as_of is None:
            self._deny(principal, tool, "historical_replay_missing_as_of", "历史回放用途必须显式指定截止日 as_of", status=400)

        # 3. 岗位权限检查
        if principal.role not in meta.allowed_roles:
            self._deny(principal, tool, "role_denied", f"岗位 {principal.role} 无权调用只读工具 {tool}")

        # 4. 实时撤权与部门调岗/范围变更检查（在缓存命中与补查之前强制执行！）
        self._check_access(principal, tool)
        if {"handler", "token"} & kwargs.keys() or kwargs.get("owner", principal.owner) != principal.owner:
            self._deny(principal, tool, "reserved_argument", "禁止覆盖工具入口、令牌或企业身份")
        if not principal.enterprise and meta.requires_company:
            if (tool != "read_budget_rolling" or not source_department
                    or kwargs.get("dept", kwargs.get("department")) != source_department
                    or kwargs.get("department", source_department) != source_department):
                self._deny(principal, tool, "department_scope_denied", "受限主体仅可查询已授权部门的预算")

        # 5. 同名企业唯一 owner 隔离（禁止依赖 company_name 匹配）
        if source_owner is not None and source_owner != principal.owner:
            self._deny(
                principal,
                tool,
                "cross_owner_same_name_blocked",
                "目标来源归属企业 ID 与当前主体不一致（即使企业同名亦严格隔离）",
            )

        # 6. 部门范围隔离
        if source_department is not None and not principal.enterprise:
            if source_department not in principal.departments:
                self._deny(
                    principal,
                    tool,
                    "department_scope_denied",
                    f"主体仅获授权部门 {list(principal.departments)}，禁止访问部门 {source_department}",
                )

        # 7. 防伪造引用检查
        with self._state_lock:
            epoch = self._governor.epoch
            meta_ref = None
            if evidence_ref is not None:
                meta_ref = self._issued_refs.get(evidence_ref)
                if meta_ref is None:
                    self._deny(principal, tool, "forged_reference_denied", f"引用 {evidence_ref} 未在本会话受信任签发，拒绝访问")
                if meta_ref["owner"] != principal.owner:
                    self._deny(principal, tool, "cross_owner_reference_denied", f"引用 {evidence_ref} 归属其他企业，禁止跨企引用")
                if meta_ref["purpose"] != principal.purpose and not (
                    principal.purpose == "historical_replay" and meta_ref["purpose"] == "company_query"
                ):
                    self._deny(principal, tool, "cross_purpose_reference_denied", f"引用 {evidence_ref} 用途隔离不匹配")
                ref_dept = meta_ref.get("department")
                if ref_dept and not principal.enterprise and ref_dept not in principal.departments:
                    self._deny(principal, tool, "reference_department_denied", f"引用 {evidence_ref} 所属部门 {ref_dept} 超出当前授权范围")

            # 8. 人工接管检查（接管后禁止新调用与补查，即使缓存命中也不放行）
            if self._governor.manual_control:
                self._deny(principal, tool, "manual_takeover_active", "已由人工接管，拒绝新工具调用或补查", status=409)

            # 9. 严格隔离的缓存键（包含 owner / actor / member_version / scope_version / purpose / as_of / args_hash）
            call_kwargs = deepcopy(kwargs)
            if as_of is not None:
                call_kwargs["as_of"] = as_of.isoformat()
            if evidence_ref is not None:
                call_kwargs["evidence_ref"] = evidence_ref
            cache_key = hash_of({
                "epoch": epoch, "principal": principal.model_dump(mode="json"),
                "department": source_department, "ref": meta_ref, "tool": tool, "args": call_kwargs,
            })
            if use_cache and cache_key in self._cache:
                return deepcopy(self._cache[cache_key])
            tok = self._token_for_role(principal.role)

        try:
            result = self._governor.call(
                tok,
                tool,
                tokens=tokens,
                cost_cny=cost_cny,
                **call_kwargs,
            )
        except CapabilityDenied as exc:
            self._deny(principal, tool, "capability_denied", str(exc))
        except PoolExhausted as exc:
            self._deny(principal, tool, "budget_exhausted", str(exc), status=429)
        except ManualTakeover as exc:
            self._deny(principal, tool, "manual_takeover_active", str(exc), status=409)

        self._check_access(principal, tool, executed=True)
        with self._state_lock:
            if self._governor.manual_control or epoch != self._governor.epoch:
                self._deny(principal, tool, "stale_response", "调用期间已接管或回滚，结果已丢弃", 409, executed=True)
            if evidence_ref is not None and self._issued_refs.get(evidence_ref) != meta_ref:
                self._deny(principal, tool, "stale_reference", "引用已变更，结果已丢弃", 409, executed=True)
            if use_cache:
                self._cache[cache_key] = deepcopy(result)
            return result


__all__ = [
    "AssistantToolGateway",
    "CATALOG_BY_NAME",
    "FORBIDDEN_CAPABILITIES",
    "READ_ONLY_TOOL_CATALOG",
    "ReadOnlyToolMeta",
    "RevocationChecker",
    "ToolAuthorizationError",
    "ToolDenialRecord",
    "ToolPrincipalContext",
    "ToolPurpose",
    "db_revocation_checker",
    "list_tools_for_principal",
]
