"""企业/部门/项目预算、期间余额与预占/转承诺/释放事件溯源契约（SG-06 · V2.0）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，所有变更仅通过追加 BudgetEvent 产生新版本。
2. 金额全程使用 Money / Decimal，禁止 float。
3. 同一申请在任意时刻只占一种状态（none / reserved / committed / released）：
   - reserve：从 none / released 进入 reserved，扣减可用余额；已 reserved 或 committed 禁止重复占用；
   - commit：从 reserved 原子转为 committed，总占用额不变（绝不重复扣减）；
   - release：从 reserved 或 committed 释放回 released，精确恢复可用余额，原事件永久保留可审计。
4. 预算额度与合同额度独立核算，互不替代。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .money import Money, q2

STRICT = ConfigDict(frozen=True, extra="forbid")
_HEX24 = r"^[0-9a-f]{24}$"

BudgetScopeKind = Literal["company", "department", "project"]
BudgetAction = Literal["allocate", "reserve", "commit", "release", "actualize", "refund", "reattribute"]
RequestBudgetState = Literal["none", "reserved", "committed", "actualized", "released"]
BudgetCause = Literal["normal", "refund", "credit_note", "approval_withdraw", "cross_period_adjust", "reattribute"]
RefundPolicy = Literal["return_to_budget", "no_return"]

SCOPE_LABELS: dict[str, str] = {
    "company": "企业预算",
    "department": "部门预算",
    "project": "项目预算",
}

STATE_LABELS: dict[str, str] = {
    "none": "未占用",
    "reserved": "预占中",
    "committed": "已承诺",
    "actualized": "已转实际",
    "released": "已释放",
}


def norm_dim(value: str | None) -> str:
    return unicodedata.normalize("NFKC", (value or "").strip()).casefold()


class BudgetLine(BaseModel):
    """单条企业/部门/项目预算定义。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    budget_id: str = Field(min_length=1, max_length=64)
    scope_kind: BudgetScopeKind
    department: str | None = Field(default=None, min_length=1, max_length=100)
    project: str | None = Field(default=None, min_length=1, max_length=100)
    period: str = Field(min_length=1, max_length=32)
    period_start: date
    period_end: date
    limit_amount: Money
    active: bool = True
    note: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _check_line(self) -> "BudgetLine":
        if self.period_end < self.period_start:
            raise ValueError("预算结束日期早于开始日期")
        if self.limit_amount.amount <= 0:
            raise ValueError("预算总额须为正数")
        if self.scope_kind == "company" and (self.department is not None or self.project is not None):
            raise ValueError("企业级预算不能同时指定部门或项目")
        if self.scope_kind == "department" and (not self.department or self.project is not None):
            raise ValueError("部门预算必须填写部门名称且不能指定项目")
        if self.scope_kind == "project" and not self.project:
            raise ValueError("项目预算必须填写项目编号或名称")
        return self

    def covers_day(self, day: date) -> bool:
        return self.active and self.period_start <= day <= self.period_end

    def matches_context(self, *, department: str | None = None, project: str | None = None) -> bool:
        if self.scope_kind == "company":
            return True
        if self.scope_kind == "department":
            return bool(department and norm_dim(self.department) == norm_dim(department))
        # 项目预算：项目名称/编码一致，且若同时限定了所属部门则部门亦须一致
        if not project or norm_dim(self.project) != norm_dim(project):
            return False
        if self.department and norm_dim(self.department) != norm_dim(department):
            return False
        return True

    @property
    def label(self) -> str:
        target = "全企业"
        if self.scope_kind == "department":
            target = f"部门 {self.department}"
        elif self.scope_kind == "project":
            target = f"项目 {self.project}" + (f"（{self.department}）" if self.department else "")
        return f"{self.budget_id} · {SCOPE_LABELS[self.scope_kind]} · {target} · {self.period}"


