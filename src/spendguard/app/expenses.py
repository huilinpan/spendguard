"""企业费用与差旅。沿用付款审批制度，登记只形成应付和各级预算预占。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import json
from typing import Literal

from pydantic import Field, field_validator, model_validator

from ..contracts import Money
from ..contracts.reconciliation import OpenItem
from . import approvals, budgets, invoices, payables, reconciliation, expense_view, scopes
from .invoices import Amount, Input, Ref
from .transactions import enterprise_write, request_fingerprint
from .workspace import WorkspaceError, _digest

DDL = """CREATE TABLE IF NOT EXISTS sg_expense_events (
    owner TEXT NOT NULL REFERENCES sg_accounts(id), claim TEXT NOT NULL, version INTEGER NOT NULL,
    body TEXT NOT NULL, PRIMARY KEY(owner,claim,version))"""


class Line(Input):
    category: Ref
    spent_on: date
    invoice_no: Ref
    amount: Amount

    @field_validator("invoice_no")
    @classmethod
    def invoice_key(cls, v):
        return invoices.number(v)


class Claim(Input):
    claim_no: str = Field(pattern=r"^[\w.-]{1,48}$")
    department: Ref
    project: Ref | None = None
    kind: Literal["expense", "travel"]
    purpose: str = Field(min_length=1, max_length=200)
    destination: Ref | None = None
    depart_on: date | None = None
    return_on: date | None = None
    lines: tuple[Line, ...] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def validate_trip(self):
        from ..sensitive import private_fields
        if private_fields([self.purpose,self.destination,self.claim_no,self.department,self.project,
                           [(line.category,line.invoice_no) for line in self.lines]]):
            raise ValueError("请脱敏后提交费用信息")
        if self.kind == "travel":
            if not (self.destination and self.depart_on and self.return_on and self.depart_on <= self.return_on):
                raise ValueError("请核对目的地和往返日期")
            if any(not self.depart_on <= r.spent_on <= self.return_on for r in self.lines):
                raise ValueError("差旅费用应在行程期间内")
        if len({r.invoice_no for r in self.lines}) != len(self.lines):
            raise ValueError("同张票请合并为一条费用明细")
        return self


class Action(Input):
    claim_no: Ref
    version: int = Field(strict=True, ge=1)
    action: Literal["approve", "reject", "withdraw", "register"]
    note: str = Field(default="", max_length=240)


    @field_validator("note")
    @classmethod
    def safe_note(cls, value):
        from ..sensitive import private_text
        if private_text(value):
            raise ValueError("请脱敏后提交审批说明")
        return value


class Batch(Input):
    scope_version: int = Field(strict=True, ge=1)
    idempotency_key: str = Field(pattern=r"^[\w.-]{1,64}$")
    decisions: tuple[Action, ...] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def check_batch(self):
        if (len({d.claim_no for d in self.decisions}) != len(self.decisions)
                or any(d.action not in ("approve","reject") for d in self.decisions)):
            raise ValueError("批量审批只接受不重复的批准或驳回")
        return self


@dataclass(frozen=True)
class Registration:
    request_no: str
    contract_no: str
    amount: Money
    paid_on: date
    status: str = "expense"


def _events(q, owner):
    result = {}
    for (raw,) in q("SELECT body FROM sg_expense_events WHERE owner=? ORDER BY claim,version", (owner,)).fetchall():
        event = json.loads(raw)
        result.setdefault(event["claim_no"], []).append(event)
    return result


def used(q, owner):
    return {line["invoice_no"] for events in _events(q, owner).values()
            if events[-1]["status"] in ("pending", "approved", "registered")
            for line in events[-1]["claim"]["lines"]}


def dashboard(space, query=""):
    return expense_view.dashboard(space, query)


def _check(q, space, claim, today):
    valid = invoices.indexed(invoices.rows(q, space.owner))
    money = Decimal("0.00")
    if claim.return_on and claim.return_on > today:
        raise WorkspaceError("本次仅支持已结束的差旅报销")
    for line in claim.lines:
        row = valid.get(line.invoice_no)
        amt = Decimal(line.amount)
        if (not row or row["face"]["purpose"] != "expense" or row["face"]["credit_for"]
                or not 0 < amt <= row["remaining"] or line.spent_on > today):
            raise WorkspaceError("票据缺失、已用于采购、费用日期或可报金额不符", 409)
        money += amt
    if money >= Decimal("1e16"):
        raise WorkspaceError("报销合计超出支持范围")
    row = Registration("EXP-"+claim.claim_no, "EXP-"+claim.claim_no, Money.of(money), today)
    book = budgets._load(q, space.owner)
    result = book.check_admission(as_of=today, amount=row.amount, request_no=row.request_no,
        contract_no=row.contract_no, department=claim.department, project=claim.project)
    if (not result.passed or not result.items or any(i.existing_amount for i in result.items)
            or (any(l.scope_kind == "department" for l in book.lines(today).values())
                and not any(i.scope_kind == "department" for i in result.items))):
        raise WorkspaceError("报销预算不足、已有占用或部门与项目归属不符", 409)
    review = dict(version=book.version, department=claim.department, project=claim.project,
        items=[dict(budget_id=i.budget_id) for i in result.items], warnings=list(result.warnings))
    return row, review


def _append(q, space, data, action, status, note=""):
    event = dict(data, actor=space.actor, action=action, status=status, note=note,
        created=approvals._now(), version=data["version"]+1)
    q("INSERT INTO sg_expense_events VALUES (?,?,?,?)",
      (space.owner, event["claim_no"], event["version"], json.dumps(event)))
    return event


def submit(space, body: Claim):
    approvals._require(space, "operator")
    with space.db.transaction() as q:
        approvals._begin(q, space)
        cfg = approvals._policy(q, space.owner)
        if not cfg:
            raise WorkspaceError("请管理员先配置审批规则", 409)
        policy, rights = scopes.current(q,space,"submit_expense")
        if not rights.enterprise:
            mapped = {b.invoice_no:(b.department,b.project) for b in policy.invoices}
            if (not rights.permits(body.department, body.project) or
                    any(mapped.get(line.invoice_no) != (body.department, body.project) for line in body.lines)):
                raise WorkspaceError("费用归属或票据授权不符",403)
        if body.claim_no in _events(q, space.owner):
            raise WorkspaceError("申请号已存在，补件请使用新申请号", 409)
        if used(q, space.owner).intersection(r.invoice_no for r in body.lines):
            raise WorkspaceError("发票已用于其他有效报销", 409)
        row, review = _check(q, space, body, date.today())
        chain = approvals.route(cfg, row.amount.amount, bool(review["warnings"]))
        members = {a: approvals._member(q, space.owner, a, "approver") for a in chain}
        if space.actor in members:
            raise WorkspaceError("不能审批本人申请",403)
        if policy:
            known = policy.known(body.department, body.project)
            for actor, version in members.items():
                reviewer = scopes.access(policy,actor,version)
                if not reviewer.enterprise and (not known or not reviewer.permits(body.department,body.project)):
                    raise WorkspaceError("审批链范围不足",403)
            q("INSERT INTO sg_expense_scope VALUES (?,?,?,?)",
              (space.owner,body.claim_no,body.department if known else "", (body.project or "") if known else ""))
        members[space.actor] = space.member_version
        data = dict(claim_no=body.claim_no, version=0, claim=body.model_dump(mode="json"),
            submitter=space.actor, amount=format(row.amount.amount, ".2f"), review=review,
            reviewers=chain, step=0, members=members, policy_version=cfg["version"])
        return _append(q, space, data, "submit", "pending")


def act(space, body: Action):
    action = body.action
    role = {"withdraw":"operator", "register":"cashier"}.get(action, "approver")
    approvals._require(space, role)
    with space.db.transaction() as q:
        approvals._begin(q, space)
        return _act(q,space,body,role)


def _act(q, space, body, role):
    action = body.action
    trail = expense_view.visible(q, space, body.claim_no).get(body.claim_no)
    if not trail:
        raise WorkspaceError("本企业未找到该费用申请", 404)
    event = trail[-1]
    if event["version"] != body.version or event["status"] not in ("pending", "approved"):
        raise WorkspaceError("报销已处理，请刷新", 409)
    if action == "withdraw":
        if space.actor != event["submitter"]:
            raise WorkspaceError("只能撤回本人申请", 403)
        return _append(q, space, event, action, "withdrawn", body.note)
    if (action == "register") != (event["status"] == "approved"):
        raise WorkspaceError("当前审批步骤不允许该操作", 409)
    if role == "approver" and space.actor != event["reviewers"][event["step"]]:
        raise WorkspaceError("仅限当前指定审批人", 403)
    if space.actor == event["submitter"] or (action == "register" and space.actor in event["reviewers"]):
        raise WorkspaceError("经办、审批和登记须由不同成员执行",403)
    cfg = approvals._policy(q, space.owner)
    if not cfg or cfg["version"] != event["policy_version"]:
        raise WorkspaceError("审批规则已更新，请撤回重提", 409)
    for actor, version in event["members"].items():
        expected = "operator" if actor == event["submitter"] else "approver"
        if approvals._member(q, space.owner, actor, expected) != version:
            raise WorkspaceError("成员已变化，请撤回重提", 409)
    policy = scopes.policy(q,space.owner)
    if policy:
        dep, project = event["claim"]["department"], event["claim"].get("project")
        for actor, member_version in event["members"].items():
            rights = scopes.access(policy,actor,member_version)
            if not rights.enterprise and (not policy.known(dep,project) or not rights.permits(dep,project)):
                raise WorkspaceError("参与人授权已变化，请撤回重提",409)
    if action == "reject":
        if not body.note:
            raise WorkspaceError("请填写驳回原因")
        return _append(q, space, event, action, "rejected", body.note)
    row, review = _check(q, space, Claim.model_validate(event["claim"]), date.today())
    if review["items"] != event["review"]["items"] or review["warnings"] != event["review"]["warnings"]:
        raise WorkspaceError("预算归属或风险已变化，请撤回重提", 409)
    if action == "approve":
        event["step"] += 1
        status = "approved" if event["step"] == len(event["reviewers"]) else "pending"
    else:
        item = OpenItem(direction="payable", counterparty="员工-"+event["submitter"],
            source_type="payment_request", source_ref=row.request_no, original_amount=row.amount,
            issued_on=row.paid_on, due_on=row.paid_on, batch_id="expense", note="费用报销 "+body.claim_no)
        event["item_id"] = payables.add_item(q, space.owner, item)
        event["registered_on"] = row.paid_on.isoformat()
        event["registration_review"] = review
        budgets.hold_for_ledger(q, space, row, review, row.request_no, expense=True)
        status = "registered"
    return _append(q, space, event, action, status, body.note)


def decide_batch(space, body: Batch):
    """A receipt is valid only for this actor, membership and policy version."""
    approvals._require(space, "approver")
    with enterprise_write(space, "expense_batch") as (space, q):
        _, rights = scopes.current(q, space, "expense_batch")
        if rights.version != body.scope_version:
            raise WorkspaceError("授权已更新，请重新核对本批",409)
        for decision in body.decisions:
            if not expense_view.visible(q,space,decision.claim_no):
                raise WorkspaceError("未找到费用单据",404)
        key = _digest(body.idempotency_key)
        signature = request_fingerprint(space, body)
        previous = q("SELECT request_digest,result FROM sg_expense_batches "
                     "WHERE owner=? AND actor=? AND key_digest=?", (space.owner,space.actor,key)).fetchone()
        if previous:
            if previous[0] != signature:
                raise WorkspaceError("复用请求与原批次不一致",409)
            return dict(duplicate=True,decisions=json.loads(previous[1]))
        results = []
        for decision in body.decisions:
            event = _act(q, space, decision, "approver")
            results.append({k:event[k] for k in ("claim_no","version","action","status")})
        q("INSERT INTO sg_expense_batches VALUES (?,?,?,?,?)",
          (space.owner,space.actor,key,signature,json.dumps(results)))
        return dict(duplicate=False, decisions=results)
