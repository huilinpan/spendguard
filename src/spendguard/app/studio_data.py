"""Deterministic interview company. All source references resolve inside this synthetic book."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
import re

from ..contracts import Contract, History, Money, PaidRecord, Party, PaymentRequest
from ..contracts.money import ZERO, q2
from ..match.engine import assess_split_payment, default_config
from ..match.split import SplitRequest
from .workspace import WorkspaceError

AS_OF = date(2026, 12, 31)
COMPANY = "青屿智造"
DEPTS = ("智能制造", "技术研发", "供应链", "市场营销", "质量管理", "客户服务", "综合管理", "财务管理")
KINDS = {"split": "疑似拆单", "large": "单笔达线", "excess": "超发票余额", "clear": "未命中三项规则"}
LINE = Decimal("50000.00")
DAYS = 30
LIMIT = Decimal("500000.00")
SOURCES = ("departments", "people", "suppliers", "contracts", "invoices", "payments",
           "flows", "receivables", "opening", "budget", "risks")
FIELDS = ("first", "second", "third", "invoice")
START = "2026-01-01"


def money(value):
    return format(q2(value), "f")


@dataclass(frozen=True, slots=True)
class Row:
    ref: str
    day: str
    dept: str
    party: str
    status: str
    amount: Decimal = ZERO
    links: tuple[str, ...] = ()
    detail: str = ""
    category: str = ""

    def public(self):
        return dict(ref=self.ref, day=self.day, dept=self.dept, party=self.party, status=self.status,
                    amount=money(self.amount), links=self.links, detail=self.detail, category=self.category)


def supplier(n):
    prefixes = ("远岚", "星舟", "嘉禾", "长风", "明川", "澄海", "霁云", "百帆", "杉原", "信和")
    trades = ("精工", "新材料", "电子", "工业", "物流", "包装", "科技", "机电", "自动化", "服务")
    return prefixes[(n-1)//10] + trades[(n-1)%10] + "有限公司"


def assess(contract, party, invoice, ids, values):
    """Three-entry exercise. A supplier may only have one exercise in this window."""
    paid, pending, current, gross = values
    issued = date.fromisoformat(START)
    def origin(ref):
        return dict(doc_id=ref, issued_on=issued, source_hash=sha256(ref.encode()).hexdigest())
    c = Contract(**origin(contract), contract_no=contract, supplier=Party(name=party),
                 buyer=Party(name=COMPANY), signed_on=issued, effective_from=issued,
                 total_amount=Money.of(LIMIT))
    p = PaymentRequest(**origin(ids[2]), request_no=ids[2], submitted_on=AS_OF, contract_no=contract,
                       requested_amount=Money.of(current), invoice_nos=(invoice,))
    hist = History(records=tuple(
        PaidRecord(request_no=ids[n], paid_on=date(2026, 12, 29+n), status=status,
                   contract_no=contract, supplier=party, invoice_no=invoice, amount=Money.of(values[n]))
        for n, status in enumerate(("paid", "in_flight"))))
    cfg = default_config().model_copy(update={"split_approval_line": LINE, "split_window_days": DAYS})
    window, findings = assess_split_payment(SplitRequest(AS_OF, c, p), hist, cfg)
    if window.issues or window.unidentified:
        raise WorkspaceError("历史申请无法归属，请检查本机演示数据。", 409)
    total = paid + pending + current
    hits = []
    if total > gross:
        hits.append("excess")
    if current >= LINE:
        hits.append("large")
    if findings:
        hits.append("split")
    kind = hits[0] if hits else "clear"
    detail = f"已付 {money(paid)} ＋ 在途 {money(pending)} ＋ 本次 {money(current)} ＝ {money(total)} 元。"
    if "excess" in hits:
        detail += f"超发票 {invoice} 余额 {money(total-gross)} 元，暂停并核对。"
    if "large" in hits:
        detail += "本次单笔达到审批线，须升级审批。"
    if findings:
        detail += f"同一供应商 {DAYS} 天窗口内小额累计达线，须人工复核审批依据。"
    if not hits:
        detail += "本演练仅检查拆单、单笔达线及发票余额，仍须核对其他材料。"
    return dict(kind=kind, hits=hits, title=KINDS[kind], total=money(total), line=money(LINE),
                excess=money(total-gross if kind=="excess" else current-LINE if kind=="large"
                             else total-LINE if kind=="split" else ZERO),
                detail=detail, refs=ids, supplier=party, evidence=[e for f in findings for e in f.evidence])


def exercise(data, payload):
    contract = next((r for r in data["available"] if r.ref == payload["contract"]), None)
    if contract is None:
        raise WorkspaceError("该供应商已有窗口内记录或未开放，请换选一份演练合同。")
    values = []
    for field in FIELDS:
        s = payload[field]
        if not isinstance(s, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.[0-9]{1,2})?", s) or Decimal(s) <= 0:
            raise WorkspaceError("请输入正金额，整数最多六位，最多两位小数，不加千分位。")
        values.append(q2(Decimal(s)))
    if max(values[:2]) >= LINE:
        raise WorkspaceError("两笔历史申请须低于单笔审批线。")
    if values[0]+values[1] > values[3]:
        raise WorkspaceError("已付与在途已经超过发票金额，请先核对历史。")
    if values[3] > contract.amount - sum(r.amount for r in data["invoices"] if contract.ref in r.links):
        raise WorkspaceError("新增发票超出合同剩余额度。")
    return pack(contract, values)


def pack(contract, values):
    key = contract.ref.split("-")[1]
    invoice = "FP-X"+key
    ids = tuple(f"FK-X{key}-{n}" for n in (1, 2, 3))
    return assess(contract.ref, contract.party, invoice, ids, values) | {"invoice_ref": invoice}


def build(exercises):
    """Recreate base v1 plus validated, versioned exercises. No random values or wall clock."""
    rows = defaultdict(list)
    for k, dept in enumerate(DEPTS, 1):
        rows["departments"].append(Row(f"BM-{k}", START, dept, COMPANY, "部门"))
        rows["opening"].append(Row(f"QC-{k}", START, dept, COMPANY, "期初资金",
                                    Decimal(380000+5700*k), (f"BM-{k}",)))
        rows["budget"].append(Row(f"YS-{k}", START, dept, COMPANY, "年度预算",
                                   Decimal(1310000+35000*k), (f"BM-{k}",)))
    for n in range(50):
        rows["people"].append(Row(f"YG-{n+1:03}", START, DEPTS[n%8], f"演练员工 {n+1:02}",
                                  "在岗", links=(f"BM-{n%8+1}",)))
    for n in range(1,101):
        rows["suppliers"].append(Row(f"GYS-{n:03}", START, DEPTS[(n-1)%8], supplier(n), "供应商"))
    for i in range(200):
        rows["contracts"].append(Row(f"HT-{i+1:03}", START, DEPTS[(i%100)%8], supplier(i%100+1),
                                     "采购合同", LIMIT, (f"GYS-{i%100+1:03}",f"YG-{(i%100)%8+1:03}"),
                                     "年度合成采购框架，按发票分批申请。"))

    def purchase(c, inv, refs, values, dates, decision):
        first, second, third, gross = values
        remaining = gross
        rows["invoices"].append(Row(inv, dates[0], c.dept, c.party, "采购发票", gross, (c.ref,*refs)))
        for index, (ref, day, value) in enumerate(zip(refs, dates, (first, second, third))):
            status = "已付"
            if decision and index:
                status = "待复核" if index==2 and decision["hits"] else "在途"
            flow = "LS-"+ref
            links = (inv,c.ref)
            if status=="已付":
                remaining -= value
                rows["flows"].append(Row(flow, day, c.dept, c.party, "采购支出", -value, (ref,inv)))
                links = (*links,flow)
            rows["payments"].append(Row(ref, day, c.dept, c.party, status, value, links))
        if remaining:
            rows["ap"].append(Row(inv, dates[0], c.dept, c.party, "未付余额", remaining, (c.ref,*refs),
                                  f"票面 {money(gross)} 元，减去已付 {money(gross-remaining)} 元，含在途。"))
        if decision and decision["hits"]:
            rows["risks"].append(Row("FX-"+refs[-1], dates[-1], c.dept, c.party, decision["title"],
                                     third, (inv,c.ref,*refs), decision["detail"], decision["kind"]))

    last = ("2026-12-29","2026-12-30","2026-12-31")
    for i in range(1000):
        c = rows["contracts"][i%200]
        inv = f"FP-{i+1:04}"
        refs = tuple(f"FK-{i*3+n:04}" for n in (1,2,3))
        if i<970:
            m = i%11+1
            dates = tuple(f"2026-{m:02}-{i%19+1+j*3:02}" for j in range(3))
            parts = [q2(Decimal(118000+((i*17239+j*13578)%300000)+m*8300)/100) for j in range(3)]
            purchase(c, inv, refs, (*parts,sum(parts)), dates, None)
        else:
            # Keep a mix of the three review reasons in the most recent work queue.
            category, sequence = (i-970)%3, (i-970)//3
            third = Decimal(sequence*197)
            if category == 0:
                values = (Decimal(20000), Decimal(18000), Decimal(15000)+third, Decimal(65000))
            elif category == 1:
                values = (Decimal(1000), Decimal(2000), Decimal(52000)+third, Decimal(80000))
            else:
                values = (Decimal(1000), Decimal(2000), Decimal("9000.01")+third, Decimal(12000))
            purchase(c, inv, refs, values, last, assess(c.ref, c.party, inv, refs, values))
    # 2,060 collected items create exactly one inbound entry each, 20 remain open.
    for i in range(2080):
        m = i%12+1
        day = f"2026-{m:02}-{1+i%27:02}"
        value = q2(Decimal(240000+(i*95737)%446000+(m%5)*57600)/100)
        dept, buyer = DEPTS[(i+i//12)%8], f"合成客户 {i%86+1:03}"
        ref = f"YSK-{i+1:04}"
        collected = i<2060
        flow = "LS-"+ref
        rows["receivables"].append(Row(ref, day, dept, buyer, "已收" if collected else "待收",
                                       value, (flow,) if collected else ()))
        if collected:
            rows["flows"].append(Row(flow, day, dept, buyer, "客户回款", value, (ref,)))
    # Only suppliers with no other December applications may receive a fresh three-entry scenario.
    used = {r.party for r in rows["payments"] if r.day >= "2026-12-01"}
    rows["available"] = [c for c in rows["contracts"][:100] if c.party not in used]
    for payload in exercises:
        decision = exercise(rows,payload)
        c = next(c for c in rows["available"] if c.ref==payload["contract"])
        purchase(c, decision["invoice_ref"], decision["refs"],
                 tuple(Decimal(payload[k]) for k in FIELDS), last, decision)
        rows["available"].remove(c)
    rows["pending"] = [p for p in rows["payments"] if p.status=="在途"]
    rows["ar"] = [a for a in rows["receivables"] if a.status=="待收"]
    rows["cash"] = rows["opening"] + rows["flows"]
    rows["spend"] = [p for p in rows["payments"] if p.status in ("已付","在途")]
    for k,items in rows.items():
        if k!="available":
            items.sort(key=lambda r:r.day,reverse=True)
    rows["risks"].reverse()  # All outstanding review applications are dated December 31.
    return {k:tuple(v) for k,v in rows.items()}


def totals(data):
    return {k:sum((r.amount for r in items), ZERO) for k,items in data.items()}


def scoped(data, dept):
    if not dept:
        return data
    if dept not in DEPTS:
        raise WorkspaceError("没有这个演示部门。")
    return {k:tuple(r for r in values if r.dept==dept) for k,values in data.items()}


def checks(book):
    sums = totals(book)
    index = {r.ref:r for k in SOURCES for r in book[k]}
    paid = sum((p.amount for p in book["payments"] if p.status=="已付"),ZERO)
    income = sums["receivables"]-sums["ar"]
    return {"references":len(index)==sum(len(book[k]) for k in SOURCES) and
            all(x in index for r in index.values() for x in r.links),
            "payments":paid==-sum((r.amount for r in book["flows"] if r.amount<0),ZERO),
            "cash":sums["cash"]==sums["opening"]+income-paid,
            "payable":sums["ap"]==sums["invoices"]-paid,
            "budget":sums["spend"]==paid+sums["pending"]}


def dashboard(data, dept):
    book = scoped(data,dept)
    amounts = totals(book)
    counts = {k:len(v) for k,v in book.items()}
    metrics = {k:money(amounts[k]) for k in ("cash","ar","ap","pending","spend","budget","opening")}
    metrics["risks"] = str(counts["risks"])
    flows = [[ZERO,ZERO] for _ in range(12)]
    for row in book["flows"]:
        flows[int(row.day[5:7])-1][int(row.amount<0)] += abs(row.amount)
    peak = max(max(group) for group in flows) or Decimal(1)
    months = [dict(month=f"{n:02}", income=money(inc), cost=money(cost),
                   incoming=int(inc*1000/peak), outgoing=int(cost*1000/peak))
              for n,(inc,cost) in enumerate(flows,1)]
    usage = defaultdict(lambda: ZERO)
    for payment in book["spend"]:
        usage[payment.dept] += payment.amount
    budgets = [dict(dept=b.dept, amount=money(b.amount), used=money(usage[b.dept]),
                    ratio=int(usage[b.dept]*1000/b.amount)) for b in book["budget"]]
    groups = Counter(r.category for r in book["risks"])
    axis = [format(q2(peak*n/40000),"f") for n in range(4,-1,-1)]
    return dict(company=COMPANY, as_of=AS_OF, metrics=metrics, counts=counts, months=months, axis=axis,
                departments=DEPTS, dept=dept, budgets=budgets,
                distribution=[dict(key=k,name=v,count=groups[k]) for k,v in KINDS.items() if k!="clear"],
                queue=[r.public() for r in book["risks"][:5]],
                available=[dict(ref=c.ref,party=c.party,dept=c.dept) for c in book["available"]])