class BudgetEvent(BaseModel):
    """一条不可变预算变动记录。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=_HEX24)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    action: BudgetAction
    budget_id: str = Field(min_length=1, max_length=64)
    contract_no: str | None = Field(default=None, min_length=1, max_length=64)
    request_no: str | None = Field(default=None, min_length=1, max_length=64)
    amount: Money
    occurred_on: date
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="", max_length=300)
    cause: BudgetCause = "normal"
    refund_policy: RefundPolicy | None = None
    refund_request_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    link_key: str | None = Field(default=None, min_length=1, max_length=128)
    source_budget_id: str | None = Field(default=None, min_length=1, max_length=64)
    budget_line: BudgetLine | None = None

    @model_validator(mode="after")
    def _check_event(self) -> "BudgetEvent":
        if self.amount.amount <= 0:
            raise ValueError("预算事件金额须为正数")
        if self.action == "allocate":
            if self.budget_line is None or self.budget_line.budget_id != self.budget_id:
                raise ValueError("建账/调整预算事件必须携带匹配的 budget_line")
            if self.budget_line.limit_amount != self.amount:
                raise ValueError("建账事件金额必须与预算额度一致")
        else:
            if self.budget_line is not None:
                raise ValueError("占用/承诺/执行/释放事件不得携带 budget_line")
            if not self.request_no:
                raise ValueError("预占、转承诺、转实际、退款及释放事件必须提供申请编号 request_no")
        if self.action == "refund" and self.refund_policy is None:
            raise ValueError("退款事件必须显式配置 refund_policy（return_to_budget 或 no_return）")
        return self


class BudgetRequestEntry(BaseModel):
    model_config = STRICT

    request_no: str
    contract_no: str | None = None
    state: Literal["reserved", "committed", "actualized"]
    amount: Money
    reserved_amount: Money | None = None
    committed_amount: Money | None = None
    actual_amount: Money | None = None
    refunded_returned: Money | None = None
    refunded_unreturned: Money | None = None
    link_key: str | None = None
    updated_on: date
    reference: str


class BudgetBalance(BaseModel):
    """单条预算在指定日期的确定性余额快照。"""

    model_config = STRICT

    budget: BudgetLine
    as_of: date
    limit_amount: Money
    reserved_amount: Money
    committed_amount: Money
    actual_amount: Money = Money(amount=Decimal("0.00"), currency="CNY")
    refunded_returned_amount: Money = Money(amount=Decimal("0.00"), currency="CNY")
    refunded_unreturned_amount: Money = Money(amount=Decimal("0.00"), currency="CNY")
    available_amount: Money
    active_requests: tuple[BudgetRequestEntry, ...] = ()

    @property
    def utilized_amount(self) -> Money:
        return Money(
            amount=q2(
                self.reserved_amount.amount
                + self.committed_amount.amount
                + self.actual_amount.amount
                + self.refunded_unreturned_amount.amount
            ),
            currency=self.limit_amount.currency,
        )


class BudgetContext(BaseModel):
    """付款审核时用于定位适用预算的维度上下文。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    department: str | None = Field(default=None, min_length=1, max_length=100)
    project: str | None = Field(default=None, min_length=1, max_length=100)
    budget_ids: tuple[str, ...] = ()


class BudgetCheckItem(BaseModel):
    model_config = STRICT

    budget_id: str
    scope_kind: BudgetScopeKind
    label: str
    period: str
    limit_amount: Money
    reserved_amount: Money
    committed_amount: Money
    available_amount: Money
    requested_amount: Money
    existing_state: RequestBudgetState
    existing_amount: Money | None = None
    incremental_amount: Money
    projected_available: Money
    passed: bool
    reason: str


class BudgetAdmissionResult(BaseModel):
    model_config = STRICT

    as_of: date
    request_no: str
    requested_amount: Money
    department: str | None = None
    project: str | None = None
    passed: bool
    items: tuple[BudgetCheckItem, ...] = ()
    issues: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


