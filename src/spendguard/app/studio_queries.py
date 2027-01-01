"""Read-only interview tools. Compute each fact from traceable immutable rows."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json

from ..contracts.assistant_v53 import VerifiableFact
from ..contracts.money import q2, ZERO
from .studio_data import Row, money, KINDS, DEPTS
from .studio_plan import Plan


@dataclass(frozen=True)
class Measure:
    key: str
    label: str
    formula: str
    value: Decimal | int
    rows: tuple[Row, ...]
    estimate: bool = False

    def fact(self, plan: Plan, version: int, service: str, run: str):
        unit = "笔" if type(self.value) is int else "CNY"
        value = str(self.value) if unit=="笔" else money(self.value)
        digest = sha256()
        for line in (service,self.key,value,self.formula,str(version),plan.scope):
            digest.update(line.encode()+b"\n")
        for row in self.rows:
            digest.update(json.dumps(row.public(),sort_keys=True,ensure_ascii=False).encode()+b"\n")
        return VerifiableFact(fact_id=run+"-"+self.key,metric_key=self.key,label=self.label,value=value,
            unit=unit,scope_label=plan.scope,source_service=service,source_version=str(version),
            as_of=date(2026,plan.month,28 if plan.month==2 else 30 if plan.month in (4,6,9,11) else 31),
            recompute_formula=self.formula,recompute_path=f"/api/studio/proof/{run}/{self.key}",
            evidence_digest=digest.hexdigest())


def total(rows):
    return sum((r.amount for r in rows),ZERO)


def metric(key,label,formula,rows):
    return Measure(key,label,formula,total(rows),rows)


def period(rows,end,span=1):
    return tuple(r for r in rows if end-span<int(r.day[5:7])<=end)


def cash(data, plan):
    rows = data["opening"]+period(data["flows"],plan.month,plan.month)
    return (metric("cash","期末资金","期初资金 ＋ 截至月末全部回款 − 全部已付。支出行带负号",rows),)


def flows(data, plan):
    rows = period(data["flows"],plan.month,3 if "forecast" in plan.tools else plan.span)
    inc = tuple(r for r in rows if r.amount>0)
    cost = tuple(r for r in rows if r.amount<0)
    label = "近三月" if "forecast" in plan.tools else ""
    return (metric("income",label+"回款","所选期间正向资金流水合计",inc),
            Measure("cost",label+"支出","所选期间负向流水合计的绝对值",-total(cost),cost),
            metric("net",label+"净流入","同期实收 − 实付，不代表利润",rows))


def ar(data, plan):
    return (metric("ar","应收余额","尚未回款的应收单据合计",data["ar"]),)


def ap(data, plan):
    return (metric("ap","应付余额","各发票票面减去已付，再汇总未付余额。含在途",data["ap"]),)


def pending(data, plan):
    return (metric("pending","在途申请","状态为在途的申请合计，尚未扣减期末资金",data["pending"]),)


def risks(data, plan):
    rows = period(data["risks"],plan.month,plan.span)
    if plan.category:
        rows = tuple(r for r in rows if r.category==plan.category)
    rows = tuple(sorted(rows,key=lambda r:(-r.amount,r.ref)))
    label = KINDS.get(plan.category,"待复核申请")
    return (Measure("risks",label,"按待复核申请去重计数，按主要原因分类",len(rows),rows),
            metric("flagged","关联申请金额","待复核的本次申请金额合计，按金额降序，非损失额",rows))


def budget(data, plan):
    limit, used = data["budget"],data["spend"]
    return (metric("budget","年度预算","选定范围年度预算合计",limit),
            metric("spend","预算占用","年度已付 ＋ 在途，不含待复核",used),
            Measure("remaining","预算余额","年度预算 − 已付 − 在途",total(limit)-total(used),limit+used))


def compare(data, plan):
    current, previous = [tuple(r for r in period(data["flows"],n) if r.amount<0)
                         for n in (plan.month,plan.month-1)]
    return (Measure("previous_cost","上月支出","上一月采购支出绝对值",-total(previous),previous),
            Measure("delta","环比差额","本月实付 − 上月实付",total(previous)-total(current),current+previous))


def top(data, plan):
    rows = period(data["flows"],plan.month,plan.span)
    costs = {d:tuple(r for r in rows if r.amount<0 and r.dept==d) for d in DEPTS}
    best = min(costs,key=lambda d:total(costs[d]))
    return (Measure("top_cost",best+"支出","按部门汇总实付取最高值，并列时按部门清单顺序取首个",
                    -total(costs[best]),costs[best]),)


def forecast(data, plan):
    incoming,outgoing,_ = flows(data,plan)
    balance, = cash(data,plan)
    projected_income=q2(incoming.value*30*(100-plan.decrease)/9200)
    projected_cost=q2(outgoing.value*30/92)
    return (Measure("expected_in","预计回款",f"近三月实收 × 30 ÷ 92 × (1 − {plan.decrease}%)，四舍五入到分",
                    projected_income,incoming.rows,True),
            Measure("expected_out","预计支出","近三月实付 × 30 ÷ 92，四舍五入到分",
                    projected_cost,outgoing.rows,True),
            Measure("projected","预计期末资金","期末资金 ＋ 预计回款 − 预计支出。依据含期初及年内流水",
                    balance.value+projected_income-projected_cost,balance.rows,True))


READERS = {f.__name__:f for f in (cash,flows,ar,ap,pending,risks,budget,compare,forecast,top)}


OUTPUTS = {
    "cash": ("cash",), "flows": ("income","cost","net"), "ar": ("ar",), "ap": ("ap",),
    "pending": ("pending",), "risks": ("risks","flagged"), "budget": ("budget","spend","remaining"),
    "top": ("top_cost",), "compare": ("previous_cost","delta"),
    "forecast": ("expected_in","expected_out","projected"),
}


def verify(data, plan, values):
    """Reconcile independently against source records before releasing any answer."""
    if tuple(m.key for m in values)!=tuple(k for tool in plan.tools for k in OUTPUTS[tool]):
        return False
    v={m.key:m.value for m in values}
    evidence={m.key:m.rows for m in values}
    for key in ("ar","ap","pending","spend","budget"):
        if key in v and (evidence[key]!=data[key] or v[key]!=total(evidence[key])):
            return False
    rows=period(data["flows"],plan.month,plan.month)
    if "cash" in v:
        if evidence["cash"]!=data["opening"]+rows or v["cash"]!=total(data["opening"])+total(rows):
            return False
    if "flows" in plan.tools:
        span=3 if "forecast" in plan.tools else plan.span
        flow_rows=period(data["flows"],plan.month,span)
        if (evidence["net"]!=flow_rows or evidence["cost"]!=tuple(r for r in flow_rows if r.amount<0)
                or evidence["income"]!=tuple(r for r in flow_rows if r.amount>0)):
            return False
        paid=total(r for r in period(data["payments"],plan.month,span) if r.status=="已付")
        received=total(r for r in period(data["receivables"],plan.month,span) if r.status=="已收")
        if (received,paid,received-paid)!=(v["income"],v["cost"],v["net"]):
            return False
    if "top" in plan.tools:
        amounts=dict.fromkeys(DEPTS,ZERO)
        for r in period(data["payments"],plan.month,plan.span):
            if r.status=="已付":
                amounts[r.dept]+=r.amount
        best=max(amounts,key=amounts.get)
        winner=next(m for m in values if m.key=="top_cost")
        if winner.value!=amounts[best] or any(row.dept!=best for row in winner.rows):
            return False
    if "compare" in plan.tools:
        prior=total(r for r in period(data["payments"],plan.month-1) if r.status=="已付")
        if prior!=v["previous_cost"] or v["delta"]!=v["cost"]-prior:
            return False
    if "budget" in v:
        actual=total(r for r in data["payments"] if r.status!="待复核")
        if actual!=v["spend"] or total(data["budget"])-actual!=v["remaining"]:
            return False
    if "risks" in v:
        payments={r.ref:r for r in data["payments"] if r.status=="待复核"}
        risk_rows=next(m.rows for m in values if m.key=="risks")
        expected={r.ref:r for r in period(data["risks"],plan.month,plan.span)
                  if not plan.category or r.category==plan.category}
        if (expected!={r.ref:r for r in risk_rows} or len(risk_rows)!=len(expected)
                or evidence["flagged"]!=risk_rows):
            return False
        if len({r.links[-1] for r in risk_rows})!=v["risks"] or total(payments[r.links[-1]] for r in risk_rows)!=v["flagged"]:
            return False
    if "ap" in v and v["ap"]!=total(data["invoices"])-total(r for r in data["payments"] if r.status=="已付"):
        return False
    if "ar" in v and v["ar"]!=total(data["receivables"])-total(r for r in data["flows"] if r.amount>0):
        return False
    if "pending" in v and v["pending"]!=total(r for r in data["payments"] if r.status=="在途"):
        return False
    if "forecast" in plan.tools:
        income=q2(v["income"]*(100-plan.decrease)*30/9200)
        cost=q2(v["cost"]*30/92)
        if (v["expected_in"],v["expected_out"],v["projected"])!=(income,cost,v["cash"]+income-cost):
            return False
    return len(v)==len(values) and bool(values)


def describe(plan, measures):
    v={m.key:m.value for m in measures}
    def fmt(key):
        return format(v[key],",.2f")
    if "projected" in v:
        status="预计期末有缺口" if v["projected"]<0 else "预计期末无缺口"
        return (f"30 天预测期末资金 {fmt('projected')} 元，{status}。无法判断期间某一天是否短缺。",
                [f"以 2026 年 10 至 12 月的 92 天实收实付为基准，回款下降 {plan.decrease}%，支出日均不变。",
                 "仅作静态情景估算。应收、应付和在途没有确定收付日，不另行加减。"])
    if "top_cost" in v:
        label=next(m.label for m in measures if m.key=="top_cost")
        return (f"{label}最高，实付 {fmt('top_cost')} 元。全公司同期实付 {fmt('cost')} 元。",[])
    if "delta" in v:
        by_dept=defaultdict(Decimal)
        for r in next(m.rows for m in measures if m.key=="delta"):
            by_dept[r.dept]+= -r.amount if int(r.day[5:7])==plan.month else r.amount
        movement="下降" if v["delta"]<0 else "增加" if v["delta"] else "持平"
        largest=max(by_dept,key=lambda k:abs(by_dept[k]),default="")
        impact=f"{largest}的支出变动绝对额最大（{by_dept[largest]:+,.2f} 元）。" if largest else ""
        return (f"本月支出 {fmt('cost')} 元，上月 {fmt('previous_cost')} 元，环比{movement} {abs(v['delta']):,.2f} 元。"
                +impact+"流水能说明差额来源，无法确认业务原因。",[])
    if "risks" in v:
        rows=measures[0].rows
        if not rows:
            return "所选范围未发现符合条件的待复核记录。不能据此判断没有其他风险。",[]
        return (f"{measures[0].label}共 {len(rows)} 笔，涉及 {len({r.party for r in rows})} 家供应商，"
                f"申请金额合计 {fmt('flagged')} 元。按申请金额排序，前几笔涉及"
                +"、".join(r.party for r in rows[:3])+"。请逐笔复核。",[])
    if "remaining" in v:
        return (f"年度预算 {fmt('budget')} 元，已占用 {fmt('spend')} 元，"
                +("超预算 " if v["remaining"]<0 else "可用 ")+f"{abs(v['remaining']):,.2f} 元。",[])
    if "ap" in v and "cash" in v and "pending" in v and "net" in v:
        return (f"期末资金 {fmt('cash')} 元，本月净流入 {fmt('net')} 元。应付已含 {fmt('pending')} 元在途，无需重复扣减。",[])
    parts=[f"{m.label} {fmt(m.key)} 元" for m in measures]
    return "，".join(parts)+"。"+("应付已含在途，无需重复扣减。" if "ap" in v else ""),[]
