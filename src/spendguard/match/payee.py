"""对照审核日有效备案、合同和本次申请。审核只读取服务端给出的快照。"""
from dataclasses import dataclass

from ..contracts import DocumentSet
from ..contracts.payees import PayeeBook, supplier_key
from .anomaly import AnomalyCode as Code
from .coverage import Status


@dataclass(frozen=True)
class PayeeCheck:
    status: Status
    reason: str
    issue: Code | None = None


def review_payee(ds: DocumentSet, book: PayeeBook) -> PayeeCheck:
    agreed = ds.contract.payee_account
    actual = ds.payment_request.payee_account
    if supplier_key(book.supplier) != supplier_key(ds.contract.supplier.name):
        return PayeeCheck("needs_data", "备案供应商与合同主体不符，请核实归属", Code.DATA_INVALID)

    day = ds.as_of
    active = book.effective(day)
    parts = [f"合同 {agreed.masked if agreed else '未提供'}", f"申请 {actual.masked if actual else '未提供'}"]
    if active:
        end = f"至 {active.effective_to}" if active.effective_to else "起"
        parts.append(f"有效备案 v{active.version} {active.account.masked}（{active.effective_from} {end}，"
                     f"{active.decided_on} 审批，凭据 {active.reference}）")
    else:
        parts.append("审核日无有效备案")

    def result(status, detail, issue=None):
        return PayeeCheck(status, "，".join([*parts, detail]), issue)

    try:
        matches = bool(active and actual and active.account.matches(actual))
        different = bool(agreed and actual and not agreed.same_as(actual))
        if actual and not matches:
            candidates = [r for r in book.records if r.submitted_on <= day and r.account.matches(actual)]
            if candidates:
                last = max(candidates, key=lambda r: r.version)
                if not last.decided_on or last.decided_on > day:
                    parts.append("申请账户待审批")
                elif last.status == "rejected":
                    parts.append("申请账户备案已驳回")
                elif last.effective_from > day:
                    parts.append("申请账户备案尚未生效")
                elif last.effective_to and last.effective_to < day:
                    parts.append("申请账户备案已到期")
                else:
                    parts.append("申请账户已被新备案替代")
        if actual and active and not matches:
            return result("checked" if agreed else "partial", "申请账号或户名与有效备案不符，请人工复核",
                          Code.PAYEE_MISMATCH)
        if different:
            if matches and active.contract_no == ds.contract.contract_no:
                prior = next((r for r in book.records if r.version == active.replaces), None)
                if prior and prior.status == "approved" and prior.account.matches(agreed):
                    return result("checked", f"本合同已授权从备案 v{prior.version} 变更至 v{active.version}")
            return result("checked" if active else "partial", "合同与申请不符，未核实本合同的账户变更授权",
                          Code.PAYEE_MISMATCH)
    except ValueError:
        return result("needs_data", "账号或户名无法核实，请补充资料", Code.DATA_INVALID)
    if not agreed or not actual:
        return result("needs_data", "缺少合同或申请收款账户，请补齐后复核", Code.DATA_INVALID)
    if not active:
        return result("partial", "合同与申请一致，仍需核实有效备案", Code.DATA_INVALID)
    return result("checked", "合同、申请和有效备案一致")
