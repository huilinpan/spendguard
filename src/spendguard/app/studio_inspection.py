"""Review one isolated payment book. Never stage or post a transaction."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256

from ..contracts import Contract, History, Money, PaidRecord, Party, PaymentRequest, normalize_party_name
from ..contracts.money import ZERO
from ..match.engine import assess_split_payment, default_config
from ..match.split import SplitRequest
from .studio_data import DAYS, LINE, money
from .workspace import WorkspaceError


@dataclass(frozen=True,slots=True)
class Entry:
    row: int
    ref: str
    contract: str
    invoice: str
    party: str
    day: date
    status: str
    amount: Decimal
    face: Decimal | None

    @classmethod
    def read(cls,r):
        return cls(r["row"],r["ref"],r["contract"],r["invoice"],r["party"],
                   date.fromisoformat(r["day"]),r["status"],Decimal(r["amount"]),
                   Decimal(r["face"]) if "face" in r else None)

    @property
    def identity(self):
        return self.contract,self.ref

    @property
    def rank(self):
        return ({"已付":2,"在途":1,"待审":0}[self.status],self.day,-self.row)

    def record(self):
        return PaidRecord(invoice_no=self.invoice, paid_on=self.day, amount=Money.of(self.amount),
                          status="paid" if self.status=="已付" else "in_flight", request_no=self.ref,
                          supplier=self.party,contract_no=self.contract)


RULES={
    "replay":("重复记录","对照原始申请与导出批次。重复行未再计入金额。"),
    "large":("单笔达线","核对审批层级与授权记录。"),
    "split":("疑似拆单","核对同一供应商在窗口内的其他合同和审批依据。"),
    "excess":("超票面金额","核对票面、既有付款和在途申请，暂缓新增付款。"),
    "duplicate":("疑似重复付款","核查是否分期、冲销或重复发起，勿仅凭金额判定。"),
}
CONFIG=default_config().model_copy(update={"split_approval_line":LINE,"split_window_days":DAYS})


def split(entry,history):
    # Only the supplier and currency of the contract enter this rule. No contract limit is inferred.
    origin=dict(issued_on=entry.day,source_hash=sha256(repr(entry).encode()).hexdigest())
    contract=Contract(**origin,doc_id=entry.contract,contract_no=entry.contract,supplier=Party(name=entry.party),
                      buyer=Party(name="本次导入"),signed_on=entry.day,effective_from=entry.day,total_amount=Money.of(ZERO))
    request=PaymentRequest(**origin,doc_id=entry.ref,request_no=entry.ref,submitted_on=entry.day,
                           contract_no=entry.contract,requested_amount=Money.of(entry.amount),invoice_nos=(entry.invoice,))
    window,hits=assess_split_payment(SplitRequest(entry.day,contract,request),History(records=history),CONFIG)
    if window.issues or window.unidentified:
        raise WorkspaceError("拆单来源无法归属，已停止查账。")
    return window,bool(hits)


def audit(rows):
    entries=[Entry.read(r) for r in rows]
    groups=defaultdict(list)
    for entry in entries:
        groups[entry.identity].append(entry)
    chosen={key:max(group,key=lambda e:e.rank) for key,group in groups.items()}
    selected={e.row:e for e in chosen.values()}
    sources={e.row:e for e in entries}
    findings=[]

    def flag(key,item,detail,other):
        title,action=RULES[key]
        findings.append(dict(key=key,row=item.row,title=title,detail=detail,action=action,
                             sources=sorted({item.row,*(e.row for e in other)})))

    snapshots={}
    for group in groups.values():
        for entry in group:
            snapshot=(entry.identity,entry.day,entry.status)
            first=snapshots.setdefault(snapshot,entry)
            if entry!=first:
                flag("replay",entry,f"与第 {first.row} 行为同一合同、申请、日期和状态，仅保留一个快照。",[first])
    history=defaultdict(dict)
    paid_records={e.row:e.record() for e in entries if e.status!="待审"}
    for item in sorted(entries,key=lambda e:(e.day,e.row)):
        # A later paid snapshot must not mask the in-flight snapshot on an earlier review date.
        visible=history[normalize_party_name(item.party)]
        if item.row in selected:
            prior=[e for key,e in visible.items() if key!=item.identity]
            same=[e for e in prior if e.invoice==item.invoice]
            repeated=[e for e in same if e.amount==item.amount]
            if repeated:
                flag("duplicate",item,"同一供应商、发票和金额出现不同申请，单笔 "+money(item.amount)+" 元。",repeated)
            if item.face is not None:
                paid=sum((e.amount for e in same if e.status=="已付"),ZERO)
                pending=sum((e.amount for e in same if e.status=="在途"),ZERO)
                excess=paid+pending+item.amount-item.face
                if excess>ZERO:
                    flag("excess",item,f"已付 {money(paid)} ＋ 在途 {money(pending)} ＋ 本次 {money(item.amount)}"
                         f" − 票面 {money(item.face)} ＝ 超出 {money(excess)} 元。",same)
            if item.amount>=LINE:
                flag("large",item,f"本次 {money(item.amount)} 元，达到 {money(LINE)} 元审批线。",[])
            elif prior:
                window,hit=split(item,tuple(paid_records[e.row] for e in prior))
                if hit:
                    paid=window.subtotal("paid")
                    pending=window.subtotal("in_flight")
                    contributors=[visible[(r.contract_no,r.request_no)] for r in window.records]
                    flag("split",item,f"同一供应商 {DAYS} 天窗口，已付 {money(paid)} ＋ 在途 {money(pending)}"
                         f" ＋ 本次 {money(item.amount)} ＝ {money(paid+pending+item.amount)} 元。"
                         f"审批线 {money(LINE)} 元，单笔达线的历史付款不参与。",contributors)
        if item.status!="待审" and (item.identity not in visible or item.rank>visible[item.identity].rank):
            visible[item.identity]=item

    for row in rows:
        row["counted"]=chosen[sources[row["row"]].identity].row
    def subtotal(status):
        return money(sum((e.amount for e in selected.values() if e.status==status),ZERO))
    affected={f["row"] for f in findings if f["key"]!="replay"}
    summary=dict(unique=len(selected),paid=subtotal("已付"),pending=subtotal("在途"),
                 requested=subtotal("待审"),affected=len(affected),
                 exposure=money(sum((selected[n].amount for n in affected),ZERO)),
                 face_checked=entries[0].face is not None)
    findings.sort(key=lambda f:(f["key"]=="replay",-sources[f["row"]].amount,f["row"],f["key"]))
    return dict(summary=summary,findings=findings)
