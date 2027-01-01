"""合同付款义务与补充协议核对（SG-05 · V2.0）。

硬约束：
- 只采信截至审核日 as_of 已人工确认且已生效的版本链。
- 未确认的提取建议与未生效补充协议绝不改变正式合同总额、到期额度、已付/在途金额或剩余额度。
- 跨合同/错供应商归属、版本冲突、缺失证据/页码或节点总额异常均转人工复核。
- 所有金额与比例使用 Decimal / Money 精确计算。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ..contracts import DocumentSet, Finding, History, Money, PaymentTrigger, q2
from ..contracts.obligations import (
    STAGE_LABELS,
    TRIGGER_LABELS,
    ContractObligationBook,
    EffectiveSchedule,
    ResolvedObligation,
)
from ..contracts.payees import supplier_key
from .anomaly import AnomalyCode as Code, spec
from .coverage import Status
from .schedule import ScheduledInstallment, evaluate_monthly_obligation

if TYPE_CHECKING:
    from .engine import MatchConfig


@dataclass(frozen=True)
class ObligationNodeStatus:
    node_id: str
    seq: int
    stage: str
    label: str
    source_doc_version: str
    source_doc_role: str
    amount: Money
    ratio: Decimal | None
    trigger: str
    days_after_trigger: int
    due_on: date | None
    is_due: bool
    due_reason: str
    requires_acceptance: bool
    acceptance_condition: str
    clause_no: str | None
    page: int | None
    source_file: str | None
    quote: str | None
    verified: bool
    confirmed_by: str | None
    confirmed_on: date | None
    planned_amount: Money | None = None
    cap_amount: Money | None = None
    due_amount: Money | None = None
    installments: tuple[ScheduledInstallment, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "seq": self.seq,
            "stage": self.stage,
            "stage_label": STAGE_LABELS.get(self.stage, self.stage),
            "label": self.label,
            "source_doc_version": self.source_doc_version,
            "source_doc_role": self.source_doc_role,
            "amount": format(self.amount.amount, ".2f"),
            "planned_amount": format(self.planned_amount.amount, ".2f") if self.planned_amount is not None else format(self.amount.amount, ".2f"),
            "cap_amount": format(self.cap_amount.amount, ".2f") if self.cap_amount is not None else None,
            "due_amount": format(self.due_amount.amount, ".2f") if self.due_amount is not None else (format(self.amount.amount, ".2f") if self.is_due else "0.00"),
            "currency": self.amount.currency,
            "ratio": str(self.ratio) if self.ratio is not None else None,
            "trigger": self.trigger,
            "days_after_trigger": self.days_after_trigger,
            "due_on": self.due_on.isoformat() if self.due_on else None,
            "is_due": self.is_due,
            "due_reason": self.due_reason,
            "requires_acceptance": self.requires_acceptance,
            "acceptance_condition": self.acceptance_condition,
            "clause_no": self.clause_no,
            "page": self.page,
            "source_file": self.source_file,
            "quote": self.quote,
            "verified": self.verified,
            "confirmed_by": self.confirmed_by,
            "confirmed_on": self.confirmed_on.isoformat() if self.confirmed_on else None,
            "installments": [inst.to_dict() for inst in self.installments],
        }


@dataclass(frozen=True)
class ObligationReview:
    """单次付款审核中合同义务与补充协议核对的完整确定性结果。"""

    applies: bool  # True 表示已启用经确认的义务基线接管合同总额与分期额度计算
    book_version: int
    schedule: EffectiveSchedule | None
    effective_total: Money
    due: Decimal
    committed_paid: Decimal
    committed_in_flight: Decimal
    remaining_due: Decimal
    remaining_contract: Decimal
    nodes: tuple[ObligationNodeStatus, ...]
    cumulative_status: Status
    cumulative_reason: str
    term_status: Status
    term_reason: str
    requires_acceptance: bool
    findings: tuple[Finding, ...]
    evidence: tuple[tuple[str, int | None, str], ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        sch = self.schedule
        return {
            "version": self.book_version,
            "applies": self.applies,
            "contract_no": sch.contract_no if sch else "",
            "as_of": sch.as_of.isoformat() if sch else "",
            "confirmed_versions": list(sch.confirmed_versions) if sch else [],
            "pending_versions": list(sch.pending_versions) if sch else [],
            "not_yet_effective_versions": list(sch.not_yet_effective_versions) if sch else [],
            "expired_versions": list(sch.expired_versions) if sch else [],
            "revoked_versions": list(sch.revoked_versions) if sch else [],
            "effective_total": format(self.effective_total.amount, ".2f"),
            "currency": self.effective_total.currency,
            "due_amount": format(self.due, ".2f"),
            "committed_paid": format(self.committed_paid, ".2f"),
            "committed_in_flight": format(self.committed_in_flight, ".2f"),
            "remaining_due": format(self.remaining_due, ".2f"),
            "remaining_contract": format(self.remaining_contract, ".2f"),
            "term_status": self.term_status,
            "term_reason": self.term_reason,
            "nodes": [n.to_dict() for n in self.nodes],
            "superseded": [
                {
                    "node_id": item.obligation.node_id,
                    "label": item.obligation.label,
                    "source_doc_version": item.source_doc_version,
                    "superseded_by": item.superseded_by,
                    "summary": item.obligation.summary_text(self.effective_total),
                    "clause_no": item.obligation.evidence.clause_no if item.obligation.evidence else None,
                    "page": item.obligation.evidence.page if item.obligation.evidence else None,
                    "quote": item.obligation.evidence.quote if item.obligation.evidence else None,
                }
                for item in (sch.superseded_obligations if sch else ())
            ],
            "diffs": [d.model_dump(mode="json") for d in (sch.diffs if sch else ())],
            "pending_diffs": [d.model_dump(mode="json") for d in (sch.pending_diffs if sch else ())],
            "pending_obligations": [
                {
                    "node_id": ob.node_id,
                    "label": ob.label,
                    "stage": ob.stage,
                    "summary": ob.summary_text(self.effective_total),
                    "override_mode": ob.override_mode,
                    "target_node_id": ob.target_node_id,
                    "doc_version": ob.evidence.doc_version if ob.evidence else None,
                    "clause_no": ob.evidence.clause_no if ob.evidence else None,
                    "page": ob.evidence.page if ob.evidence else None,
                    "quote": ob.evidence.quote if ob.evidence else None,
                    "verified": ob.evidence.verified if ob.evidence else False,
                    "verify_issue": ob.evidence.verify_issue if ob.evidence else "缺少证据",
                }
                for ob in (sch.pending_obligations if sch else ())
            ],
            "conflicts": [c.model_dump(mode="json") for c in (sch.conflicts if sch else ())],
            "warnings": list(self.warnings),
        }


def _mk(code: Code, *, field_path: str, message: str, expected=None, actual=None, delta=None,
        clause_no=None, evidence=()) -> Finding:
    s = spec(code)
    return Finding(
        code=code.value,
        severity=s.default_severity,
        disposition=s.disposition,
        field_path=field_path,
        expected=expected,
        actual=actual,
        delta=delta,
        clause_no=clause_no,
        evidence=evidence,
        message=message,
    )


def _node_due_state(
    item: ResolvedObligation,
    effective_total: Money,
    ds: DocumentSet,
    *,
    superseded: tuple[ResolvedObligation, ...] = (),
) -> tuple[ObligationNodeStatus, bool]:
    ob = item.obligation
    amt = item.resolved_amount or ob.resolved_amount(effective_total)
    planned_amt = ob.resolved_planned_amount(effective_total)
    receipts = ds.all_goods_receipts()
    total_gr_acc = sum((g.total_accepted for g in receipts), Decimal("0"))
    latest_gr_date = max((g.received_on for g in receipts), default=None)
    due_on: date | None = None
    is_due = False
    partial = False
    reason = ""
    node_due_money = Money(amount=Decimal("0.00"), currency=amt.currency)
    installments: tuple[ScheduledInstallment, ...] = ()

    if ob.trigger is PaymentTrigger.ADVANCE:
        due_on = item.effective_from + timedelta(days=ob.days_after_trigger)
        is_due = due_on <= ds.as_of
        if is_due:
            node_due_money = amt
        reason = f"生效日 {item.effective_from} + {ob.days_after_trigger} 天 = {due_on}（{'已到期' if is_due else '未到期'}）"
    elif ob.trigger in (PaymentTrigger.DELIVERY, PaymentTrigger.ACCEPTANCE):
        if not receipts:
            reason = "尚无收货/验收记录，未到期"
        elif ob.requires_acceptance and total_gr_acc <= 0:
            reason = "实收合格数量为 0，验收条件未满足"
        else:
            due_on = latest_gr_date + timedelta(days=ob.days_after_trigger)
            is_due = due_on <= ds.as_of
            if is_due:
                node_due_money = amt
            reason = f"收货/验收日 {latest_gr_date} + {ob.days_after_trigger} 天 = {due_on}（{'已到期' if is_due else '未到期'}）"
    elif ob.trigger is PaymentTrigger.INVOICE:
        due_on = ds.invoice.issued_on + timedelta(days=ob.days_after_trigger)
        is_due = due_on <= ds.as_of
        if is_due:
            node_due_money = amt
        reason = f"开票日 {ds.invoice.issued_on} + {ob.days_after_trigger} 天 = {due_on}（{'已到期' if is_due else '未到期'}）"
    elif ob.trigger is PaymentTrigger.FIXED_DATE:
        if ob.anchor_date is None:
            partial = True
            reason = "固定日期条款缺少锚点日期，未计入到期额度"
        else:
            due_on = ob.anchor_date + timedelta(days=ob.days_after_trigger)
            is_due = due_on <= ds.as_of
            if is_due:
                node_due_money = amt
            reason = f"固定日期 {ob.anchor_date} + {ob.days_after_trigger} 天 = {due_on}（{'已到期' if is_due else '未到期'}）"
    elif ob.trigger is PaymentTrigger.MONTHLY:
        m_eval = evaluate_monthly_obligation(item, superseded, effective_total, ds.as_of)
        if not m_eval.reliable:
            partial = True
            reason = m_eval.reason
        else:
            installments = m_eval.installments
            amt = Money(amount=m_eval.total_effective, currency=effective_total.currency)
            planned_amt = Money(amount=m_eval.total_planned, currency=effective_total.currency)
            node_due_money = Money(amount=m_eval.due_amount, currency=effective_total.currency)
            due_periods = [inst for inst in installments if inst.due_on <= ds.as_of]
            is_due = bool(due_periods)
            due_on = due_periods[-1].due_on if due_periods else installments[0].due_on
            reason = (
                f"按月履约共 {len(installments)} 期，截至 {ds.as_of} 已到期 {len(due_periods)} 期，"
                f"到期额度 {m_eval.due_amount:.2f} / 计划合计 {m_eval.total_planned:.2f}"
            )
    else:
        partial = True
        reason = f"{TRIGGER_LABELS[ob.trigger]}缺少可靠锚点，未计入到期额度"

    ev = ob.evidence
    conf = item.confirmation
    status = ObligationNodeStatus(
        node_id=ob.node_id,
        seq=ob.seq,
        stage=ob.stage,
        label=ob.label,
        source_doc_version=item.source_doc_version,
        source_doc_role=item.source_doc_role,
        amount=amt,
        planned_amount=planned_amt,
        cap_amount=ob.cap_amount,
        due_amount=node_due_money,
        installments=installments,
        ratio=item.resolved_ratio,
        trigger=ob.trigger.value,
        days_after_trigger=ob.days_after_trigger,
        due_on=due_on,
        is_due=is_due,
        due_reason=reason,
        requires_acceptance=ob.requires_acceptance,
        acceptance_condition=ob.acceptance_condition,
        clause_no=ev.clause_no if ev else None,
        page=ev.page if ev else None,
        source_file=ev.source_file if ev else None,
        quote=ev.quote if ev else None,
        verified=bool(ev and ev.verified),
        confirmed_by=conf.reviewer if conf else None,
        confirmed_on=conf.confirmed_on if conf else None,
    )
    return status, partial


def _evidence_entries(schedule: EffectiveSchedule, nodes: tuple[ObligationNodeStatus, ...]) -> tuple[tuple[str, int | None, str], ...]:
    items: list[tuple[str, int | None, str]] = []
    seen: set[tuple[str, int | None, str]] = set()
    if schedule.total_amount_evidence and schedule.total_amount_evidence.verified:
        ev = schedule.total_amount_evidence
        entry = (
            f"{ev.doc_version} · {ev.clause_no}（{ev.source_file}）",
            ev.page,
            ev.quote,
        )
        seen.add(entry)
        items.append(entry)
    for node in nodes:
        if node.quote and node.verified and node.page is not None:
            ref = f"{node.source_doc_version} · {node.node_id} · {node.clause_no}（{node.source_file}）"
            text = f"{node.label}（{node.due_reason}）：{node.quote}"
            entry = (ref, node.page, text)
            if entry not in seen:
                seen.add(entry)
                items.append(entry)
    for old in schedule.superseded_obligations:
        ev = old.obligation.evidence
        if ev and ev.verified and ev.page is not None:
            ref = f"{ev.doc_version} · {old.obligation.node_id}（已被 {old.superseded_by} 覆盖）"
            entry = (ref, ev.page, ev.quote)
            if entry not in seen:
                seen.add(entry)
                items.append(entry)
    return tuple(items)


def _ledger_breakdown(ledger: History | None, exclude_request: str) -> tuple[Decimal, Decimal]:
    if ledger is None:
        return Decimal("0.00"), Decimal("0.00")
    paid = sum((r.amount.amount for r in ledger.records if r.status == "paid" and r.request_no != exclude_request), Decimal("0.00"))
    in_flight = sum((r.amount.amount for r in ledger.records if r.status == "in_flight" and r.request_no != exclude_request), Decimal("0.00"))
    return q2(paid), q2(in_flight)


def review_obligations(
    ds: DocumentSet,
    hist: History,
    ledger: History | None,
    book: ContractObligationBook,
    cfg: MatchConfig,
) -> ObligationReview:
    """核对合同付款义务及补充协议，返回接管判定与完整证据。"""
    req = ds.payment_request
    contract_total = ds.contract.total_amount
    paid, in_flight = _ledger_breakdown(ledger, req.request_no)
    committed = q2(paid + in_flight)

    # 1. 严格校验合同号与供应商归属，防止跨合同错误归属
    if book.contract_no != ds.contract.contract_no or supplier_key(book.supplier) != supplier_key(ds.contract.supplier.name):
        msg = (
            f"合同义务台账归属不符：台账为 {book.contract_no} / {book.supplier}，"
            f"本次审核合同为 {ds.contract.contract_no} / {ds.contract.supplier.name}，请核实归属"
        )
        finding = _mk(
            Code.DATA_INVALID,
            field_path="contract.payment_terms",
            expected=f"{ds.contract.contract_no} / {ds.contract.supplier.name}",
            actual=f"{book.contract_no} / {book.supplier}",
            message=msg,
            evidence=(ds.contract.doc_id,),
        )
        return ObligationReview(
            applies=True,
            book_version=book.version,
            schedule=None,
            effective_total=contract_total,
            due=Decimal("0.00"),
            committed_paid=paid,
            committed_in_flight=in_flight,
            remaining_due=Decimal("0.00"),
            remaining_contract=max(Decimal("0.00"), contract_total.amount - committed),
            nodes=(),
            cumulative_status="needs_data",
            cumulative_reason=msg,
            term_status="needs_data",
            term_reason=msg,
            requires_acceptance=ds.contract.requires_acceptance,
            findings=(finding,),
            evidence=(),
            warnings=(msg,),
        )

    schedule = book.resolve(ds.as_of)

    # 2. 若截至审核日尚无已确认生效版本，绝不使用未确认建议影响原有合同额度
    if not schedule.has_confirmed_baseline:
        return ObligationReview(
            applies=False,
            book_version=book.version,
            schedule=schedule,
            effective_total=contract_total,
            due=Decimal("0.00"),
            committed_paid=paid,
            committed_in_flight=in_flight,
            remaining_due=Decimal("0.00"),
            remaining_contract=max(Decimal("0.00"), contract_total.amount - committed),
            nodes=(),
            cumulative_status="checked" if ledger is not None else "needs_data",
            cumulative_reason="",
            term_status="partial" if schedule.pending_versions else "checked",
            term_reason="；".join(schedule.warnings),
            requires_acceptance=ds.contract.requires_acceptance,
            findings=(),
            evidence=(),
            warnings=schedule.warnings,
        )

    effective_total = schedule.effective_total_amount or contract_total
    # 账本币种需与已确认生效总额一致
    if ledger is not None and effective_total.currency != ds.contract.total_amount.currency:
        conflict_msg = f"已确认合同总额币种 {effective_total.currency} 与单据币种 {ds.contract.total_amount.currency} 不一致"
        finding = _mk(Code.CURRENCY_MISMATCH, field_path="contract.total_amount", message=conflict_msg)
        return ObligationReview(
            applies=True,
            book_version=book.version,
            schedule=schedule,
            effective_total=effective_total,
            due=Decimal("0.00"),
            committed_paid=paid,
            committed_in_flight=in_flight,
            remaining_due=Decimal("0.00"),
            remaining_contract=Decimal("0.00"),
            nodes=(),
            cumulative_status="needs_data",
            cumulative_reason=conflict_msg,
            term_status="needs_data",
            term_reason=conflict_msg,
            requires_acceptance=ds.contract.requires_acceptance,
            findings=(finding,),
            evidence=(),
            warnings=(*schedule.warnings, conflict_msg),
        )

    nodes_list: list[ObligationNodeStatus] = []
    has_partial_trigger = False
    due_sum = Decimal("0.00")
    for item in schedule.active_obligations:
        node_status, is_partial = _node_due_state(
            item, effective_total, ds, superseded=schedule.superseded_obligations
        )
        nodes_list.append(node_status)
        if is_partial:
            has_partial_trigger = True
        if node_status.due_amount is not None:
            due_sum += node_status.due_amount.amount
        elif node_status.is_due:
            due_sum += node_status.amount.amount
    nodes = tuple(nodes_list)
    due = q2(min(due_sum, effective_total.amount))
    remaining_due = max(Decimal("0.00"), q2(due - committed))
    remaining_contract = max(Decimal("0.00"), q2(effective_total.amount - committed))
    evidence = _evidence_entries(schedule, nodes)

    findings: list[Finding] = []
    ver_chain = " → ".join(schedule.confirmed_versions)

    # 3. 已确认生效版本存在冲突、缺证、错页或累计金额异常时阻断并转人工
    if schedule.conflicts:
        conflict_detail = "；".join(c.message for c in schedule.conflicts)
        findings.append(
            _mk(
                Code.DATA_INVALID,
                field_path="contract.payment_terms",
                expected="无冲突且全部条款证据可逐字追溯",
                actual=f"{len(schedule.conflicts)} 项合同义务问题",
                message=f"合同义务核对存在冲突或缺失证据（版本 {ver_chain}）：{conflict_detail}",
                evidence=(ds.contract.doc_id,),
            )
        )
        return ObligationReview(
            applies=True,
            book_version=book.version,
            schedule=schedule,
            effective_total=effective_total,
            due=due,
            committed_paid=paid,
            committed_in_flight=in_flight,
            remaining_due=remaining_due,
            remaining_contract=remaining_contract,
            nodes=nodes,
            cumulative_status="partial" if ledger is not None else "needs_data",
            cumulative_reason="合同义务存在冲突或缺证，需人工复核",
            term_status="partial",
            term_reason=conflict_detail,
            requires_acceptance=bool(
                ds.contract.requires_acceptance
                or schedule.effective_requires_acceptance
                or any(n.requires_acceptance for n in nodes)
            ),
            findings=tuple(findings),
            evidence=evidence,
            warnings=schedule.warnings,
        )

    # 4. 核对累计超合同额与到期付款条件（使用已确认生效总额与节点）
    req_amount = req.requested_amount.amount
    cum_status: Status = "checked" if ledger is not None else "needs_data"
    cum_reason = (
        f"按生效合同版本 {ver_chain} 总额 {effective_total.amount:.2f} 核对"
        if ledger is not None
        else ("合同账本记录冲突" if hist.available else "历史账本未接入")
    )
    term_status: Status
    term_reason: str

    if ledger is None:
        term_status = "needs_data"
        term_reason = "合同账本记录冲突" if hist.available else "历史账本未接入"
    else:
        projected = q2(committed + req_amount)
        if projected - effective_total.amount > cfg.abs_amount_tolerance:
            findings.append(
                _mk(
                    Code.CUMULATIVE_OVER_CONTRACT,
                    field_path="payment_request.requested_amount",
                    expected=f"{effective_total.amount:.2f}",
                    actual=f"{projected:.2f}",
                    delta=f"{projected - effective_total.amount:.2f}",
                    clause_no=schedule.total_amount_evidence.clause_no if schedule.total_amount_evidence else None,
                    message=(
                        f"累计超合同额（生效版本 {ver_chain}，合同总额 {effective_total.amount:.2f}）："
                        f"已付 {paid:.2f} + 在途 {in_flight:.2f} + 本次 {req_amount:.2f} = {projected:.2f}"
                    ),
                )
            )
        if not nodes:
            term_status = "partial"
            term_reason = f"生效版本 {ver_chain} 缺少付款节点，到期额度按零计算"
        elif has_partial_trigger:
            term_status = "partial"
            term_reason = f"生效版本 {ver_chain} 含月付或缺少锚点日期的节点，未计入到期额度"
        else:
            term_status = "checked"
            term_reason = (
                f"依据生效版本 {ver_chain}（{len(nodes)} 个节点），截至 {ds.as_of} 累计到期 {due:.2f}，"
                f"已付 {paid:.2f}，在途 {in_flight:.2f}，剩余可付 {remaining_due:.2f}"
            )
            if schedule.pending_versions:
                term_reason += f"（另有待确认建议 {'、'.join(schedule.pending_versions)} 未计入）"

        # 全额已到期时，单纯由历史占用导致的超额归入 cumulative_over_contract
        if not (due == effective_total.amount and req_amount <= due + cfg.abs_amount_tolerance):
            if committed + req_amount - due > cfg.abs_amount_tolerance:
                overage = q2(req_amount - remaining_due)
                first_clause = next((n.clause_no for n in nodes if n.clause_no), None)
                findings.append(
                    _mk(
                        Code.PAYMENT_TERM_VIOLATION,
                        field_path="payment_request.requested_amount",
                        expected=f"{remaining_due:.2f}",
                        actual=f"{req_amount:.2f}",
                        delta=f"{overage:.2f}",
                        clause_no=first_clause,
                        message=(
                            f"付款条件不符（生效版本 {ver_chain}）：截至 {ds.as_of} 累计到期 {due:.2f}，"
                            f"历史已付 {paid:.2f}、在途 {in_flight:.2f}（合计占用 {committed:.2f}），"
                            f"剩余可付 {remaining_due:.2f}，本次申请 {req_amount:.2f}，超出 {overage:.2f}"
                        ),
                    )
                )

    effective_req_acc = bool(
        schedule.effective_requires_acceptance
        if schedule.effective_requires_acceptance is not None
        else (ds.contract.requires_acceptance or any(n.requires_acceptance for n in nodes))
    )
    return ObligationReview(
        applies=True,
        book_version=book.version,
        schedule=schedule,
        effective_total=effective_total,
        due=due,
        committed_paid=paid,
        committed_in_flight=in_flight,
        remaining_due=remaining_due,
        remaining_contract=remaining_contract,
        nodes=nodes,
        cumulative_status=cum_status,
        cumulative_reason=cum_reason,
        term_status=term_status,
        term_reason=term_reason,
        requires_acceptance=effective_req_acc,
        findings=tuple(findings),
        evidence=evidence,
        warnings=schedule.warnings,
    )


__all__ = ["ObligationNodeStatus", "ObligationReview", "review_obligations"]
