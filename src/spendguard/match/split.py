"""按供应商检查拆单。合同额度和发票查重保留各自的历史范围。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from itertools import chain
from typing import TYPE_CHECKING

from ..contracts import Contract, DocumentSet, History, PaidRecord, PaymentRequest, normalize_party_name

if TYPE_CHECKING:
    from .engine import MatchConfig


@dataclass(frozen=True)
class SplitWindow:
    records: tuple[PaidRecord, ...] = ()
    unidentified: tuple[PaidRecord, ...] = ()
    issues: tuple[str, ...] = ()

    def subtotal(self, status: str, *, unverified: bool = False) -> Decimal:
        rows = self.unidentified if unverified else self.records
        return sum((r.amount.amount for r in rows if r.status == status), Decimal("0"))


@dataclass(frozen=True)
class SplitRequest:
    """The three inputs used by the split check when no other matching is requested."""
    as_of: date
    contract: Contract
    payment_request: PaymentRequest


def split_window(ds: DocumentSet | SplitRequest, hist: History, cfg: MatchConfig) -> SplitWindow:
    """先按审核时点归并快照，再检验窗口、单笔和归属，避免旧快照重新参与。"""
    current = ds.payment_request
    requested = current.requested_amount
    if requested.amount >= cfg.split_approval_line:
        return SplitWindow()
    if requested.amount <= 0:
        return SplitWindow(issues=("本次申请金额非正",))
    if requested.currency != ds.contract.total_amount.currency:
        return SplitWindow(issues=("申请与合同币种不符",))
    supplier = ds.contract.supplier.normalized
    if not supplier:
        return SplitWindow(issues=("合同供应商无法识别",))

    contract = ds.contract.contract_no
    if not contract.strip() or not current.request_no.strip():
        return SplitWindow(issues=("本次合同号或申请号无法识别",))
    cutoff = ds.as_of - timedelta(days=cfg.split_window_days)
    groups: dict[tuple[str, str], list[PaidRecord]] = defaultdict(list)
    anonymous: list[list[PaidRecord]] = []
    for r in hist.records:
        if r.paid_on > ds.as_of:
            continue
        # 无合同号沿用旧单合同约定。缺申请号时逐条保留，不能按金额或发票猜测身份。
        if not r.request_no.strip():
            anonymous.append([r])
        else:
            groups[(r.contract_no or contract, r.request_no)].append(r)

    records: list[PaidRecord] = []
    unidentified: list[PaidRecord] = []
    issues: set[str] = set()
    for snapshots in chain(groups.values(), anonymous):
        if all(r.paid_on < cutoff for r in snapshots):
            continue
        # 冲突须在单笔筛选前识别，不能只留下金额较小的快照。
        named = [(r, normalize_party_name(r.supplier or "")) for r in snapshots]
        names = {name for _, name in named}
        if supplier not in names and "" not in names:
            continue
        if len(names - {""}) > 1:
            issues.add("同一申请供应商冲突")
            continue
        # 与 History.for_contract 一致，已付优先，同状态取最新。同日同状态优先有供应商的记录。
        row, name = max(named, key=lambda item: (item[0].status == "paid", item[0].paid_on, bool(item[1])))
        if any(r.amount != row.amount or r.invoice_no != row.invoice_no for r in snapshots):
            issues.add("同一申请金额、币种或发票号冲突")
            continue
        owner = row.contract_no or contract
        if row.paid_on < cutoff or (owner, row.request_no) == (contract, current.request_no):
            continue
        if name and name != supplier:
            continue
        if row.amount.currency != requested.currency:
            issues.add("历史币种不符")
            continue
        if row.amount.amount <= 0:
            issues.add("历史金额非正")
            continue
        if row.amount.amount >= cfg.split_approval_line:
            continue
        if not name:
            issues.add("历史记录缺少供应商")
            continue
        if not owner.strip() or not row.invoice_no.strip():
            issues.add("历史合同号或发票号无法识别")
            continue
        if not row.request_no.strip():
            issues.add("缺少申请号，无法去重或排除本次申请，仅作风险提示")
            unidentified.append(row)
        else:
            records.append(row)
    return SplitWindow(tuple(records), tuple(unidentified), tuple(sorted(issues)))


def payment_evidence(row: PaidRecord, contract: str) -> str:
    state = "已付" if row.status == "paid" else "在途"
    identity = f"申请 {row.request_no}" if row.request_no.strip() else f"缺申请号，待核实发票 {row.invoice_no}"
    return (f"合同 {row.contract_no or contract} · {identity} · {row.paid_on} · "
            f"{state} {row.amount.amount:.2f} {row.amount.currency}")
