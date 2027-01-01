"""Session-bound, read-only streamed runs for the local interview app."""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
import json
import secrets
from threading import RLock
from time import perf_counter_ns

from fastapi import Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..agent.governance import Capability, CapabilitySet, Governor, PoolBudget
from ..agent.harness import ToolRegistry, ToolSpec
from . import studio_queries as queries
from .studio_data import DEPTS, scoped
from .studio_plan import Declined, Plan, TOOLS, route
from .workspace import WorkspaceError


class Ask(BaseModel):
    model_config=ConfigDict(frozen=True,strict=True,extra="forbid")
    question: str = Field(min_length=1,max_length=300)
    revision: int = Field(ge=1)
    dept: str = Field(default="",max_length=16)
    previous: str | None = Field(None,pattern="^[a-f0-9]{24}$")

    @field_validator("question")
    @classmethod
    def valid_question(cls, value):
        if not value.strip():
            raise ValueError("请输入问题。")
        return value.strip()


@dataclass(frozen=True)
class Turn:
    version: int
    role: str
    area: str
    plan: Plan
    facts: tuple


class Conversation:
    def __init__(self):
        self.turns=OrderedDict()
        self.activity=deque(maxlen=20)
        self.lock=RLock()

    def lookup(self, run):
        with self.lock:
            return self.turns.get(run)

    def record(self, audit, turn=None):
        with self.lock:
            self.activity.appendleft(audit)
            if turn:
                self.turns[audit["run"]]=turn
                if len(self.turns)>20:
                    self.turns.popitem(last=False)


def elapsed(start):
    return (perf_counter_ns()-start)//1_000_000


def execute(body, data, role, history, valid):
    """Only structured public execution events are emitted, never raw input or tool argument logs."""
    run=secrets.token_hex(12)
    started=perf_counter_ns()
    seq=0
    gov=None
    keys=[]
    def event(name,**fields):
        nonlocal seq
        seq+=1
        return json.dumps(dict(run=run,seq=seq,event=name,**fields),ensure_ascii=False)+"\n"

    def end(status,turn=None):
        calls=gov.incurred_cost()["calls"] if gov else 0
        stats=dict(calls=calls,elapsed_ms=elapsed(started),model_calls=0,tokens=0,cost="0.00")
        history.record(dict(run=run,role=role,revision=body.revision,status=status,tools=keys.copy(),**stats),turn)
        return stats

    try:
        previous=history.lookup(body.previous) if body.previous else None
        if body.previous and (not previous or previous.role!=role or previous.version!=body.revision or
                              previous.area!=body.dept):
            raise Declined("上次引用已失效，请使用当前范围重新提问。")
        plan=route(body.question,body.dept,previous.plan if previous else None)
        registry=ToolRegistry()
        selection=scoped(data,plan.dept)
        for key in plan.tools:
            def invoke(reader=queries.READERS[key]):
                return reader(selection,plan)
            registry.register(ToolSpec(key,TOOLS[key],read_only=True),invoke)
        gov=Governor(registry,CapabilitySet([Capability(role,frozenset(plan.tools))]),
                     budget=PoolBudget(max_calls=5,max_tokens=0))
        token=gov.issue(role)
        yield event("plan",scope=plan.scope,version=body.revision,role=role,
                    tools=[dict(key=k,label=TOOLS[k]) for k in plan.tools],followup=plan.followup)
        measures=[]
        facts=[]
        for key in plan.tools:
            if not valid():
                raise WorkspaceError("状态发生变化",409)
            yield event("start",key=key)
            keys.append(key)
            values=gov.call(token,key)
            trace=gov.recorder.records[-1]
            for item in values:
                f=item.fact(plan,body.revision,key,run)
                facts.append(f.model_dump(mode="json")|{"count":len(item.rows),"estimate":item.estimate})
            measures.extend(values)
            yield event("finish",key=key,elapsed_ms=int(trace.elapsed_ms),
                        records=len({r.ref for m in values for r in m.rows}),outputs=len(values),
                        result_id=trace.result_hash)
        if not queries.verify(selection,plan,measures):
            raise ValueError("reconciliation")
        summary, assumptions=queries.describe(plan,measures)
        yield event("verified",metrics=len(facts))
        if not valid():
            raise WorkspaceError("版本或会话已变化",409)
        turn=Turn(body.revision,role,body.dept,plan,tuple(facts))
        yield event("answer",summary=summary,assumptions=assumptions,facts=facts,scope=plan.scope,
                    followup=plan.followup,**end("answer",turn))
    except Declined as exc:
        yield event("refused",reason=str(exc),**end("refused"))
    except WorkspaceError:
        yield event("error",reason="岗位、数据或会话已更改，本次未出具结果。请刷新。",**end("error"))
    except Exception:
        yield event("error",reason="工具执行或数据核验失败，已停止。请刷新后重试。",**end("error"))


def install(router,store,session,resolve,clear):
    @router.post("/ask")
    def ask(request:Request,body:Ask,current=Depends(session)):
        if body.dept and body.dept not in DEPTS:
            raise WorkspaceError("部门无效。")
        _,data=store.snapshot(body.revision)
        history=resolve(request,current)
        def valid():
            store.snapshot(body.revision)
            return resolve(request,current) is history
        return StreamingResponse(execute(body,data,current,history,valid),media_type="application/x-ndjson",
                                 headers={"X-Accel-Buffering":"no","Cache-Control":"no-store"})

    @router.get("/activity")
    def activity(request:Request,current=Depends(session)):
        history=resolve(request,current)
        with history.lock:
            return {"items":list(history.activity)}

    @router.post("/forget")
    def forget(request:Request,current=Depends(session)):
        clear(request,current)
        return dict(cleared=True)

    @router.get("/proof/{run}/{key}")
    def proof(request:Request,run:str,key:str,page:int=1,current=Depends(session)):
        if not 1<=page<=500:
            raise WorkspaceError("无效的页码。")
        history=resolve(request,current)
        turn=history.lookup(run)
        fact=next((f for f in turn.facts if f["metric_key"]==key),None) if turn else None
        if not fact or turn.role!=current:
            raise WorkspaceError("引用不存在，请重新提问。",404)
        _,data=store.snapshot(turn.version)
        service=fact["source_service"]
        if service not in turn.plan.tools:
            raise WorkspaceError("工具未授权。",403)
        values=queries.READERS[service](scoped(data,turn.plan.dept),turn.plan)
        found=next((v for v in values if v.key==key),None)
        if not found or found.fact(turn.plan,turn.version,service,run).evidence_digest!=fact["evidence_digest"]:
            raise WorkspaceError("证据复算不符，已拒绝显示。",409)
        store.snapshot(turn.version)
        if resolve(request,current) is not history:
            raise WorkspaceError("会话已变化。",409)
        start=(page-1)*25
        return dict(value=fact["value"],digest=fact["evidence_digest"],count=len(found.rows),
                    page=page,rows=[r.public() for r in found.rows[start:start+25]])
