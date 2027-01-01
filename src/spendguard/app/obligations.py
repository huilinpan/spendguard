"""按企业与合同号追加不可变的合同付款义务、补充协议提取与人工确认/撤销记录（SG-05）。"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from ..contracts import Money, q2
from ..contracts.obligations import (
    ContractObligationBook,
    ContractVersionDoc,
    EvidenceRef,
    ObligationConfirmation,
    PaymentObligation,
    extract_obligations_from_pages,
    pages_digest,
    parse_paged_text,
    text_sha256,
    verify_evidence_against_pages,
)
from ..contracts.payees import supplier_key
from .workspace import WorkspaceError
from ..match.schedule import evaluate_monthly_obligation
from .procurement_preview import schedule_view

DDL = """CREATE TABLE IF NOT EXISTS sg_obligations (
    owner TEXT NOT NULL REFERENCES sg_accounts(id), contract_no TEXT NOT NULL,
    version INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(owner, contract_no, version))"""


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("合同付款义务与补充协议管理仅限已登录企业", 403)


def _contract_key(contract_no: str) -> str:
    key = contract_no.strip()
    if not key or len(key) > 64 or not key.isprintable():
        raise WorkspaceError("请提供完整合同编号")
    return key


def _lock(q, space) -> None:
    # 与在途登记、账户备案共用企业行锁。内存 SQLite 由 Database.transaction 串行化。
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load(q, owner: str, contract_no: str) -> tuple[ContractObligationBook, list[ContractVersionDoc]]:
    rows = q(
        "SELECT version,body FROM sg_obligations WHERE owner=? AND contract_no=? ORDER BY version",
        (owner, contract_no),
    ).fetchall()
    trail: list[ContractVersionDoc] = []
    latest: dict[str, ContractVersionDoc] = {}
    supplier = ""
    for _, body in rows:
        entry = ContractVersionDoc.model_validate_json(body)
        trail.append(entry)
        latest[entry.proposal_id] = entry
        if not supplier:
            supplier = entry.supplier
    book = ContractObligationBook(
        contract_no=contract_no,
        supplier=supplier or "未登记供应商",
        version=rows[-1][0] if rows else 0,
        documents=tuple(latest.values()),
        prior_confirmations=tuple(d for d in trail if d.status == "confirmed"
                                  and latest[d.proposal_id].status == "revoked"),
    )
    return book, trail


def read(space, contract_no: str) -> ContractObligationBook:
    _company(space)
    key = _contract_key(contract_no)
    with space.db.transaction() as q:
        book, _ = _load(q, space.owner, key)
    return book


def read_if_present(space, contract_no: str) -> ContractObligationBook | None:
    if not space.company:
        return None
    key = contract_no.strip()
    if not key or len(key) > 64 or not key.isprintable():
        return None
    with space.db.transaction() as q:
        book, _ = _load(q, space.owner, key)
    return book if book.version > 0 else None


def check_reservation(q, space, contract_no: str, version: int) -> None:
    _lock(q, space)
    current = q(
        "SELECT MAX(version) FROM sg_obligations WHERE owner=? AND contract_no=?",
        (space.owner, _contract_key(contract_no)),
    ).fetchone()[0] or 0
    if current != version:
        raise WorkspaceError("合同付款义务或补充协议版本已更新，请重新审核", 409)


def view(book: ContractObligationBook, day: date, *, duplicate: bool = False) -> dict[str, Any]:
    schedule = book.resolve(day)
    docs_out = []
    for doc in sorted(book.documents, key=lambda d: d.version):
        docs_out.append({
            "version": doc.version,
            "proposal_id": doc.proposal_id,
            "idempotency_key": doc.idempotency_key,
            "contract_no": doc.contract_no,
            "supplier": doc.supplier,
            "doc_version": doc.doc_version,
            "doc_role": doc.doc_role,
            "source_file": doc.source_file,
            "source_hash": doc.source_hash,
            "signed_on": doc.signed_on.isoformat(),
            "effective_from": doc.effective_from.isoformat(),
            "effective_to": doc.effective_to.isoformat() if doc.effective_to else None,
            "supersedes": doc.supersedes,
            "total_amount": format(doc.total_amount.amount, ".2f") if doc.total_amount else None,
            "currency": doc.total_amount.currency if doc.total_amount else "CNY",
            "status": doc.status,
            "submitted_on": doc.submitted_on.isoformat(),
            "extraction_source": doc.extraction_source,
            "confirmation": doc.confirmation.model_dump(mode="json") if doc.confirmation else None,
            "issues": list(doc.issues),
            "obligations": [
                {
                    "node_id": ob.node_id,
                    "seq": ob.seq,
                    "stage": ob.stage,
                    "label": ob.label,
                    "ratio": str(ob.ratio) if ob.ratio is not None else None,
                    "amount": format(ob.amount.amount, ".2f") if ob.amount else None,
                    "trigger": ob.trigger.value,
                    "days_after_trigger": ob.days_after_trigger,
                    "anchor_date": ob.anchor_date.isoformat() if ob.anchor_date else None,
                    "requires_acceptance": ob.requires_acceptance,
                    "acceptance_condition": ob.acceptance_condition,
                    "override_mode": ob.override_mode,
                    "target_node_id": ob.target_node_id,
                    "status": ob.status,
                    "evidence": ob.evidence.model_dump(mode="json") if ob.evidence else None,
                }
                for ob in doc.obligations
            ],
        })
    return {
        "contract_no": book.contract_no,
        "supplier": book.supplier if book.version > 0 else "",
        "version": book.version,
        "as_of": day.isoformat(),
        "duplicate": duplicate,
        "documents": docs_out,
        "schedule": {
            "has_confirmed_baseline": schedule.has_confirmed_baseline,
            "confirmed_versions": list(schedule.confirmed_versions),
            "pending_versions": list(schedule.pending_versions),
            "not_yet_effective_versions": list(schedule.not_yet_effective_versions),
            "expired_versions": list(schedule.expired_versions),
            "revoked_versions": list(schedule.revoked_versions),
            "effective_total": format(schedule.effective_total_amount.amount, ".2f")
            if schedule.effective_total_amount else None,
            "currency": schedule.effective_total_amount.currency if schedule.effective_total_amount else "CNY",
            "total_amount_version": schedule.total_amount_version,
            "active_obligations": [
                {
                    "node_id": item.obligation.node_id,
                    "seq": item.obligation.seq,
                    "stage": item.obligation.stage,
                    "label": item.obligation.label,
                    "ratio": str(item.resolved_ratio) if item.resolved_ratio is not None else None,
                    "amount": format(item.resolved_amount.amount, ".2f") if item.resolved_amount else None,
                    "trigger": item.obligation.trigger.value,
                    "days_after_trigger": item.obligation.days_after_trigger,
                    "anchor_date": item.obligation.anchor_date.isoformat() if item.obligation.anchor_date else None,
                    "monthly_plan": schedule_view(evaluate_monthly_obligation(
                        item, schedule.superseded_obligations, schedule.effective_total_amount, day))
                    if item.obligation.trigger.value == "monthly" and schedule.effective_total_amount else None,
                    "requires_acceptance": item.obligation.requires_acceptance,
                    "acceptance_condition": item.obligation.acceptance_condition,
                    "source_doc_version": item.source_doc_version,
                    "source_doc_role": item.source_doc_role,
                    "effective_from": item.effective_from.isoformat(),
                    "history_versions": list(item.history_versions),
                    "confirmation": item.confirmation.model_dump(mode="json") if item.confirmation else None,
                    "evidence": item.obligation.evidence.model_dump(mode="json") if item.obligation.evidence else None,
                }
                for item in schedule.active_obligations
            ],
            "superseded_obligations": [
                {
                    "node_id": item.obligation.node_id,
                    "label": item.obligation.label,
                    "source_doc_version": item.source_doc_version,
                    "superseded_by": item.superseded_by,
                    "evidence": item.obligation.evidence.model_dump(mode="json") if item.obligation.evidence else None,
                }
                for item in schedule.superseded_obligations
            ],
            "diffs": [d.model_dump(mode="json") for d in schedule.diffs],
            "pending_diffs": [d.model_dump(mode="json") for d in schedule.pending_diffs],
            "conflicts": [c.model_dump(mode="json") for c in schedule.conflicts],
            "warnings": list(schedule.warnings),
        },
    }


def _build_structured_doc(
    *,
    body,
    version: int,
    today: date,
    pages: dict[int, str],
) -> ContractVersionDoc:
    src_hash = pages_digest(pages) if pages else text_sha256(body.source_text.replace("\r\n", "\n"))
    issues: list[str] = []
    if not pages:
        issues.append("原文缺少分页标记，无法核验页码，禁止编造页码")

    total_money = Money(amount=q2(Decimal(body.total_amount)), currency=body.currency) if body.total_amount else None
    total_ev: EvidenceRef | None = None
    if body.total_amount_quote:
        ev, issue = verify_evidence_against_pages(
            EvidenceRef.build(
                source_file=body.source_file,
                source_hash=src_hash,
                doc_version=body.doc_version,
                doc_role=body.doc_role,
                clause_no=body.total_amount_clause_no or "总额条款",
                page=body.total_amount_page,
                quote=body.total_amount_quote,
            ),
            pages,
            expected_source_hash=src_hash,
        )
        total_ev = ev
        if issue:
            issues.append(issue)

    obs: list[PaymentObligation] = []
    for idx, item in enumerate(body.obligations, start=1):
        ev: EvidenceRef | None = None
        if item.quote:
            ev, issue = verify_evidence_against_pages(
                EvidenceRef.build(
                    source_file=body.source_file,
                    source_hash=src_hash,
                    doc_version=body.doc_version,
                    doc_role=body.doc_role,
                    clause_no=item.clause_no or f"条款-{idx}",
                    page=item.page,
                    quote=item.quote,
                ),
                pages,
                expected_source_hash=src_hash,
            )
            if issue:
                issues.append(f"{item.node_id}: {issue}")
        else:
            issues.append(f"{item.node_id}: 缺少条款引文")
        obs.append(
            PaymentObligation(
                node_id=item.node_id,
                seq=item.seq,
                stage=item.stage,
                label=item.label,
                ratio=Decimal(item.ratio) if item.ratio is not None else None,
                amount=Money(amount=q2(Decimal(item.amount)), currency=body.currency)
                if item.amount is not None else None,
                cap_amount=Money(amount=q2(Decimal(item.cap_amount)), currency=body.currency)
                if item.cap_amount is not None else None,
                trigger=item.trigger,
                days_after_trigger=item.days_after_trigger,
                anchor_date=item.anchor_date,
                condition_text=item.condition_text,
                requires_acceptance=item.requires_acceptance,
                acceptance_condition=item.acceptance_condition,
                override_mode=item.override_mode,
                target_node_id=item.target_node_id,
                evidence=ev,
                status="suggested",
            )
        )

    return ContractVersionDoc(
        version=version,
        idempotency_key=body.idempotency_key,
        contract_no=body.contract_no,
        supplier=body.supplier,
        doc_version=body.doc_version,
        doc_role=body.doc_role,
        source_file=body.source_file,
        source_hash=src_hash,
        signed_on=body.signed_on,
        effective_from=body.effective_from,
        effective_to=body.effective_to,
        supersedes=body.supersedes,
        total_amount=total_money,
        total_amount_evidence=total_ev,
        requires_acceptance=body.requires_acceptance,
        obligations=tuple(obs),
        status="suggested",
        submitted_on=today,
        extraction_source=body.extraction_source,
        issues=tuple(dict.fromkeys(issues)),
    )


def submit(space, body, *, as_of: date | None = None) -> dict[str, Any]:
    """提取或登记一份待确认的主合同/补充协议（绝不自动生效）。"""
    _company(space)
    key = _contract_key(body.contract_no)
    today = date.today()
    pages = parse_paged_text(body.source_text)
    with space.db.transaction() as q:
        _lock(q, space)
        book, trail = _load(q, space.owner, key)
        # 幂等键优先检查（跨重试与重复提交不重复建版本）
        if body.idempotency_key:
            same_idem = next((d for d in trail if d.idempotency_key == body.idempotency_key), None)
            if same_idem is not None:
                expected_hash = pages_digest(pages) if pages else text_sha256(body.source_text.replace("\r\n", "\n"))
                if (
                    same_idem.doc_version == body.doc_version
                    and same_idem.doc_role == body.doc_role
                    and same_idem.source_hash == expected_hash
                ):
                    return view(book, as_of or today, duplicate=True)
                raise WorkspaceError("幂等键已用于不同内容的合同版本，请更换提交标识", 409)
        if book.version != body.version:
            raise WorkspaceError("合同义务版本已更新，请刷新后重试", 409)
        if book.version > 0 and supplier_key(book.supplier) != supplier_key(body.supplier):
            raise WorkspaceError("供应商名称与该合同已有台账不一致，禁止跨合同或跨主体混用", 400)
        if body.doc_role == "supplement" and not any(
            d.doc_role == "main" and d.status != "revoked" for d in book.documents
        ):
            raise WorkspaceError("请先登记该合同的主合同版本，再提交补充协议", 400)

        try:
            if body.obligations:
                entry = _build_structured_doc(body=body, version=book.version + 1, today=today, pages=pages)
            else:
                fallback_total = (
                    Money(amount=q2(Decimal(body.total_amount)), currency=body.currency)
                    if body.total_amount else None
                )
                entry = extract_obligations_from_pages(
                    contract_no=key,
                    supplier=body.supplier,
                    doc_version=body.doc_version,
                    doc_role=body.doc_role,
                    source_file=body.source_file,
                    pages=pages,
                    signed_on=body.signed_on,
                    effective_from=body.effective_from,
                    effective_to=body.effective_to,
                    supersedes=body.supersedes,
                    submitted_on=today,
                    version=book.version + 1,
                    currency=body.currency,
                    idempotency_key=body.idempotency_key,
                    fallback_total_amount=fallback_total,
                    unpaged_text=None if pages else body.source_text,
                )
        except ValueError as exc:
            raise WorkspaceError(f"合同义务数据校验失败：{exc}") from exc

        # 防止同版本号或同原文哈希重复提交（未撤销的）
        for existing in book.documents:
            if existing.status == "revoked":
                continue
            if existing.doc_version == entry.doc_version:
                raise WorkspaceError(f"合同版本 {entry.doc_version} 已存在，请勿重复提交", 409)
            if existing.source_hash == entry.source_hash and existing.doc_role == entry.doc_role:
                raise WorkspaceError("相同原文内容已提交，请勿重复登记", 409)

        added = q(
            "INSERT INTO sg_obligations(owner,contract_no,version,body) VALUES (?,?,?,?) "
            "ON CONFLICT(owner,contract_no,version) DO NOTHING",
            (space.owner, key, book.version + 1, entry.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("合同义务版本已更新，请刷新后重试", 409)
        updated_book, _ = _load(q, space.owner, key)
        return view(updated_book, as_of or today)


def decide(space, body, *, as_of: date | None = None) -> dict[str, Any]:
    """人工确认或撤销一份合同/补充协议版本。"""
    _company(space)
    key = _contract_key(body.contract_no)
    today = date.today()
    with space.db.transaction() as q:
        _lock(q, space)
        book, trail = _load(q, space.owner, key)
        if book.version != body.version:
            raise WorkspaceError("合同义务版本已更新，请刷新后核对", 409)
        target = next((d for d in book.documents if d.proposal_id == body.proposal_id), None)
        if target is None:
            raise WorkspaceError("未找到对应的合同版本提案", 404)
        if any(d.confirmation and d.confirmation.reference == body.reference for d in trail):
            raise WorkspaceError("该合同的确认/撤销凭据号已使用，请勿重复提交", 409)

        if body.action == "confirm":
            if target.status != "suggested":
                raise WorkspaceError("只有待确认状态的版本才能执行确认", 409)
            if target.doc_role == "main" and not target.obligations:
                raise WorkspaceError("主合同至少需要一条经核验的付款义务节点才能确认")
            if target.doc_role == "supplement" and not target.obligations and target.total_amount is None:
                raise WorkspaceError("补充协议未包含付款节点或合同总额变更，无法确认")
            for ob in target.obligations:
                if ob.evidence is None or ob.evidence.page is None or not ob.evidence.verified:
                    issue = ob.evidence.verify_issue if ob.evidence else "缺少引文与页码"
                    raise WorkspaceError(f"节点 {ob.node_id} 证据未通过底本核验（{issue}），禁止确认生效")
            if target.total_amount is not None:
                ev = target.total_amount_evidence
                if ev is None or ev.page is None or not ev.verified:
                    raise WorkspaceError("合同总额缺少经核验的页码与条款引文，禁止确认生效")
                figures = re.findall(r"(?<![\d.,])\d[\d,]*(?:\.\d{1,2})?(?![\d.,])", ev.quote)
                if not any(Decimal(s.replace(",", "")) == target.total_amount.amount for s in figures):
                    raise WorkspaceError("合同总额与引文数字不符，请核实金额")

            confirmed_obligations = tuple(
                ob.model_copy(update={"status": "confirmed"}) for ob in target.obligations
            )
            new_entry = ContractVersionDoc(
                **{
                    **target.model_dump(),
                    "version": book.version + 1,
                    "status": "confirmed",
                    "obligations": confirmed_obligations,
                    "confirmation": ObligationConfirmation(
                        status="confirmed",
                        reviewer=body.reviewer,
                        confirmed_on=today,
                        reference=body.reference,
                        note=body.note,
                    ),
                }
            )
            # 确认前预演合并：如存在模糊覆盖、同日冲突或节点累计金额异常，拒绝确认
            preview_docs = tuple(
                new_entry if d.proposal_id == target.proposal_id else d for d in book.documents
            )
            preview_book = ContractObligationBook(
                contract_no=book.contract_no,
                supplier=book.supplier,
                version=book.version + 1,
                documents=preview_docs,
            )
            probe_day = max(today, new_entry.effective_from)
            preview_schedule = preview_book.resolve(probe_day)
            if preview_schedule.conflicts:
                reasons = "；".join(c.message for c in preview_schedule.conflicts)
                raise WorkspaceError(f"合并校验存在冲突或金额异常，无法确认生效：{reasons}")
        else:
            if target.status != "confirmed":
                raise WorkspaceError("只有已确认版本才能执行撤销", 409)
            revoked_obligations = tuple(
                ob.model_copy(update={"status": "revoked"}) for ob in target.obligations
            )
            new_entry = ContractVersionDoc(
                **{
                    **target.model_dump(),
                    "version": book.version + 1,
                    "status": "revoked",
                    "obligations": revoked_obligations,
                    "confirmation": ObligationConfirmation(
                        status="revoked",
                        reviewer=body.reviewer,
                        confirmed_on=today,
                        reference=body.reference,
                        note=body.note,
                    ),
                }
            )

        added = q(
            "INSERT INTO sg_obligations(owner,contract_no,version,body) VALUES (?,?,?,?) "
            "ON CONFLICT(owner,contract_no,version) DO NOTHING",
            (space.owner, key, book.version + 1, new_entry.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("合同义务版本已更新，请刷新后核对", 409)
        updated_book, _ = _load(q, space.owner, key)
        return view(updated_book, as_of or today)


__all__ = [
    "DDL",
    "check_reservation",
    "decide",
    "read",
    "read_if_present",
    "submit",
    "view",
]
