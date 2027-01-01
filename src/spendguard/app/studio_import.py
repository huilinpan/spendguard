"""Field recognition, validation and session-bound confirmation for an isolated table."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import hmac
import re
from typing import Literal
from unicodedata import normalize

from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from ..contracts import normalize_party_name
from ..contracts.money import exact_amount
from .studio_data import money
from .studio_sheet import parse_file
from .workspace import WorkspaceError


class Strict(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid",frozen=True)


class Correction(Strict):
    row: int = Field(ge=1,le=1048576)
    field: str = Field(max_length=16)
    value: str = Field(max_length=120)


class Upload(Strict):
    revision: int = Field(ge=1)
    kind: Literal["xlsx","csv"]
    content: str = Field(min_length=1,max_length=2796204)
    sheet: str = Field(default="",max_length=64)
    mapping: dict[str,int] = Field(default_factory=dict,max_length=9)
    edits: list[Correction] = Field(default_factory=list,max_length=100)
    ticket: str | None = Field(default=None,pattern="^[0-9a-f]{64}$")


ALIASES={
    "ref":"申请号 申请单号 付款申请号 付款申请单号 付款单号 单据编号 单号 requestno requestid ref",
    "day":"日期 付款日期 业务日期 申请日期 交易日期 发生日期 支付日期 date paidon day",
    "party":"供应商 供应商名称 收款方 收款单位 供方 对方户名 交易对手 supplier vendor party",
    "contract":"合同号 合同编号 采购合同号 合同编码 contractno contract",
    "invoice":"发票号 发票号码 发票编号 票据号 票号 invoiceno invoice",
    "amount":"金额 付款金额 申请金额 申请付款金额 交易金额 本次金额 支付金额 实付金额 amount paymentamount",
    "status":"状态 付款状态 申请状态 处理状态 支付状态 status",
    "face":"票面金额 发票总额 发票金额 含税金额 价税合计 invoiceamount face",
    "currency":"币种 货币 币别 货币代码 结算币种 付款币种 币种代码 结算货币 交易币别 交易币种 货币类型 currency ccy",
}
LABELS={k:v.split()[0] for k,v in ALIASES.items()}
REQUIRED=tuple(ALIASES)[:7]
STATES={"已付":"已付","已付款":"已付","已支付":"已付","成功":"已付","paid":"已付",
        "在途":"在途","处理中":"在途","支付中":"在途","in_flight":"在途","pending":"在途",
        "待审":"待审","待审核":"待审","待审批":"待审","申请中":"待审","requested":"待审"}


def column_key(name):
    text=re.sub(r"[\s_-]","",normalize("NFKC",name).casefold())
    return re.sub(r"\((?:人民币|元|cny|人民币元)\)$","",text)


def columns(headers, choices):
    normalized=[column_key(h) for h in headers]
    if any(re.search(r"usd|eur|hkd|jpy|美元|港币|港元|日元|欧元|外币|万元|千元|/分|\(分\)",h) for h in normalized):
        raise WorkspaceError("只接受人民币元，请先核对币种与金额单位。")
    if any(re.search("身份证|手机号|银行卡|银行账号|收款账号|开户账号|密码|密钥|bankaccount|accountnumber|password|secret",h) for h in normalized):
        raise WorkspaceError("请先移除敏感字段，仅使用脱敏或合成明细。")
    if set(choices)-set(ALIASES) or any(n< -1 or n>=len(headers) for n in choices.values()):
        raise WorkspaceError("列映射无效，请重新选择。")
    mapping={}
    errors=[]
    for key,names in ALIASES.items():
        hits=[i for i,h in enumerate(normalized) if h in names.split()]
        if key=="currency":
            hits=[i for i,h in enumerate(normalized) if re.search("币种|货币|币别|currency|ccy",h)]
        chosen=choices.get(key,hits[0] if len(hits)==1 else -1)
        mapping[key]=chosen
        if key=="currency" and hits and (len(hits)>1 or chosen!=hits[0]):
            errors.append("币种列必须唯一且不得忽略或改配。")
        elif chosen<0 and (key in REQUIRED or hits):
            errors.append("请确认"+LABELS[key]+"列。")
    assigned=[n for n in mapping.values() if n>=0]
    if len(set(assigned))!=len(assigned):
        errors.append("同一列不能同时对应两个字段。")
    return mapping,errors


def positive(text):
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?",text):
        raise ValueError("请填正金额，最多两位小数，不使用公式或科学计数。")
    value=exact_amount(Decimal(text.replace(",","")))
    if value<=0:
        raise ValueError("金额必须大于零。")
    return money(value)


def as_day(text,epoch):
    try:
        if re.fullmatch(r"[0-9]{1,6}(?:\.0+)?",text):
            serial=int(text.split(".")[0])
            if not epoch and serial<=60:
                raise ValueError
            result=date(1904,1,1)+timedelta(days=serial) if epoch else date(1899,12,30)+timedelta(days=serial)
        elif re.fullmatch(r"[0-9]{4}(?:([-/])[0-9]{1,2}\1[0-9]{1,2}|年[0-9]{1,2}月[0-9]{1,2}日)",text):
            result=date(*map(int,re.findall(r"\d+",text)))
        elif re.fullmatch("[0-9]{8}",text):
            result=date(int(text[:4]),int(text[4:6]),int(text[6:]))
        else:
            raise ValueError
        if result.year<1900:
            raise ValueError
        return result.isoformat()
    except (ValueError,OverflowError):
        raise ValueError("日期无效，请使用年-月-日。") from None


def normalize_field(field, text, epoch):
    if not text:
        raise ValueError("请填写"+LABELS[field]+"。")
    if field in ("amount","face"):
        return positive(text)
    if field=="day":
        return as_day(text,epoch)
    if field=="currency":
        if text.upper() not in ("CNY","人民币","人民币元","RMB"):
            raise ValueError("仅接受人民币元，不换算外币。")
        return "CNY"
    if field=="status":
        if text.casefold() not in STATES:
            raise ValueError("请选择已付、在途或待审。")
        return STATES[text.casefold()]
    if (len(text)>64 or re.search(r"^[=+@-]|[<>\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]",text)
            or not normalize_party_name(text)):
        raise ValueError("名称或编号无效，限 64 字符且不能使用公式。")
    return text


def check_scope(table):
    """Require one consistent payer for each recognized entity or ledger identifier."""
    scope=re.compile(r"(?:(?:所属|付款|采购|核算)?(?:企业|公司|账套|帐套|主体|租户|法人|付款方|付款单位)"
                     r"(?:名称|全称|编号|代码|编码|号|id)?|(?:company|tenant|entity|ledger|payer)(?:id|name|code)?)")
    for index,header in enumerate(table.headers):
        if scope.fullmatch(column_key(header)):
            names={values[index] if index<len(values) else "" for _,values in table.records}
            if len(names)!=1 or "" in names:
                raise WorkspaceError("付款主体或账套缺失或不一致，请按单一企业和账套分别查账。")


def preview(body):
    table=parse_file(body.kind, body.content, body.sheet)
    check_scope(table)
    mapping,problems=columns(table.headers,body.mapping)
    rows=[]
    errors=[]
    report=dict(sheet=table.selected,sheets=table.sheets,headers=table.headers,digest=table.digest,
                size=len(table.records),mapping=mapping,fields=LABELS,required=REQUIRED,
                problems=problems,rows=rows,errors=errors,ticket=None)
    if not table.selected:
        report["problems"]=["请先选择需要查账的工作表。"]
        return report
    if problems:
        return report
    edits={(e.row,e.field):e.value.strip() for e in body.edits}
    if len(edits)!=len(body.edits):
        raise WorkspaceError("修订项重复。")
    for number,values in table.records:
        for index,value in enumerate(values):
            if index not in mapping.values() and value.upper() in (
                    "USD","EUR","HKD","JPY","GBP","AUD","CAD","美元","欧元","日元","港元","港币","英镑"):
                raise WorkspaceError("未匹配列含外币标识，请核对表头和币种。")
        row={"row":number,"original":{},"raw":{}}
        for k,col in mapping.items():
            if col<0:
                continue
            text=values[col] if col<len(values) else ""
            if (number,k) in edits and k!="currency":
                row["original"][k]=text
                text=edits.pop((number,k))
            row["raw"][k]=text
            try:
                row[k]=normalize_field(k,text,table.epoch1904)
            except ValueError as exc:
                errors.append(dict(row=number,field=k,message=str(exc)))
        rows.append(row)
    if edits:
        raise WorkspaceError("修订行列不存在或币种不可修改。")
    if not errors:
        check_consistency(rows,errors)
    return report


def check_consistency(rows,errors):
    owners,requests,amounts={},{},{}
    for row in rows:
        party=normalize_party_name(row["party"])
        key=(row["contract"],row["ref"])
        checks=[(owners,row["contract"],party,"party","同一合同的供应商不一致"),
                (requests,key,(row["amount"],row["invoice"],party),"ref","同一申请的金额、供应商或发票冲突")]
        if "face" in row:
            checks.append((amounts,(party,row["invoice"]),row["face"],"face","同一供应商的发票票面不一致"))
        for seen,identity,value,field,reason in checks:
            old,first=seen.setdefault(identity,(value,row["row"]))
            if old!=value:
                errors.append(dict(row=row["row"],field=field,message=f"{reason}，请对照第 {first} 行。"))


def install(router,store,session,session_key):
    from .studio_inspection import audit

    @router.post("/inspection")
    def inspect(request: Request, body: Upload, current=Depends(session)):
        store.snapshot(body.revision)
        key=session_key(request,current)
        signature=hmac.digest(key,body.model_dump_json(exclude={"ticket"}).encode(),"sha256").hex()
        if body.ticket is not None and not hmac.compare_digest(body.ticket,signature):
            raise WorkspaceError("文件、字段或会话发生变化，请重新预览。",409)
        report=preview(body)
        if not report["errors"] and not report["problems"]:
            if body.ticket is None:
                report["ticket"]=signature
            else:
                report.update(audit(report["rows"]))
        elif body.ticket is not None:
            raise WorkspaceError("请先修正整张表的错误。",409)
        store.snapshot(body.revision)
        if session_key(request,current)!=key:
            raise WorkspaceError("会话已更改，请重新预览。",409)
        return report
