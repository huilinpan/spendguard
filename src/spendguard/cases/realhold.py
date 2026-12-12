"""半真实 holdout：合同侧来自真实 PDF（人工核定），单据侧合成。

为什么不直接跑真实 PDF：
    W4 第一步已验证规则抽取器在真实合同上不可用（6 字段全中 1/19），
    所以这里**人工核定**了金额/日期/主体/条款原文与页码，其余单据按合同金额合成。

能验证什么：
    - 真实金额（23,800 / 4,687,000 / 1,020,000）下，Decimal 与阈值是否还成立；
    - 真实条款原文（表单、表格、长句）能不能被引用并落到正确页码；
    - 真实合同的"自身不一致"会不会被误判成异常。

不能验证什么：
    - PDF 解析准确率（已明确划出边界）；
    - 真实发票/收货单（没有公开数据）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from ..contracts import (
    Clause,
    ClauseKind,
    Contract,
    DocumentSet,
    GoodsReceipt,
    History,
    Invoice,
    LineItem,
    Money,
    Party,
    PaymentRequest,
    PaymentTerm,
    PaymentTrigger,
    PurchaseOrder,
    ReceiptLine,
    q2,
)
from ..testing.factories import invoice_amounts
from .generator import EvalCase, _mk
from .inject import SINGLE_INJECTORS

D = Decimal
DATA = Path(__file__).resolve().parents[3] / "data" / "eval" / "real_contracts.json"


@dataclass(frozen=True)
class RealContract:
    id: str
    source_pdf: str
    contract_no: str
    title: str
    party_a: str
    party_b: str
    signed_on: date
    total_amount: Decimal
    clauses: tuple[Clause, ...]
    note: str

    @property
    def payment_page(self) -> int | None:
        for c in self.clauses:
            if c.kind is ClauseKind.PAYMENT:
                return c.page
        return None


def load() -> list[RealContract]:
    raw = json.loads(DATA.read_text(encoding="utf-8"))
    out: list[RealContract] = []
    for r in raw:
        clauses = tuple(
            Clause(
                clause_no=c["clause_no"],
                title=c["title"],
                kind=ClauseKind(c["kind"]),
                page=c["page"],
                text=c["text"],
            )
            for c in r["clauses"]
        )
        out.append(
            RealContract(
                id=r["id"],
                source_pdf=r["source_pdf"],
                contract_no=r["contract_no"],
                title=r["title"],
                party_a=r["party_a"],
                party_b=r["party_b"],
                signed_on=date.fromisoformat(r["signed_on"]),
                total_amount=D(r["total_amount"]),
                clauses=clauses,
                note=r["note"],
            )
        )
    return out


def _hash(tag: str) -> str:
    import hashlib

    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


def build_base(rc: RealContract, case_id: str) -> tuple[DocumentSet, History]:
    """用真实合同字段 + 合成单据，拼一套自洽的单据集。"""
    signed = rc.signed_on
    total = q2(rc.total_amount)
    line = LineItem(line_no=1, description=rc.title[:60], quantity=D("1"), unit_price=Money.of(total))

    contract = Contract(
        doc_id=f"{case_id}-C",
        source_hash=_hash(f"{rc.id}-contract"),
        issued_on=signed,
        contract_no=rc.contract_no,
        title=rc.title,
        supplier=Party(name=rc.party_b),
        buyer=Party(name=rc.party_a),
        signed_on=signed,
        effective_from=signed,
        effective_to=signed + timedelta(days=365),
        total_amount=Money.of(total),
        tax_included=True,
        tax_rate=None,  # 真实合同未写税率
        payment_terms=(PaymentTerm(seq=1, ratio=D("1.0"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=0),),
        requires_acceptance=True,
        clauses=rc.clauses,
        line_items=(line,),
    )
    received = signed + timedelta(days=30)
    po = PurchaseOrder(
        doc_id=f"{case_id}-PO",
        source_hash=_hash(f"{rc.id}-po"),
        issued_on=signed + timedelta(days=1),
        po_no=f"PO-{rc.id}",
        contract_no=rc.contract_no,
        supplier=contract.supplier,
        buyer=contract.buyer,
        created_on=signed + timedelta(days=1),
        approved_on=signed + timedelta(days=2),
        line_items=(line,),
        total_amount=Money.of(total),
        cost_center="CC-REAL-01",
        requester="经办人",
    )
    gr = GoodsReceipt(
        doc_id=f"{case_id}-GR",
        source_hash=_hash(f"{rc.id}-gr"),
        issued_on=received,
        gr_no=f"GR-{rc.id}",
        po_no=po.po_no,
        contract_no=rc.contract_no,
        received_on=received,
        lines=(ReceiptLine(line_no=1, qty_ordered=D("1"), qty_received=D("1")),),
        signed_by="验收人",
    )
    amounts = invoice_amounts(str(total), "0.13")
    invoice = Invoice(
        doc_id=f"{case_id}-INV",
        source_hash=_hash(f"{rc.id}-inv"),
        issued_on=received + timedelta(days=5),
        invoice_no=f"INV-{rc.id}",
        seller=contract.supplier,
        buyer=contract.buyer,
        po_no=po.po_no,
        contract_no=rc.contract_no,
        line_items=(
            LineItem(
                line_no=1,
                description=rc.title[:60],
                quantity=D("1"),
                unit_price=Money.of(q2(amounts["amount_excl_tax"].amount)),
            ),
        ),
        **amounts,
    )
    pay = PaymentRequest(
        doc_id=f"{case_id}-PAY",
        source_hash=_hash(f"{rc.id}-pay"),
        issued_on=received + timedelta(days=6),
        request_no=f"PAY-{rc.id}",
        applicant="经办人",
        cost_center="CC-REAL-01",
        submitted_on=received + timedelta(days=6),
        invoice_nos=(invoice.invoice_no,),
        po_no=po.po_no,
        contract_no=rc.contract_no,
        requested_amount=Money.of(total),
    )
    ds = DocumentSet(
        case_id=case_id,
        as_of=received + timedelta(days=10),
        contract=contract,
        purchase_order=po,
        goods_receipt=gr,
        invoice=invoice,
        payment_request=pay,
    )
    return ds, History()


def build_cases() -> list[EvalCase]:
    """每份真实合同：1 条基线 + 10 类注入。

    跳过 `tax_rate_mismatch`：真实政府采购合同**不写税率**（合同侧 tax_rate=None），
    而引擎在合同未约定税率时本来就不判税率异常——这是设计，不是缺陷。
    硬塞一个假税率反而会污染 holdout。
    """
    from ..match.anomaly import AnomalyCode

    cases: list[EvalCase] = []
    for rc in load():
        cid = f"{rc.id}-N"
        ds, hist = build_base(rc, cid)
        cases.append(_mk(cid, "normal", "real", (), ds, hist, f"{rc.id}:baseline"))
        codes = [c for c in SINGLE_INJECTORS if c is not AnomalyCode.TAX_RATE_MISMATCH]
        for idx, code in enumerate(codes, start=1):
            cid = f"{rc.id}-{idx:02d}"
            ds, hist = build_base(rc, cid)
            m = SINGLE_INJECTORS[code](ds, hist)
            cases.append(_mk(cid, "anomaly", "real", (code,), m.ds, m.history, f"{rc.id}:{code.value}"))
    return cases
