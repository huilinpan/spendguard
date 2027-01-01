"""Append-only payment rehearsals. This module has no access to a posting or bank interface."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import re
import secrets
from typing import Literal

from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..sensitive import private_text
from . import approvals
from . import studio_data as book
from .workspace import WorkspaceError

OWNERS = {"review":"approver","returned":"operator","elevated":"admin","checked":"cashier"}
STATE_LABELS = {"review":"待初审","returned":"待补件","elevated":"待加签","checked":"待出纳核对",
                "withdrawn":"已撤回","rejected":"已驳回","closed":"已归档"}
ACTION_LABELS = {"submit":"发起申请","return":"退回补件","resubmit":"补件重提","withdraw":"撤回",
                 "approve":"复核通过","reject":"驳回","finish":"核对归档"}
POLICY = {"reviewers":["approver","admin"],"threshold":book.money(book.LINE),"elevate_risk":True}
MAX_CASES = 20
MAX_EVENTS = 40


class Strict(BaseModel):
    model_config=ConfigDict(strict=True,frozen=True,extra="forbid")


class Amounts(Strict):
    contract: str = Field(min_length=1,max_length=20)
    invoice: str = Field(min_length=1,max_length=10)
    first: str = Field(min_length=1,max_length=10)
    second: str = Field(min_length=1,max_length=10)
    third: str = Field(min_length=1,max_length=10)


class Operation(Strict):
    revision: int = Field(ge=1)
    stamp: str = Field(pattern="^[a-f0-9]{32}$")
    action: Literal["submit","return","resubmit","withdraw","approve","reject","finish"]
    note: str = Field(min_length=1,max_length=180)
    case: str | None = Field(default=None,pattern="^SP-[A-F0-9]{16}$")
    version: int | None = Field(default=None,ge=1)
    payment: Amounts | None = None
    material: str | None = Field(default=None,pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{1,39}$")
    third: str | None = Field(default=None,max_length=10)

    @field_validator("note","material")
    @classmethod
    def safe(cls,value):
        if value is not None and (not value.strip() or private_text(value) or re.search(
                r"[\x00-\x1f\x7f<>\u202a-\u202e\u2066-\u2069]|\d{12,}",value)):
            raise ValueError("请填写简短的合成说明或凭据编号，不含账号或凭证。")
        return value.strip() if value is not None else None


class Clear(Strict):
    stamp: str = Field(pattern="^[a-f0-9]{32}$")
    revision: int = Field(ge=1)
    confirm: bool


def fingerprint(payload):
    return sha256(json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True,slots=True)
class Event:
    version: int
    role: str
    action: str
    state: str
    recorded_at: str
    note: str
    amount: str
    material: str | None
    assessment_hash: str
    hits: tuple[str,...]
    total: str


@dataclass(frozen=True,slots=True)
class Case:
    id: str
    revision: int
    payment: Amounts
    events: tuple[Event,...]

    @property
    def state(self):
        return self.events[-1].state

    @property
    def elevated(self):
        # Resubmitting a lower amount never erases the need for a second review.
        return any(len(approvals.route(POLICY,Decimal(e.amount),bool(e.hits)))>1 for e in self.events)

    @property
    def blocker(self):
        if "excess" in self.events[-1].hits:
            return "超出发票余额。请退回补件并调低本次申请，或驳回。"
        if self.elevated and not any(e.material for e in self.events):
            return "达线或存在风险。请先退回补件，要求经办人提交授权或说明编号。"
        return ""

    def actions(self,role):
        if role=="operator" and self.state in ("review","elevated","returned"):
            return (["resubmit"] if self.state=="returned" else [])+["withdraw"]
        if OWNERS.get(self.state)!=role:
            return []
        if self.state=="checked":
            return ["finish"]
        returns=["return"] if len(self.events)<MAX_EVENTS-4 else []
        return ([] if self.blocker else ["approve"])+returns+["reject"]


def assessed(data,payment):
    decision=book.exercise(data,payment.model_dump())
    values={k:book.money(Decimal(getattr(payment,k))) for k in book.FIELDS}
    return payment.model_copy(update=values),decision


def describe(case,data,role=None):
    _,assessment=assessed(data,case.payment)
    if fingerprint(assessment)!=case.events[-1].assessment_hash:
        raise WorkspaceError("核对依据发生变化，请重新开始。",409)
    view=dict(id=case.id,revision=case.revision,version=len(case.events),state=case.state,
              owner=OWNERS.get(case.state),payment=case.payment.model_dump(),assessment=assessment,
              elevated=case.elevated,blocker=case.blocker if case.state=="review" else "",
              latest=asdict(case.events[-1]))
    if role:
        view["actions"]=case.actions(role)
    return view


def updated(old,op,role,data,now,identifier):
    if op.action=="submit":
        if role!="operator":
            raise WorkspaceError("只有经办人可发起申请。",403)
        if not op.payment or any(x is not None for x in (op.version,op.case,op.material,op.third)):
            raise WorkspaceError("请核对新申请字段。")
        events=()
        payment=op.payment
        state="review"
    else:
        if old is None:
            raise WorkspaceError("找不到本会话的申请。",404)
        events=old.events
        if len(events)!=op.version:
            raise WorkspaceError("申请已更新，请刷新后再操作。",409)
        if old.state not in OWNERS:
            raise WorkspaceError("流程已经结束。",409)
        if role==OWNERS[old.state] and len(events)>=MAX_EVENTS-4 and op.action=="return":
            raise WorkspaceError("补件轮次已到上限，请驳回或撤回后重新开始。",409)
        if op.action not in old.actions(role):
            if role==OWNERS[old.state] and op.action=="approve" and old.blocker:
                raise WorkspaceError(old.blocker,409)
            raise WorkspaceError("当前岗位或环节不允许此操作。",403)
        if op.payment is not None or op.action!="resubmit" and (op.material is not None or op.third is not None):
            raise WorkspaceError("不能更换原申请或改写付款历史。")
        payment=old.payment
        if op.action=="resubmit":
            if not op.material or not op.third:
                raise WorkspaceError("请提交补件编号和本次金额。")
            if any(e.material and e.material.casefold()==op.material.casefold() for e in events):
                raise WorkspaceError("请提供新的补件编号。")
            payment=payment.model_copy(update={"third":op.third})
            state="review"
        elif op.action=="approve":
            state="elevated" if old.state=="review" and old.elevated else "checked"
        else:
            state={"return":"returned","reject":"rejected","withdraw":"withdrawn","finish":"closed"}[op.action]
    payment,decision=assessed(data,payment)
    event=Event(len(events)+1,role,op.action,state,now,op.note,payment.third,op.material,
                fingerprint(decision),tuple(decision["hits"]),decision["total"])
    return Case(identifier,op.revision,payment,events+(event,))


def verified_report(case,data,roles):
    """Re-evaluate every historical amount and permission before exposing a report."""
    replay=None
    for event in case.events:
        args=dict(action=event.action,revision=case.revision,stamp="0"*32,note=event.note)
        if replay is None:
            args["payment"]=case.payment.model_copy(update={"third":event.amount})
        else:
            args.update(case=case.id,version=len(replay.events))
            if event.action=="resubmit":
                args.update(material=event.material,third=event.amount)
        replay=updated(replay,Operation(**args),event.role,data,event.recorded_at,case.id)
        if replay.events[-1]!=event:
            raise WorkspaceError("历史与规则复算不一致，未生成报告。",409)
    if replay!=case:
        raise WorkspaceError("申请与历史不一致，未生成报告。",409)
    body=dict(simulated=True,paid=False,company=book.COMPANY,currency="CNY",as_of=book.AS_OF.isoformat(),
              scope="本机流程演练，未付款、未记账。补件编号仅为演示引用，未验真。",
              threshold=book.money(book.LINE),window_days=book.DAYS,case=describe(case,data),
              roles=roles,states=STATE_LABELS,actions=ACTION_LABELS,events=[asdict(e) for e in case.events])
    return body|dict(digest=fingerprint(body))


class Sandbox:
    """One cookie, one revision, no persistent storage."""
    def __init__(self,revision):
        self.revision=revision
        self.cases={}
        self.rotate()

    def rotate(self):
        self.stamp=secrets.token_hex(16)

    def require(self,body):
        if self.revision!=body.revision or body.stamp!=self.stamp:
            raise WorkspaceError("岗位、数据或流程有变化，请刷新。",409)

    def view(self,data,role):
        return dict(stamp=self.stamp,revision=self.revision,role=role,can_submit=role=="operator",
                    cases=[describe(c,data,role) for c in reversed(self.cases.values())],
                    states=STATE_LABELS,actions=ACTION_LABELS,limit=MAX_CASES)

    def prepare(self,op,data,role):
        self.require(op)
        old=self.cases.get(op.case)
        if old:
            describe(old,data)
        candidate=updated(old,op,role,data,datetime.now(timezone.utc).isoformat(),
                          old.id if old else "SP-"+secrets.token_hex(8).upper())
        if not old:
            if len(self.cases)>=MAX_CASES:
                raise WorkspaceError("本会话已满，请先导出报告并清空流程。",409)
            if any(c.payment.contract==candidate.payment.contract and c.state in OWNERS for c in self.cases.values()):
                raise WorkspaceError("该合同已有未结束的演练，请打开原申请。",409)
        return candidate


def install(router,session,access,roles):
    @router.get("/flows")
    def dashboard(request:Request,current=Depends(session)):
        with access(request,current) as (board,data):
            return board.view(data,current)

    @router.post("/flows")
    def apply(request:Request,body:Operation,current=Depends(session)):
        with access(request,current) as (board,data):
            item=board.prepare(body,data,current)
            view=describe(item,data,current)
            board.cases[item.id]=item
            board.rotate()
            return {"case":view}

    @router.get("/flows/{case_id}/report")
    def report(request:Request,case_id:str,version:int,revision:int,current=Depends(session)):
        with access(request,current) as (board,data):
            item=board.cases.get(case_id)
            if not item:
                raise WorkspaceError("本会话中未找到申请。",404)
            if len(item.events)!=version or item.revision!=revision:
                raise WorkspaceError("申请版本已更新，请重新查看。",409)
            return verified_report(item,data,roles)

    @router.post("/flows/clear")
    def clear(request:Request,body:Clear,current=Depends(session)):
        with access(request,current) as (board,_):
            board.require(body)
            if current!="admin":
                raise WorkspaceError("仅演示管理员可以清空本会话流程。",403)
            if not body.confirm:
                raise WorkspaceError("请确认清空。")
            board.cases.clear()
            board.rotate()
            return {"cleared":True}
