"""单问题取证样本。构造候选输入时不加载答案，规则判定沿用现有引擎。"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ..agents.contracts import FindingSummary, required_clause_kinds_from_codes, summarize_findings
from ..contracts import Clause, DocumentSet, History, Money, PaymentTerm, PaymentTrigger
from ..match.engine import evaluate
from ..testing.factories import make_contract, make_document_set, make_payment, replace, sha
from .inject import inject_qty, inject_tax_rate

DATA = Path(__file__).resolve().parents[3] / "data" / "evidence_v2"
Split = Literal["dev", "holdout"]
QUESTIONS = {
    "payment_term_violation": "设备已经验收，本次申请全额付款。哪条约定能判断尾款何时到期？",
    "tax_rate_mismatch": "本次采购主设备的发票税率与台账不符。哪条约定明确了主设备的适用税率？",
    "qty_mismatch": "收货与订单的设备台数不同。哪条约定说明如何确认实际交付数量？",
    "missing_acceptance": "缺少设备到货验收记录。哪条约定要求接货时初验并留存凭据？",
}


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class Source(Frozen):
    source: str = Field(pattern=r"^S[0-9]{2}$")
    name: str = Field(min_length=1)
    clauses: tuple[Clause, ...] = Field(min_length=1)


class Answer(Frozen):
    source: str
    code: str
    acceptable: tuple[str, ...] = Field(max_length=2)
    rationale: str = Field(min_length=1)


class Request(Frozen):
    """策略可见的完整输入。外层关联键、标注、引擎默认引用均不传入。"""
    finding: FindingSummary
    question: str
    required_kind: str
    clauses: tuple[Clause, ...]

    def payload(self, *, titles_only: bool = False) -> dict:
        omit = {"clauses": {"__all__": {"text"}}} if titles_only else None
        return self.model_dump(mode="json", exclude=omit)


def sources(split: Split, root: Path = DATA) -> tuple[Source, ...]:
    return TypeAdapter(tuple[Source, ...]).validate_json((root / split / "contracts.json").read_bytes())


def answers(split: Split, root: Path = DATA) -> tuple[Answer, ...]:
    return TypeAdapter(tuple[Answer, ...]).validate_json((root / split / "answers.json").read_bytes())


def scenario(source: Source, code: str) -> DocumentSet:
    """共用同一合同的四笔独立反事实交易，采购台账和可引用的合同摘录分离。"""
    if code not in QUESTIONS:
        raise ValueError(f"未知取证问题 {code}")
    contract = make_contract(
        title=source.name, clauses=source.clauses, source_hash=sha(source.model_dump_json()),
        payment_terms=(
            PaymentTerm(seq=1, ratio=Decimal("0.30"), trigger=PaymentTrigger.INVOICE),
            PaymentTerm(seq=2, ratio=Decimal("0.70"), trigger=PaymentTrigger.ACCEPTANCE,
                        days_after_trigger=30),
        ),
    )
    # 3 月 5 日收货、10 日开票、15 日审核。只在付款题申请尚未到期的尾款。
    amount = "120000.00" if code == "payment_term_violation" else "36000.00"
    ds = make_document_set(case_id=f"{source.source}-{code}", contract=contract,
                           payment_request=make_payment(requested_amount=Money.of(amount)))
    if code == "missing_acceptance":
        return replace(ds, goods_receipt=None)
    if code == "qty_mismatch":
        return inject_qty(ds, History()).ds
    if code == "tax_rate_mismatch":
        return inject_tax_rate(ds, History()).ds
    return ds


def request_for(source: Source, code: str) -> Request:
    result = evaluate(scenario(source, code), History())
    (kind,) = required_clause_kinds_from_codes([code])
    if len(result.findings) != 1 or result.findings[0].code != code or result.can_pay:
        raise ValueError(f"{result.case_id} 预期单一阻断异常，实际 {[f.code for f in result.findings]}")
    return Request(finding=summarize_findings(result.findings)[0], question=QUESTIONS[code],
                   required_kind=kind, clauses=source.clauses)


def requests(split: Split = "dev", root: Path = DATA) -> dict[tuple[str, str], Request]:
    rows = {}
    for src in sources(split, root):
        for code in QUESTIONS:
            key = (src.source, code)
            if key in rows:
                raise ValueError(f"重复来源 {src.source}")
            rows[key] = request_for(src, code)
    return rows
