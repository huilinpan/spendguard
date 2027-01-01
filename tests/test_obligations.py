"""SG-05 合同付款义务提取、证据追溯、补充协议版本管理与人工确认回归测试。

全部使用合成合同与补充协议文本，不接入外部模型、真实账本或银行接口。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.parse import urlencode

import pytest
from pydantic import ValidationError

from spendguard.agent import run_case
from spendguard.app import ingest_api, ledger, obligations as ob_app
from spendguard.app.http_models import ObligationDecision, ObligationNodeInput, ObligationSubmit
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts import History, Money, PaidRecord, PaymentTrigger
from spendguard.contracts.obligations import (
    ContractObligationBook,
    ContractVersionDoc,
    EvidenceRef,
    ObligationConfirmation,
    PaymentObligation,
    extract_obligations_from_pages,
    pages_digest,
    parse_paged_text,
    verify_evidence_against_pages,
)
from spendguard.ingest import sample
from spendguard.ingest.types import Extraction
from spendguard.investigation.source import load_contract, sha256_hex
from spendguard.investigation.verify import verify_obligation_evidence
from spendguard.match.engine import evaluate_with_coverage
from spendguard.testing.factories import make_contract, make_document_set, make_gr, make_invoice, make_payment, make_po

DAY = date(2026, 3, 15)
TODAY = date.today()
CONTRACT_NO = make_contract().contract_no
SUPPLIER = make_contract().supplier.name
PG = os.getenv("SG_TEST_DATABASE_URL")


def _ev(
    *,
    doc_version: str = "V1.0",
    doc_role: str = "main",
    source_file: str = "main_contract.txt",
    clause_no: str = "3.1",
    page: int | None = 2,
    quote: str = "合同生效后支付预付款30%",
    pages: dict[int, str] | None = None,
    verified: bool = True,
    verify_issue: str | None = None,
) -> EvidenceRef:
    page_map = pages if pages is not None else ({page: quote} if page is not None else {})
    src_hash = pages_digest(page_map) if page_map else sha256_hex(b"no-page-doc")
    ref = EvidenceRef.build(
        source_file=source_file,
        source_hash=src_hash,
        doc_version=doc_version,
        doc_role=doc_role,  # type: ignore[arg-type]
        clause_no=clause_no,
        page=page,
        quote=quote,
        verified=False,
        verify_issue=verify_issue,
    )
    if verified and page is not None and page in page_map:
        checked, issue = verify_evidence_against_pages(ref, page_map, expected_source_hash=src_hash)
        assert issue is None and checked is not None
        return checked
    return ref


def _node(
    node_id: str,
    seq: int,
    *,
    stage: str = "advance",
    label: str = "预付款",
    ratio: str | None = "0.30",
    amount: str | None = None,
    cap_amount: str | None = None,
    trigger: PaymentTrigger = PaymentTrigger.ADVANCE,
    days: int = 0,
    anchor: date | None = None,
    requires_acceptance: bool = False,
    acceptance_condition: str = "",
    override_mode: str = "none",
    target_node_id: str | None = None,
    doc_version: str = "V1.0",
    doc_role: str = "main",
    clause_no: str | None = None,
    page: int | None = 2,
    quote: str | None = None,
    verified: bool = True,
    with_evidence: bool = True,
    status: str = "confirmed",
) -> PaymentObligation:
    ev = None
    if with_evidence:
        q = quote or f"{clause_no or f'3.{seq}'} {label} 比例 {ratio or amount} {trigger.value} {days}天"
        ev = _ev(
            doc_version=doc_version,
            doc_role=doc_role,
            clause_no=clause_no or f"3.{seq}",
            page=page,
            quote=q,
            verified=verified,
        )
    return PaymentObligation(
        node_id=node_id,
        seq=seq,
        stage=stage,  # type: ignore[arg-type]
        label=label,
        ratio=Decimal(ratio) if ratio is not None else None,
        amount=Money.of(amount) if amount is not None else None,
        cap_amount=Money.of(cap_amount) if cap_amount is not None else None,
        trigger=trigger,
        days_after_trigger=days,
        anchor_date=anchor,
        requires_acceptance=requires_acceptance,
        acceptance_condition=acceptance_condition,
        override_mode=override_mode,  # type: ignore[arg-type]
        target_node_id=target_node_id,
        evidence=ev,
        status=status,  # type: ignore[arg-type]
    )


def _doc(
    version: int,
    doc_version: str,
    *,
    doc_role: str = "main",
    contract_no: str = CONTRACT_NO,
    supplier: str = SUPPLIER,
    effective_from: date = date(2026, 1, 15),
    effective_to: date | None = date(2026, 12, 31),
    signed_on: date | None = None,
    submitted_on: date = date(2026, 1, 15),
    confirmed_on: date = date(2026, 1, 15),
    total_amount: str | None = "120000.00",
    total_page: int | None = 1,
    total_quote: str = "合同总金额为人民币120000.00元",
    total_verified: bool = True,
    supersedes: str | None = None,
    obligations: tuple[PaymentObligation, ...] = (),
    status: str = "confirmed",
    proposal_id: str | None = None,
) -> ContractVersionDoc:
    total_money = Money.of(total_amount) if total_amount is not None else None
    total_ev = (
        _ev(
            doc_version=doc_version,
            doc_role=doc_role,
            clause_no="2.1",
            page=total_page,
            quote=total_quote,
            verified=total_verified,
        )
        if total_money is not None
        else None
    )
    conf = None
    if status in ("confirmed", "revoked"):
        conf = ObligationConfirmation(
            status=status,  # type: ignore[arg-type]
            reviewer="法务财务复核员",
            confirmed_on=confirmed_on,
            reference=f"CONF-{doc_version}-{version}",
        )
    return ContractVersionDoc(
        version=version,
        proposal_id=proposal_id or f"{version:024x}",
        contract_no=contract_no,
        supplier=supplier,
        doc_version=doc_version,
        doc_role=doc_role,  # type: ignore[arg-type]
        source_file=f"{doc_version}.txt",
        source_hash=sha256_hex(f"{contract_no}:{doc_version}:{version}".encode()),
        signed_on=signed_on or effective_from,
        effective_from=effective_from,
        effective_to=effective_to,
        supersedes=supersedes,
        total_amount=total_money,
        total_amount_evidence=total_ev,
        obligations=obligations,
        status=status,  # type: ignore[arg-type]
        submitted_on=submitted_on,
        confirmation=conf,
    )


def _base_main(total: str = "120000.00") -> ContractVersionDoc:
    return _doc(
        1,
        "V1.0",
        total_amount=total,
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.30", trigger=PaymentTrigger.ADVANCE, days=0, page=2, clause_no="3.1"),
            _node("N2", 2, stage="final", label="验收尾款", ratio="0.70", trigger=PaymentTrigger.ACCEPTANCE, days=30, requires_acceptance=True, acceptance_condition="终验合格单", page=3, clause_no="3.2"),
        ),
    )


def _ds(
    *,
    requested: str = "36000.00",
    as_of: date = DAY,
    received_on: date = date(2026, 3, 5),
    contract_total: str = "120000.00",
):
    c = make_contract(total_amount=Money.of(contract_total))
    inv_total = Money.of(contract_total)
    po = make_po(
        total_amount=inv_total,
        line_items=(
            make_po().line_items[0].model_copy(
                update={"unit_price": Money.of(Decimal(contract_total) / Decimal("10"))}
            ),
        ),
    )
    excl = (Decimal(contract_total) / Decimal("1.13")).quantize(Decimal("0.01"))
    tax = Decimal(contract_total) - excl
    inv = make_invoice(
        amount_incl_tax=inv_total,
        amount_excl_tax=Money.of(excl),
        tax_amount=Money.of(tax),
    )
    return make_document_set(
        as_of=as_of,
        contract=c,
        purchase_order=po,
        goods_receipt=make_gr(received_on=received_on),
        invoice=inv,
        payment_request=make_payment(requested_amount=Money.of(requested)),
    )


def _hist(*items: tuple[str, str, str]) -> History:
    """(request_no, status, amount)"""
    records = tuple(
        PaidRecord(
            contract_no=CONTRACT_NO,
            request_no=req_no,
            invoice_no=f"INV-H-{idx}",
            paid_on=date(2026, 3, 1),
            amount=Money.of(amt),
            status=st,  # type: ignore[arg-type]
            supplier=SUPPLIER,
        )
        for idx, (req_no, st, amt) in enumerate(items, start=1)
    )
    return History(records=records)


def build_scenarios() -> list[tuple[str, str, ContractObligationBook, object, History, bool, set[str], str]]:
    """构造 SG-05 20 例端到端合成核对场景（OB01–OB20）。"""
    scenarios = []

    # OB01: 正常分期付款（预付30%+进度40%+尾款20%+质保10%，交货/预付均到期，申请70%以内通过）
    ob01_main = _doc(
        1, "V1.0", total_amount="120000.00",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.30", trigger=PaymentTrigger.ADVANCE, days=0, page=2),
            _node("N2", 2, stage="progress", label="到货进度款", ratio="0.40", trigger=PaymentTrigger.DELIVERY, days=5, page=2),
            _node("N3", 3, stage="final", label="验收尾款", ratio="0.20", trigger=PaymentTrigger.ACCEPTANCE, days=30, requires_acceptance=True, page=3),
            _node("N4", 4, stage="warranty", label="质保金", ratio="0.10", trigger=PaymentTrigger.ACCEPTANCE, days=365, requires_acceptance=True, page=3),
        ),
    )
    scenarios.append((
        "OB01", "正常四期分期（预付+进度+尾款+质保金）",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=1, documents=(ob01_main,)),
        _ds(requested="84000.00", as_of=DAY, received_on=date(2026, 3, 5)),
        History(), True, {"normal"}, "84000.00",
    ))

    # OB02: 预付款与尾款，尾款未满 30 天超额申请阻断
    scenarios.append((
        "OB02", "预付款与尾款未到期阻断并附页码引文",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=1, documents=(_base_main(),)),
        _ds(requested="50000.00", as_of=DAY, received_on=date(2026, 3, 5)),
        History(), False, {"payment_term_violation"}, "累计到期 36000.00",
    ))

    # OB03: 按比例付款，补充协议调增合同总额 120,000 → 200,000，首期 30% 自动联动为 60,000
    supp_total = _doc(
        2, "SUPP-01", doc_role="supplement", effective_from=date(2026, 2, 10),
        confirmed_on=date(2026, 2, 10), total_amount="200000.00",
        total_quote="补充协议第一条：合同总金额调整为200000.00元。", supersedes="V1.0",
    )
    scenarios.append((
        "OB03", "补充协议增资后按比例节点自动重算",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_total)),
        _ds(requested="60000.00", as_of=DAY, contract_total="120000.00"),
        History(), True, {"normal"}, "60000.00",
    ))

    # OB04: 付款节点固定金额累计异常（两期固定金额和 110,000 != 120,000）
    bad_amt_main = _doc(
        1, "V1.0", total_amount="120000.00",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio=None, amount="40000.00", trigger=PaymentTrigger.ADVANCE, page=2),
            _node("N2", 2, stage="final", label="尾款", ratio=None, amount="70000.00", trigger=PaymentTrigger.ACCEPTANCE, days=10, page=2),
        ),
    )
    scenarios.append((
        "OB04", "付款节点累计金额与合同总额不符",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=1, documents=(bad_amt_main,)),
        _ds(requested="30000.00"),
        History(), False, {"data_invalid"}, "累计金额 110000.00",
    ))

    # OB05: 付款节点比例合计异常（合计 80% != 100%）
    bad_ratio_main = _doc(
        1, "V1.0", total_amount="120000.00",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.30", trigger=PaymentTrigger.ADVANCE, page=2),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=10, page=2),
        ),
    )
    scenarios.append((
        "OB05", "付款节点比例合计异常（80%）",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=1, documents=(bad_ratio_main,)),
        _ds(requested="30000.00"),
        History(), False, {"data_invalid"}, "80%",
    ))

    # OB06: 补充协议调整付款期限（尾款从验收后 30 天提前至 10 天），审核日验收刚好满 10 天放行
    supp_days = _doc(
        2, "SUPP-01", doc_role="supplement", effective_from=date(2026, 3, 1),
        confirmed_on=date(2026, 3, 1), total_amount=None, supersedes="V1.0",
        obligations=(
            _node("N2", 2, stage="final", label="验收尾款", ratio="0.70", trigger=PaymentTrigger.ACCEPTANCE,
                  days=10, requires_acceptance=True, override_mode="replace_node", target_node_id="N2",
                  doc_version="SUPP-01", doc_role="supplement", clause_no="补充第1条", page=1),
        ),
    )
    scenarios.append((
        "OB06", "补充协议缩短尾款期限（30天→10天）到期放行",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_days)),
        _ds(requested="120000.00", as_of=DAY, received_on=date(2026, 3, 5)),
        History(), True, {"normal"}, "SUPP-01",
    ))

    # OB07: 补充协议覆盖第2期并完整保留未修改的第1期与第3期
    main_3 = _doc(
        1, "V1.0", total_amount="120000.00",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.30", trigger=PaymentTrigger.ADVANCE, page=2),
            _node("N2", 2, stage="progress", label="进度款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30, page=2),
            _node("N3", 3, stage="warranty", label="质保金", ratio="0.20", trigger=PaymentTrigger.ACCEPTANCE, days=365, page=3),
        ),
    )
    supp_keep = _doc(
        2, "SUPP-01", doc_role="supplement", effective_from=date(2026, 3, 1),
        confirmed_on=date(2026, 3, 1), total_amount=None, supersedes="V1.0",
        obligations=(
            _node("N2", 2, stage="progress", label="进度款", ratio="0.50", trigger=PaymentTrigger.DELIVERY, days=5,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-01", doc_role="supplement",
                  clause_no="补充第1条", page=1),
        ),
    )
    scenarios.append((
        "OB07", "补充协议覆盖N2同时保留未修改N1与N3",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(main_3, supp_keep)),
        _ds(requested="96000.00", as_of=DAY, received_on=date(2026, 3, 5)),
        History(), True, {"normal"}, "96000.00",
    ))

    # OB08: 多份补充协议连续变更（SUPP-01 改比例 30/70 → 50/50，SUPP-02 再改 N2 期限 30→10 天）
    supp_c1 = _doc(
        2, "SUPP-01", doc_role="supplement", effective_from=date(2026, 2, 1),
        confirmed_on=date(2026, 2, 1), total_amount=None, supersedes="V1.0",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.50", trigger=PaymentTrigger.ADVANCE,
                  override_mode="replace_node", target_node_id="N1", doc_version="SUPP-01", doc_role="supplement", page=1),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-01", doc_role="supplement", page=1),
        ),
    )
    supp_c2 = _doc(
        3, "SUPP-02", doc_role="supplement", effective_from=date(2026, 3, 1),
        confirmed_on=date(2026, 3, 1), total_amount=None, supersedes="SUPP-01",
        obligations=(
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=10,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-02", doc_role="supplement", page=1),
        ),
    )
    scenarios.append((
        "OB08", "多份补充协议连续链式变更",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=3, documents=(_base_main(), supp_c1, supp_c2)),
        _ds(requested="120000.00", as_of=DAY, received_on=date(2026, 3, 5)),
        History(), True, {"normal"}, "V1.0 → SUPP-01 → SUPP-02",
    ))

    # OB09: 新旧版本模糊覆盖冲突（补充协议未声明 override_mode 却与 N2 冲突）
    supp_amb = _doc(
        2, "SUPP-01", doc_role="supplement", effective_from=date(2026, 3, 1),
        confirmed_on=date(2026, 3, 1), total_amount=None,
        obligations=(
            _node("N2", 2, stage="final", label="尾款", ratio="0.70", trigger=PaymentTrigger.ACCEPTANCE, days=10,
                  override_mode="none", doc_version="SUPP-01", doc_role="supplement", page=1),
        ),
    )
    scenarios.append((
        "OB09", "补充协议未声明覆盖关系触发冲突",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_amb)),
        _ds(requested="36000.00"),
        History(), False, {"data_invalid"}, "未明确声明覆盖关系",
    ))

    # OB10: 同日生效的两份补充协议对同一节点冲突且无 supersedes
    supp_d1 = _doc(
        2, "SUPP-A", doc_role="supplement", effective_from=date(2026, 3, 1),
        confirmed_on=date(2026, 3, 1), total_amount=None,
        obligations=(
            _node("N2", 2, stage="final", label="尾款", ratio="0.70", trigger=PaymentTrigger.ACCEPTANCE, days=15,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-A", doc_role="supplement", page=1),
        ),
    )
    supp_d2 = _doc(
        3, "SUPP-B", doc_role="supplement", effective_from=date(2026, 3, 1),
        confirmed_on=date(2026, 3, 1), total_amount=None,
        obligations=(
            _node("N2", 2, stage="final", label="尾款", ratio="0.70", trigger=PaymentTrigger.ACCEPTANCE, days=45,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-B", doc_role="supplement", page=1),
        ),
    )
    scenarios.append((
        "OB10", "同日生效多份补充协议修改同一节点冲突",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=3, documents=(_base_main(), supp_d1, supp_d2)),
        _ds(requested="36000.00"),
        History(), False, {"data_invalid"}, "同时修改节点 N2",
    ))

    # OB11: 未生效补充协议（effective_from=2026-04-01 > as_of=2026-03-15），不提前生效
    supp_future = _doc(
        2, "SUPP-FUT", doc_role="supplement", effective_from=date(2026, 4, 1),
        signed_on=date(2026, 3, 10), submitted_on=date(2026, 3, 10), confirmed_on=date(2026, 3, 10),
        total_amount=None, supersedes="V1.0",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.50", trigger=PaymentTrigger.ADVANCE,
                  override_mode="replace_node", target_node_id="N1", doc_version="SUPP-FUT", doc_role="supplement", page=1),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-FUT", doc_role="supplement", page=1),
        ),
    )
    scenarios.append((
        "OB11", "尚未生效的补充协议不得提前增加额度",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_future)),
        _ds(requested="50000.00", as_of=DAY),
        History(), False, {"payment_term_violation"}, "累计到期 36000.00",
    ))

    # OB12: 已失效补充协议（effective_to=2026-03-01 < as_of=2026-03-15）不再生效
    supp_expired = _doc(
        2, "SUPP-EXP", doc_role="supplement", effective_from=date(2026, 2, 1),
        effective_to=date(2026, 3, 1), confirmed_on=date(2026, 2, 1), total_amount=None, supersedes="V1.0",
        obligations=(
            _node("N1", 1, stage="advance", label="临时预付款", ratio="0.50", trigger=PaymentTrigger.ADVANCE,
                  override_mode="replace_node", target_node_id="N1", doc_version="SUPP-EXP", doc_role="supplement", page=1),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-EXP", doc_role="supplement", page=1),
        ),
    )
    scenarios.append((
        "OB12", "已失效补充协议不再扩大额度",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_expired)),
        _ds(requested="50000.00", as_of=DAY),
        History(), False, {"payment_term_violation"}, "累计到期 36000.00",
    ))

    # OB13: 缺失条款证据（evidence=None）阻断转人工
    no_ev_main = _doc(
        1, "V1.0", total_amount="120000.00",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="1.00", trigger=PaymentTrigger.ADVANCE, with_evidence=False),
        ),
    )
    scenarios.append((
        "OB13", "缺失条款引文证据阻断转人工",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=1, documents=(no_ev_main,)),
        _ds(requested="36000.00"),
        History(), False, {"data_invalid"}, "缺少合同条款引文与页码证据",
    ))

    # OB14: 缺失页码或未通过底本核验的引文阻断转人工
    no_page_main = _doc(
        1, "V1.0", total_amount="120000.00",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="1.00", trigger=PaymentTrigger.ADVANCE, page=None, verified=False),
        ),
    )
    scenarios.append((
        "OB14", "缺失页码禁止编造并阻断转人工",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=1, documents=(no_page_main,)),
        _ds(requested="36000.00"),
        History(), False, {"data_invalid"}, "缺少来源页码",
    ))

    # OB15: 未确认建议不得提高正式额度（主合同30%=36,000，在途30,000，申请20,000；待确认补充协议写50%=60,000）
    supp_unconfirmed_up = _doc(
        2, "SUPP-SUG-UP", doc_role="supplement", effective_from=date(2026, 3, 1),
        submitted_on=date(2026, 3, 10), total_amount=None, supersedes="V1.0", status="suggested",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.50", trigger=PaymentTrigger.ADVANCE,
                  override_mode="replace_node", target_node_id="N1", doc_version="SUPP-SUG-UP", doc_role="supplement",
                  page=1, status="suggested"),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-SUG-UP", doc_role="supplement",
                  page=1, status="suggested"),
        ),
    )
    scenarios.append((
        "OB15", "未确认补充协议建议不得提高到期额度",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_unconfirmed_up)),
        _ds(requested="20000.00", as_of=DAY),
        _hist(("PAY-OLD-1", "in_flight", "30000.00")),
        False, {"payment_term_violation"}, "剩余可付 6000.00，本次申请 20000.00，超出 14000.00",
    ))

    # OB16: 未确认建议不得降低正式额度（主合同全额到期120,000已确认，待确认补充协议声称总额降至80,000）
    full_main = _doc(
        1, "V1.0", total_amount="120000.00",
        obligations=(
            _node("N1", 1, stage="advance", label="全款", ratio="1.00", trigger=PaymentTrigger.ADVANCE, page=2),
        ),
    )
    supp_unconfirmed_down = _doc(
        2, "SUPP-SUG-DN", doc_role="supplement", effective_from=date(2026, 3, 1),
        submitted_on=date(2026, 3, 10), total_amount="80000.00",
        total_quote="建议将总额降至80000.00元", supersedes="V1.0", status="suggested",
    )
    scenarios.append((
        "OB16", "未确认补充协议建议不得改变既有合同总额",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(full_main, supp_unconfirmed_down)),
        _ds(requested="100000.00", as_of=DAY),
        History(), True, {"normal"}, "待确认建议 SUPP-SUG-DN 未计入",
    ))

    # OB17: 撤销补充协议后回退至主合同原额度（SUPP-01 曾提高首期至 50%，撤销后回退 30%）
    supp_revoked = _doc(
        3, "SUPP-01", doc_role="supplement", effective_from=date(2026, 3, 1),
        confirmed_on=date(2026, 3, 12), total_amount=None, supersedes="V1.0", status="revoked",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.50", trigger=PaymentTrigger.ADVANCE,
                  override_mode="replace_node", target_node_id="N1", doc_version="SUPP-01", doc_role="supplement",
                  page=1, status="revoked"),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-01", doc_role="supplement",
                  page=1, status="revoked"),
        ),
    )
    scenarios.append((
        "OB17", "撤销已确认补充协议后回退主合同额度",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=3, documents=(_base_main(), supp_revoked)),
        _ds(requested="50000.00", as_of=DAY),
        History(), False, {"payment_term_violation"}, "累计到期 36000.00",
    ))

    # OB18: 跨合同错误归属（台账属于其他合同号）
    other_main = _doc(
        1, "V1.0", contract_no="HT-OTHER-999", total_amount="120000.00",
        obligations=(
            _node("N1", 1, stage="advance", label="全款", ratio="1.00", trigger=PaymentTrigger.ADVANCE, page=1),
        ),
    )
    scenarios.append((
        "OB18", "跨合同错误归属拦截",
        ContractObligationBook(contract_no="HT-OTHER-999", supplier=SUPPLIER, version=1, documents=(other_main,)),
        _ds(requested="36000.00"),
        History(), False, {"data_invalid"}, "归属不符",
    ))

    # OB19: 历史版本回放（SUPP-01 于 2026-03-20 生效，按 2026-03-25 审核生效放行，按 2026-03-15 回放见独立测试）
    supp_replay = _doc(
        2, "SUPP-01", doc_role="supplement", effective_from=date(2026, 3, 20),
        signed_on=date(2026, 3, 18), submitted_on=date(2026, 3, 18), confirmed_on=date(2026, 3, 19),
        total_amount=None, supersedes="V1.0",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.50", trigger=PaymentTrigger.ADVANCE,
                  override_mode="replace_node", target_node_id="N1", doc_version="SUPP-01", doc_role="supplement", page=1),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-01", doc_role="supplement", page=1),
        ),
    )
    scenarios.append((
        "OB19", "历史版本回放（生效日后按补充协议放行）",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_replay)),
        _ds(requested="50000.00", as_of=date(2026, 3, 25)),
        History(), True, {"normal"}, "60000.00",
    ))

    # OB20: 已付与在途分列核对（已确认 SUPP-01 提高首期至 50%=60,000，已付 10,000 + 在途 20,000 + 本次 20,000 = 50,000 放行）
    supp_50 = _doc(
        2, "SUPP-01", doc_role="supplement", effective_from=date(2026, 3, 1),
        confirmed_on=date(2026, 3, 1), total_amount=None, supersedes="V1.0",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.50", trigger=PaymentTrigger.ADVANCE,
                  override_mode="replace_node", target_node_id="N1", doc_version="SUPP-01", doc_role="supplement", page=1),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-01", doc_role="supplement", page=1),
        ),
    )
    scenarios.append((
        "OB20", "已付与在途金额分列核对（补充协议生效后放行）",
        ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_50)),
        _ds(requested="20000.00", as_of=DAY),
        _hist(("PAY-P1", "paid", "10000.00"), ("PAY-IF1", "in_flight", "20000.00")),
        True, {"normal"}, "已付 10000.00，在途 20000.00，剩余可付 30000.00",
    ))

    return scenarios


SCENARIOS = build_scenarios()


@pytest.mark.parametrize(
    "case_id,label,book,ds,hist,expected_pay,expected_codes,expected_snippet",
    SCENARIOS,
    ids=[row[0] for row in SCENARIOS],
)
def test_obligation_scenarios(case_id, label, book, ds, hist, expected_pay, expected_codes, expected_snippet):
    verdict, checks = evaluate_with_coverage(ds, hist, obligations=book)
    assert len(checks) == 15
    result = run_case(ds, hist, obligations=book)
    assert result.verdict() == verdict and result.coverage == checks
    assert result.can_pay == expected_pay, f"{case_id}({label}): {result.findings}"
    assert result.codes == expected_codes, f"{case_id}({label}): got {result.codes}"
    combined = result.report + "\n" + "\n".join(c.reason for c in checks) + "\n" + "\n".join(f.message for f in verdict.findings)
    assert expected_snippet in combined, f"{case_id}({label}): missing {expected_snippet!r} in {combined!r}"
    if expected_codes == {"payment_term_violation"}:
        assert any(e.kind == "clause" and e.page is not None for e in result.evidence)


def test_historical_replay_same_book_different_as_of():
    """同一台账在不同审核日回放，严格遵循生效日与确认日边界，绝不泄露未来变更。"""
    supp_replay = _doc(
        2, "SUPP-01", doc_role="supplement", effective_from=date(2026, 3, 20),
        signed_on=date(2026, 3, 18), submitted_on=date(2026, 3, 18), confirmed_on=date(2026, 3, 19),
        total_amount=None, supersedes="V1.0",
        obligations=(
            _node("N1", 1, stage="advance", label="预付款", ratio="0.50", trigger=PaymentTrigger.ADVANCE,
                  override_mode="replace_node", target_node_id="N1", doc_version="SUPP-01", doc_role="supplement", page=1),
            _node("N2", 2, stage="final", label="尾款", ratio="0.50", trigger=PaymentTrigger.ACCEPTANCE, days=30,
                  override_mode="replace_node", target_node_id="N2", doc_version="SUPP-01", doc_role="supplement", page=1),
        ),
    )
    book = ContractObligationBook(contract_no=CONTRACT_NO, supplier=SUPPLIER, version=2, documents=(_base_main(), supp_replay))
    before = run_case(_ds(requested="50000.00", as_of=date(2026, 3, 15)), History(), obligations=book)
    on_confirm_before_effective = run_case(_ds(requested="50000.00", as_of=date(2026, 3, 19)), History(), obligations=book)
    after = run_case(_ds(requested="50000.00", as_of=date(2026, 3, 25)), History(), obligations=book)
    assert not before.can_pay and before.codes == {"payment_term_violation"}
    assert not on_confirm_before_effective.can_pay and on_confirm_before_effective.codes == {"payment_term_violation"}
    assert after.can_pay and after.codes == {"normal"}
    sch_before = book.resolve(date(2026, 3, 15))
    sch_after = book.resolve(date(2026, 3, 25))
    assert sch_before.confirmed_versions == ("V1.0",)
    assert sch_after.confirmed_versions == ("V1.0", "SUPP-01")
    assert len(sch_after.diffs) == 2 and len(sch_after.superseded_obligations) == 2


def test_offline_extraction_and_verbatim_evidence_verification():
    """离线规则提取产生带真实页码与逐字引文的待确认建议；篡改引文或缺失页码均被拦截。"""
    main_text = (
        "[[PAGE 1]]\n"
        "合同编号：HT-2026-0042\n"
        "第二条 合同总金额：120000.00元。\n"
        "[[PAGE 2]]\n"
        "3.1 预付款 30%（N1），合同签订生效后支付。\n"
        "3.2 验收尾款 70%（N2），验收合格后30日内支付。\n"
    )
    pages = parse_paged_text(main_text)
    assert set(pages) == {1, 2}
    doc = extract_obligations_from_pages(
        contract_no=CONTRACT_NO, supplier=SUPPLIER, doc_version="V1.0", doc_role="main",
        source_file="main.txt", pages=pages, signed_on=date(2026, 1, 10),
        effective_from=date(2026, 1, 15), submitted_on=date(2026, 1, 15),
    )
    assert doc.status == "suggested"
    assert doc.total_amount == Money.of("120000.00")
    assert len(doc.obligations) == 2
    assert all(ob.evidence is not None and ob.evidence.verified and ob.evidence.page == 2 for ob in doc.obligations)

    report = verify_obligation_evidence(doc, pages=pages)
    assert report.ok and report.verified_nodes == ("N1", "N2")

    # 伪造引文被逐字校验拦截
    forged_ev = EvidenceRef.build(
        source_file="main.txt", source_hash=doc.source_hash, doc_version="V1.0", doc_role="main",
        clause_no="3.1", page=2, quote="这是原文中不存在的伪造条款 99%",
    )
    forged_doc = doc.model_copy(update={"obligations": (doc.obligations[0].model_copy(update={"evidence": forged_ev}),)})
    bad_report = verify_obligation_evidence(forged_doc, pages=pages)
    assert not bad_report.ok and bad_report.invalid_nodes[0][0] == "N1"

    # 无页码文本绝不编造 page=1
    unpaged = extract_obligations_from_pages(
        contract_no=CONTRACT_NO, supplier=SUPPLIER, doc_version="V1.0", doc_role="main",
        source_file="unpaged.txt", pages={}, unpaged_text="合同总金额：120000.00元\n3.1 预付款 100%（N1），合同生效后支付。",
        signed_on=date(2026, 1, 10), effective_from=date(2026, 1, 15), submitted_on=date(2026, 1, 15),
    )
    assert unpaged.obligations[0].evidence.page is None
    assert not unpaged.obligations[0].evidence.verified
    assert any("页码" in msg for msg in unpaged.issues)

    # 结合 investigation.source.ContractDocument 的 chunk_id 验证
    raw_bytes = "第一条 预付款 100%（N1），合同生效后支付。\n".encode("utf-8")
    cdoc = load_contract(raw_bytes, "main.txt", expected_sha256=sha256_hex(raw_bytes), source_type="txt")
    # TXT 无物理页码，ContractDocument chunk.page 为 None，必须拒绝无页码确认
    txt_ev = EvidenceRef.build(
        source_file="main.txt", source_hash=cdoc.doc_hash, doc_version="V1.0", doc_role="main",
        clause_no="第一条", page=1, quote="第一条 预付款 100%（N1），合同生效后支付。", chunk_id=cdoc.chunks[0].chunk_id,
    )
    txt_doc = _doc(1, "V1.0", total_amount="120000.00", obligations=(
        _node("N1", 1, ratio="1.00", status="suggested").model_copy(update={"evidence": txt_ev}),
    ), status="suggested").model_copy(update={"source_hash": cdoc.doc_hash})
    txt_report = verify_obligation_evidence(txt_doc, document=cdoc)
    assert not txt_report.ok and "页码" in txt_report.invalid_nodes[0][1]


def test_evidence_ref_forbids_verified_without_page():
    with pytest.raises(ValidationError):
        EvidenceRef.build(
            source_file="a.txt", source_hash=sha256_hex(b"x"), doc_version="V1.0", doc_role="main",
            clause_no="3.1", page=None, quote="预付款30%", verified=True,
        )


# ---------------------------------------------------------------- 应用层、持久化、并发与企业隔离

@pytest.fixture
def space():
    db = Database()
    yield Workspace(db, "owner-a", "合成企业甲")
    db.close()


MAIN_SOURCE = (
    "[[PAGE 1]]\n"
    "第二条 合同总金额：11300.00元。\n"
    "[[PAGE 2]]\n"
    "3.1 预付款 30%（N1），合同签订生效后支付。\n"
    "3.2 验收尾款 70%（N2），验收合格后30日内支付。\n"
)

SUPP_SOURCE = (
    "[[PAGE 1]]\n"
    "补充第1条 替代N1 预付款 50%，合同签订生效后支付。\n"
    "补充第2条 替代N2 验收尾款 50%，验收合格后5日内支付。\n"
)


def _submit_main(version=0, **over) -> ObligationSubmit:
    base = dict(
        contract_no="DEMO-C01",
        supplier=sample.SUPPLIER,
        version=version,
        doc_version="V1.0",
        doc_role="main",
        source_file="demo_main.txt",
        source_text=MAIN_SOURCE,
        signed_on=date(2026, 1, 10),
        effective_from=date(2026, 1, 15),
        effective_to=date(2099, 12, 31),
    )
    base.update(over)
    return ObligationSubmit(**base)


def _submit_supp(version=2, **over) -> ObligationSubmit:
    base = dict(
        contract_no="DEMO-C01",
        supplier=sample.SUPPLIER,
        version=version,
        doc_version="SUPP-01",
        doc_role="supplement",
        source_file="demo_supp.txt",
        source_text=SUPP_SOURCE,
        signed_on=date(2026, 2, 1),
        effective_from=date(2026, 2, 1),
        effective_to=date(2099, 12, 31),
        supersedes="V1.0",
    )
    base.update(over)
    return ObligationSubmit(**base)


def _upload_five_docs(space, *, demo=False, requested="5000.00"):
    ids = {}
    for kind, fields in sample.DOCUMENTS.items():
        draft = space.create(
            doc_type=kind, filename="synthetic.txt", source_hash="c" * 64,
            extraction=Extraction(kind, {}, "sample" if demo else "manual"),
        )
        values = dict(fields)
        if "lines" in values:
            values["lines"] = values["lines"].replace('"8"', '"10"')
        if "effective_to" in values:
            values["effective_to"] = "2099-12-31"
        if "requested_amount" in values:
            values["requested_amount"] = requested
        if "received_on" in values:
            values["received_on"] = (TODAY - timedelta(days=10)).isoformat()
        if "created_on" in values:
            values["created_on"] = (TODAY - timedelta(days=20)).isoformat()
        if "issued_on" in values:
            values["issued_on"] = (TODAY - timedelta(days=5)).isoformat()
        if "submitted_on" in values:
            values["submitted_on"] = TODAY.isoformat()
        ingest_api.confirm_document(draft.sid, values, store=space, revision=0)
        ids[kind.value] = draft.sid
    return ids


def _empty_ledger(space):
    ledger.import_csv(space, ledger.Import(version=0, as_of=TODAY.isoformat(), csv_text=ledger.HEADER, complete=True))


def test_app_extract_confirm_revoke_audit_and_stale_reservation(space):
    _empty_ledger(space)
    ids = _upload_five_docs(space, requested="5000.00")

    # 1. 提交主合同离线提取（待确认状态不得改变既有审核行为）
    suggested = ob_app.submit(space, _submit_main(version=0, idempotency_key="idem-main-1"), as_of=TODAY)
    assert suggested["version"] == 1
    assert not suggested["schedule"]["has_confirmed_baseline"]
    assert suggested["schedule"]["pending_versions"] == ["V1.0"]

    # 重复幂等提交不产生新版本
    dup = ob_app.submit(space, _submit_main(version=0, idempotency_key="idem-main-1"), as_of=TODAY)
    assert dup["duplicate"] and dup["version"] == 1

    # 未确认建议不影响正式额度（原上传合同为验收后全额 11300，故 5000 放行）
    pre_report = ingest_api.audit_bundle(ids, store=space, as_of=TODAY)
    assert pre_report["can_pay"] and pre_report["obligation_review"]["version"] == 1
    assert pre_report["obligation_review"]["pending_versions"] == ["V1.0"]
    pre_key = space.archive(pre_report)

    # 2. 人工确认主合同 V1.0（30% 预付=3390，70% 验收后30天未到期）
    pid_main = suggested["documents"][0]["proposal_id"]
    confirmed = ob_app.decide(
        space,
        ObligationDecision(
            contract_no="DEMO-C01", version=1, proposal_id=pid_main,
            action="confirm", reviewer="财务主管", reference="OB-APP-1",
        ),
        as_of=TODAY,
    )
    assert confirmed["version"] == 2 and confirmed["schedule"]["confirmed_versions"] == ["V1.0"]

    # 义务版本更新后，旧归档报告不能再登记在途
    with pytest.raises(WorkspaceError, match="合同付款义务或补充协议版本已更新"):
        ledger.reserve(space, pre_key)

    # 重新审核：5000 > 3390，应报 payment_term_violation
    blocked = ingest_api.audit_bundle(ids, store=space, as_of=TODAY)
    assert not blocked["can_pay"] and blocked["actual"] == ["payment_term_violation"]
    assert blocked["obligation_review"]["due_amount"] == "3390.00"

    # 3. 提交补充协议 SUPP-01（待确认状态不得放行 5000！）
    supp_sug = ob_app.submit(space, _submit_supp(version=2), as_of=TODAY)
    assert supp_sug["version"] == 3
    still_blocked = ingest_api.audit_bundle(ids, store=space, as_of=TODAY)
    assert not still_blocked["can_pay"] and still_blocked["obligation_review"]["due_amount"] == "3390.00"
    assert still_blocked["obligation_review"]["pending_versions"] == ["SUPP-01"]

    # 4. 人工确认补充协议 SUPP-01（50% 预付 + 50% 验收后5日内，验收已满10日 → 11300 全额到期）
    pid_supp = next(d["proposal_id"] for d in supp_sug["documents"] if d["doc_version"] == "SUPP-01")
    supp_conf = ob_app.decide(
        space,
        ObligationDecision(
            contract_no="DEMO-C01", version=3, proposal_id=pid_supp,
            action="confirm", reviewer="财务主管", reference="OB-APP-2",
        ),
        as_of=TODAY,
    )
    assert supp_conf["version"] == 4
    assert supp_conf["schedule"]["confirmed_versions"] == ["V1.0", "SUPP-01"]
    assert len(supp_conf["schedule"]["diffs"]) == 2

    passed = ingest_api.audit_bundle(ids, store=space, as_of=TODAY)
    assert passed["can_pay"] and passed["obligation_review"]["due_amount"] == "11300.00"
    passed_key = space.archive(passed)

    # 5. 撤销补充协议 SUPP-01 → 回退至主合同 V1.0，旧报告登记被拒，重审再次被拦
    revoked = ob_app.decide(
        space,
        ObligationDecision(
            contract_no="DEMO-C01", version=4, proposal_id=pid_supp,
            action="revoke", reviewer="财务主管", reference="OB-REV-1", note="补充协议作废",
        ),
        as_of=TODAY,
    )
    assert revoked["version"] == 5 and revoked["schedule"]["confirmed_versions"] == ["V1.0"]
    assert revoked["schedule"]["revoked_versions"] == ["SUPP-01"]
    with pytest.raises(WorkspaceError, match="版本已更新"):
        ledger.reserve(space, passed_key)
    after_revoke = ingest_api.audit_bundle(ids, store=space, as_of=TODAY)
    assert not after_revoke["can_pay"] and after_revoke["actual"] == ["payment_term_violation"]
    # 归档历史报告不可变，保持当时结论
    assert space.read_report(passed_key)["can_pay"] is True
    # 数据库保留全部 5 条不可变版本记录
    with space.db.transaction() as q:
        assert len(q("SELECT version FROM sg_obligations WHERE contract_no=?", ("DEMO-C01",)).fetchall()) == 5


def test_app_rejects_unverified_missing_page_conflict_and_duplicate(space):
    # 无页码文本禁止确认生效
    unpaged = ob_app.submit(
        space,
        _submit_main(version=0, source_text="合同总金额：11300.00元\n3.1 预付款 100%（N1），合同生效后支付。"),
        as_of=TODAY,
    )
    pid = unpaged["documents"][0]["proposal_id"]
    with pytest.raises(WorkspaceError, match="证据未通过底本核验"):
        ob_app.decide(
            space,
            ObligationDecision(
                contract_no="DEMO-C01", version=1, proposal_id=pid,
                action="confirm", reviewer="R1", reference="REF-BAD-1",
            ),
            as_of=TODAY,
        )

    # 正常主合同确认后，尝试提交模糊覆盖补充协议，确认时必须被冲突检测拒绝
    other_contract = "DEMO-C02"
    m = ob_app.submit(space, _submit_main(version=0, contract_no=other_contract), as_of=TODAY)
    ob_app.decide(
        space,
        ObligationDecision(
            contract_no=other_contract, version=1, proposal_id=m["documents"][0]["proposal_id"],
            action="confirm", reviewer="R1", reference="REF-C2-1",
        ),
        as_of=TODAY,
    )
    # 重复版本号拒绝
    with pytest.raises(WorkspaceError, match="已存在"):
        ob_app.submit(space, _submit_main(version=2, contract_no=other_contract), as_of=TODAY)

    # 模糊补充协议（未声明替代/覆盖关键词，且与 N1 冲突）
    amb = ob_app.submit(
        space,
        ObligationSubmit(
            contract_no=other_contract, supplier=sample.SUPPLIER, version=2,
            doc_version="SUPP-AMB", doc_role="supplement", source_file="amb.txt",
            source_text="[[PAGE 1]]\n补充第1条 预付款 40%（N1），合同生效后支付。\n",
            signed_on=date(2026, 2, 1), effective_from=date(2026, 2, 1),
        ),
        as_of=TODAY,
    )
    pid_amb = next(d["proposal_id"] for d in amb["documents"] if d["doc_version"] == "SUPP-AMB")
    with pytest.raises(WorkspaceError, match="冲突或金额异常"):
        ob_app.decide(
            space,
            ObligationDecision(
                contract_no=other_contract, version=3, proposal_id=pid_amb,
                action="confirm", reviewer="R1", reference="REF-C2-AMB",
            ),
            as_of=TODAY,
        )


def test_workspace_isolation_and_demo_never_reads_obligations(space):
    ob_app.submit(space, _submit_main(version=0), as_of=TODAY)
    other = Workspace(space.db, "owner-b", "合成企业乙")
    assert ob_app.read(other, "DEMO-C01").version == 0
    # 访客拒绝访问
    guest = Workspace(space.db, "guest-1", "")
    with pytest.raises(WorkspaceError) as exc:
        ob_app.read(guest, "DEMO-C01")
    assert exc.value.status == 403
    # 模拟五单绝不读取企业合同义务台账
    demo_ids = _upload_five_docs(space, demo=True, requested="11300.00")
    demo_report = ingest_api.audit_bundle(demo_ids, store=space, scenario="empty", as_of=TODAY)
    assert "obligation_review" not in demo_report


def _race_confirm(space):
    suggested = ob_app.submit(space, _submit_main(version=0), as_of=TODAY)
    pid = suggested["documents"][0]["proposal_id"]

    def worker(idx: int):
        try:
            res = ob_app.decide(
                space,
                ObligationDecision(
                    contract_no="DEMO-C01", version=1, proposal_id=pid,
                    action="confirm", reviewer=f"R{idx}", reference=f"RACE-REF-{idx}",
                ),
                as_of=TODAY,
            )
            return res["version"]
        except WorkspaceError as exc:
            return exc.status

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(worker, range(2))) == [2, 409]


def test_concurrent_confirm_optimistic_lock(space):
    _race_confirm(space)


def test_http_guest_denied_and_float_rejected(http):
    _, client = http
    guest = client()
    with pytest.raises(HTTPError) as err:
        guest("obligations?contract_no=DEMO-C01")
    assert err.value.code == 403
    with pytest.raises(HTTPError) as err:
        guest("obligations/extract", _submit_main(version=0).model_dump(mode="json"))
    assert err.value.code == 403
    # 浮点数金额被严格拒绝（400）
    bad_payload = _submit_main(version=0).model_dump(mode="json")
    bad_payload["total_amount"] = 120000.5
    with pytest.raises(HTTPError) as err:
        guest("obligations/extract", bad_payload)
    assert err.value.code == 400


@pytest.mark.skipif(not PG, reason="需要独立 PostgreSQL")
def test_postgres_obligations_persistence_and_isolation(http):
    state, client = http
    state.database = Database(PG, signup="local")
    a, b = client(), client()
    for browser in (a, b):
        browser("register", dict(company="合成企业", login=secrets.token_hex(8), invite="local",
                                 password=secrets.token_hex(12)))
    extracted = a("obligations/extract", _submit_main(version=0).model_dump(mode="json"))
    assert extracted["version"] == 1
    pid = extracted["documents"][0]["proposal_id"]
    confirmed = a("obligations/confirm", ObligationDecision(
        contract_no="DEMO-C01", version=1, proposal_id=pid,
        action="confirm", reviewer="R1", reference="PG-OB-1",
    ).model_dump(mode="json"))
    assert confirmed["version"] == 2
    query = "obligations?" + urlencode({"contract_no": "DEMO-C01", "as_of": TODAY.isoformat()})
    assert a(query)["version"] == 2 and b(query)["version"] == 0
    # 独立连接重启后持久化完整
    _race_confirm(Database(PG).resolve(
        Database(PG, signup="local").authenticate(
            dict(company="并发测", login=secrets.token_hex(8), invite="local", password=secrets.token_hex(12)),
            create=True,
        )
    ))