class BudgetBook(BaseModel):
    """企业级不可变预算台账。余额与占用状态完全由 events 确定性重放得出。"""

    model_config = STRICT

    version: int = Field(ge=0)
    events: tuple[BudgetEvent, ...] = ()

    def lines(self, as_of: date | None = None) -> dict[str, BudgetLine]:
        result: dict[str, BudgetLine] = {}
        for ev in sorted(self.events, key=lambda e: e.version):
            if as_of is not None and ev.occurred_on > as_of:
                continue
            if ev.action == "allocate" and ev.budget_line is not None:
                result[ev.budget_id] = ev.budget_line
        return result

    def _replay_one(
        self, budget_id: str, as_of: date | None = None
    ) -> tuple[BudgetLine, dict[tuple[str | None, str], BudgetRequestEntry]]:
        line: BudgetLine | None = None
        # (contract_no, request_no) -> mutable accumulator dict
        acc: dict[tuple[str | None, str], dict] = {}
        for ev in sorted(self.events, key=lambda e: e.version):
            if ev.budget_id != budget_id:
                continue
            if as_of is not None and ev.occurred_on > as_of:
                continue
            if ev.action == "allocate" and ev.budget_line is not None:
                line = ev.budget_line
                continue
            if line is None or not ev.request_no:
                continue
            req = ev.request_no
            key = (ev.contract_no, req)
            if ev.contract_no is None and ev.action != "reserve" and key not in acc:
                matches = [k for k in acc if k[1] == req]
                if len(matches) == 1:
                    key = matches[0]
            cur = line.limit_amount.currency
            if ev.action == "reserve":
                acc[key] = dict(
                    request_no=req,
                    contract_no=ev.contract_no,
                    reserved=q2(ev.amount.amount),
                    committed=Decimal("0.00"),
                    actual=Decimal("0.00"),
                    ref_ret=Decimal("0.00"),
                    ref_noret=Decimal("0.00"),
                    link_key=ev.link_key or f"{ev.contract_no or ''}:{req}",
                    updated_on=ev.occurred_on,
                    reference=ev.reference,
                )
            elif ev.action == "commit":
                prev = acc.get(key)
                acc[key] = dict(
                    request_no=req,
                    contract_no=ev.contract_no or (prev["contract_no"] if prev else None),
                    reserved=Decimal("0.00"),
                    committed=q2(ev.amount.amount),
                    actual=prev["actual"] if prev else Decimal("0.00"),
                    ref_ret=prev["ref_ret"] if prev else Decimal("0.00"),
                    ref_noret=prev["ref_noret"] if prev else Decimal("0.00"),
                    link_key=ev.link_key or (prev["link_key"] if prev else f"{ev.contract_no or ''}:{req}"),
                    updated_on=ev.occurred_on,
                    reference=ev.reference,
                )
            elif ev.action == "actualize":
                prev = acc.get(key)
                if prev is None:
                    continue
                delta = q2(ev.amount.amount)
                # 先从未结预占转实际，再从未结承诺转实际，绝不重复占用
                from_res = min(prev["reserved"], delta)
                left = q2(delta - from_res)
                from_com = min(prev["committed"], left)
                prev["reserved"] = q2(prev["reserved"] - from_res)
                prev["committed"] = q2(prev["committed"] - from_com)
                prev["actual"] = q2(prev["actual"] + delta)
                prev["updated_on"] = ev.occurred_on
                prev["reference"] = ev.reference
                if ev.link_key:
                    prev["link_key"] = ev.link_key
            elif ev.action == "refund":
                prev = acc.get(key)
                if prev is None:
                    continue
                delta = min(prev["actual"], q2(ev.amount.amount))
                prev["actual"] = q2(prev["actual"] - delta)
                if ev.refund_policy == "return_to_budget":
                    prev["ref_ret"] = q2(prev["ref_ret"] + delta)
                else:
                    prev["ref_noret"] = q2(prev["ref_noret"] + delta)
                prev["updated_on"] = ev.occurred_on
                prev["reference"] = ev.reference
            elif ev.action == "release":
                prev = acc.get(key)
                if prev is None:
                    continue
                if prev["actual"] == Decimal("0.00") and prev["ref_noret"] == Decimal("0.00"):
                    acc.pop(key, None)
                else:
                    # 仅释放未转实际的预占/承诺部分，已实际执行金额保持审计留痕
                    prev["reserved"] = Decimal("0.00")
                    prev["committed"] = Decimal("0.00")
                    prev["updated_on"] = ev.occurred_on
                    prev["reference"] = ev.reference
            elif ev.action == "reattribute":
                prev = acc.get(key)
                if prev is None:
                    continue
                delta = q2(ev.amount.amount)
                from_res = min(prev["reserved"], delta)
                left = q2(delta - from_res)
                from_com = min(prev["committed"], left)
                prev["reserved"] = q2(prev["reserved"] - from_res)
                prev["committed"] = q2(prev["committed"] - from_com)
                if (
                    prev["reserved"] == Decimal("0.00")
                    and prev["committed"] == Decimal("0.00")
                    and prev["actual"] == Decimal("0.00")
                    and prev["ref_noret"] == Decimal("0.00")
                ):
                    acc.pop(key, None)
                else:
                    prev["updated_on"] = ev.occurred_on
                    prev["reference"] = ev.reference
        if line is None:
            raise ValueError(f"未找到预算 {budget_id}")
        cur = line.limit_amount.currency
        states: dict[tuple[str | None, str], BudgetRequestEntry] = {}
        for key, d in acc.items():
            total_util = q2(d["reserved"] + d["committed"] + d["actual"] + d["ref_noret"])
            if total_util == Decimal("0.00") and d["ref_ret"] == Decimal("0.00"):
                continue
            if d["committed"] > Decimal("0.00"):
                st: Literal["reserved", "committed", "actualized"] = "committed"
            elif d["reserved"] > Decimal("0.00"):
                st = "reserved"
            else:
                st = "actualized"
            states[key] = BudgetRequestEntry(
                request_no=d["request_no"],
                contract_no=d["contract_no"],
                state=st,
                amount=Money(amount=total_util, currency=cur),
                reserved_amount=Money(amount=d["reserved"], currency=cur),
                committed_amount=Money(amount=d["committed"], currency=cur),
                actual_amount=Money(amount=d["actual"], currency=cur),
                refunded_returned=Money(amount=d["ref_ret"], currency=cur),
                refunded_unreturned=Money(amount=d["ref_noret"], currency=cur),
                link_key=d["link_key"],
                updated_on=d["updated_on"],
                reference=d["reference"],
            )
        return line, states

    def balance(self, budget_id: str, as_of: date | None = None) -> BudgetBalance:
        line, states = self._replay_one(budget_id, as_of=as_of)
        cur = line.limit_amount.currency
        reserved = q2(sum(((r.reserved_amount.amount if r.reserved_amount else Decimal("0.00")) for r in states.values()), Decimal("0.00")))
        committed = q2(sum(((r.committed_amount.amount if r.committed_amount else Decimal("0.00")) for r in states.values()), Decimal("0.00")))
        actual = q2(sum(((r.actual_amount.amount if r.actual_amount else Decimal("0.00")) for r in states.values()), Decimal("0.00")))
        ref_ret = q2(sum(((r.refunded_returned.amount if r.refunded_returned else Decimal("0.00")) for r in states.values()), Decimal("0.00")))
        ref_noret = q2(sum(((r.refunded_unreturned.amount if r.refunded_unreturned else Decimal("0.00")) for r in states.values()), Decimal("0.00")))
        avail = q2(line.limit_amount.amount - reserved - committed - actual - ref_noret)
        return BudgetBalance(
            budget=line,
            as_of=as_of or line.period_end,
            limit_amount=line.limit_amount,
            reserved_amount=Money(amount=reserved, currency=cur),
            committed_amount=Money(amount=committed, currency=cur),
            actual_amount=Money(amount=actual, currency=cur),
            refunded_returned_amount=Money(amount=ref_ret, currency=cur),
            refunded_unreturned_amount=Money(amount=ref_noret, currency=cur),
            available_amount=Money(amount=avail, currency=cur),
            active_requests=tuple(sorted(states.values(), key=lambda r: (r.request_no, r.contract_no or ""))),
        )

    def request_state(
        self, budget_id: str, request_no: str, as_of: date | None = None, *, contract_no: str | None = None
    ) -> tuple[RequestBudgetState, Money | None]:
        _, states = self._replay_one(budget_id, as_of=as_of)
        entry = states.get((contract_no, request_no))
        if contract_no is None:
            matches = [r for r in states.values() if r.request_no == request_no]
            if len(matches) > 1:
                raise ValueError("同号申请存在多份合同，须明确合同号")
            entry = matches[0] if matches else None
        if entry is None:
            had_before = any(
                ev.budget_id == budget_id
                and ev.request_no == request_no
                and (contract_no is None or ev.contract_no == contract_no)
                and ev.action == "release"
                and (as_of is None or ev.occurred_on <= as_of)
                for ev in self.events
            )
            return ("released" if had_before else "none"), None
        return entry.state, entry.amount

    def all_balances(
        self, *, as_of: date, department: str | None = None, project: str | None = None
    ) -> tuple[BudgetBalance, ...]:
        out: list[BudgetBalance] = []
        for bid, line in sorted(self.lines(as_of=as_of).items()):
            if department and line.scope_kind == "department" and norm_dim(line.department) != norm_dim(department):
                continue
            if project and line.scope_kind == "project" and norm_dim(line.project) != norm_dim(project):
                continue
            out.append(self.balance(bid, as_of=as_of))
        return tuple(out)

    def check_admission(
        self,
        *,
        as_of: date,
        amount: Money,
        request_no: str,
        contract_no: str | None = None,
        department: str | None = None,
        project: str | None = None,
        budget_ids: tuple[str, ...] = (),
    ) -> BudgetAdmissionResult:
        """按企业/部门/项目与预算期间核对预算准入。独立于合同额度，绝不相互替代。"""
        all_lines = self.lines(as_of=as_of)
        targets: list[BudgetLine] = []
        issues: list[str] = []
        warnings: list[str] = []

        if budget_ids:
            for bid in dict.fromkeys(budget_ids):
                line = all_lines.get(bid)
                if line is None:
                    issues.append(f"指定预算 {bid} 不存在或截至 {as_of} 尚未建立")
                    continue
                if not line.covers_day(as_of):
                    issues.append(
                        f"指定预算 {bid} 期间为 {line.period_start} 至 {line.period_end}，不覆盖审核日 {as_of}"
                    )
                    continue
                if ((department and line.department and norm_dim(line.department) != norm_dim(department))
                        or (project and line.project and norm_dim(line.project) != norm_dim(project))):
                    issues.append(f"指定预算 {bid} 与申请归属不符")
                    continue
                targets.append(line)

        # 指定预算只能增加约束，不能排除企业、部门或项目的适用限额。
        for line in sorted(all_lines.values(), key=lambda x: (x.scope_kind, x.budget_id)):
            if not line.matches_context(department=department, project=project):
                continue
            if not line.covers_day(as_of):
                continue
            if line not in targets:
                targets.append(line)

        # 若用户明确提供了部门或项目，但该维度存在预算却全部不在当前期间（已过期或未开始），显式拦截！
        if department and not any(t.scope_kind == "department" for t in targets):
            if any(
                l.scope_kind == "department" and norm_dim(l.department) == norm_dim(department)
                for l in all_lines.values()
            ):
                issues.append(f"部门 {department} 在审核日 {as_of} 无有效预算期间")
        if project and not any(t.scope_kind == "project" for t in targets):
            if any(
                l.scope_kind == "project" and norm_dim(l.project) == norm_dim(project)
                for l in all_lines.values()
            ):
                issues.append(f"项目 {project} 在审核日 {as_of} 无有效预算期间")
            elif all_lines:
                issues.append(f"未找到项目 {project} 在 {as_of} 的有效项目预算")

        if not targets and not issues:
            if all_lines:
                issues.append(f"审核日 {as_of} 无匹配的企业、部门或项目有效预算")
            else:
                warnings.append("尚未配置企业预算，跳过预算准入检查。")

        items: list[BudgetCheckItem] = []
        for line in targets:
            bal = self.balance(line.budget_id, as_of=as_of)
            if bal.limit_amount.currency != amount.currency:
                msg = f"预算 {line.budget_id} 币种 {bal.limit_amount.currency} 与申请币种 {amount.currency} 不一致"
                issues.append(msg)
                items.append(
                    BudgetCheckItem(
                        budget_id=line.budget_id,
                        scope_kind=line.scope_kind,
                        label=line.label,
                        period=line.period,
                        limit_amount=bal.limit_amount,
                        reserved_amount=bal.reserved_amount,
                        committed_amount=bal.committed_amount,
                        available_amount=bal.available_amount,
                        requested_amount=amount,
                        existing_state="none",
                        existing_amount=None,
                        incremental_amount=amount,
                        projected_available=bal.available_amount,
                        passed=False,
                        reason=msg,
                    )
                )
                continue

            existing_state, existing_amt = self.request_state(
                line.budget_id, request_no, as_of=as_of, contract_no=contract_no
            )
            if existing_state in ("reserved", "committed") and existing_amt is not None:
                # 本申请已占用的金额不重复扣除；若本次申请额上调则只核对增量差额
                inc_val = max(Decimal("0.00"), q2(amount.amount - existing_amt.amount))
                inc = Money(amount=inc_val, currency=amount.currency)
            else:
                inc = amount

            projected = Money(amount=q2(bal.available_amount.amount - inc.amount), currency=amount.currency)
            ok = projected.amount >= Decimal("0.00")
            if ok:
                if existing_state in ("reserved", "committed") and existing_amt is not None:
                    reason = (
                        f"本申请已处于{STATE_LABELS[existing_state]}（{existing_amt.amount:.2f}），"
                        f"不重复占用；可用余额 {bal.available_amount.amount:.2f}"
                    )
                else:
                    reason = (
                        f"预算充足：总额 {bal.limit_amount.amount:.2f}，预占 {bal.reserved_amount.amount:.2f}，"
                        f"已承诺 {bal.committed_amount.amount:.2f}，可用 {bal.available_amount.amount:.2f}，"
                        f"计入本次 {inc.amount:.2f} 后余 {projected.amount:.2f}"
                    )
            else:
                deficit = q2(-projected.amount)
                reason = (
                    f"{SCOPE_LABELS[line.scope_kind]} {line.budget_id}（{line.period}）余额不足："
                    f"总额 {bal.limit_amount.amount:.2f}，预占 {bal.reserved_amount.amount:.2f}，"
                    f"已承诺 {bal.committed_amount.amount:.2f}，可用 {bal.available_amount.amount:.2f}，"
                    f"本次需占用 {inc.amount:.2f}，超出 {deficit:.2f}"
                )
                issues.append(reason)

            items.append(
                BudgetCheckItem(
                    budget_id=line.budget_id,
                    scope_kind=line.scope_kind,
                    label=line.label,
                    period=line.period,
                    limit_amount=bal.limit_amount,
                    reserved_amount=bal.reserved_amount,
                    committed_amount=bal.committed_amount,
                    available_amount=bal.available_amount,
                    requested_amount=amount,
                    existing_state=existing_state,
                    existing_amount=existing_amt,
                    incremental_amount=inc,
                    projected_available=projected,
                    passed=ok,
                    reason=reason,
                )
            )

        return BudgetAdmissionResult(
            as_of=as_of,
            request_no=request_no,
            requested_amount=amount,
            department=department,
            project=project,
            passed=not issues and all(i.passed for i in items),
            items=tuple(items),
            issues=tuple(issues),
            warnings=tuple(warnings),
        )


__all__ = [
    "BudgetAction",
    "BudgetAdmissionResult",
    "BudgetBalance",
    "BudgetBook",
    "BudgetCheckItem",
    "BudgetContext",
    "BudgetEvent",
    "BudgetLine",
    "BudgetRequestEntry",
    "BudgetScopeKind",
    "RequestBudgetState",
    "SCOPE_LABELS",
    "STATE_LABELS",
    "norm_dim",
]
