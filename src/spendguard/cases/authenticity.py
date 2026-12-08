"""真实性套件：**数字全部对得上、但事情是假的**。

与 W3 注入集的区别：
- W3 测「不一致能不能被发现」（金额差、数量差、税率差…）；
- 本套件测「**一致性检查全部通过**，但业务实质有问题」——这才是错付的主要来源。

每条用例都保证：
1. 一致性类异常（金额/数量/税率/供应商/币种/累计/付款条件）**一条都不触发**；
2. 只命中对应的"真实性"异常。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..contracts import DocumentSet, History
from ..match.anomaly import AnomalyCode
from .generator import PROFILES, profile
from .inject import AUTH_INJECTORS

# 一致性类异常：真实性用例里必须一条都不出现
CONSISTENCY_CODES: frozenset[AnomalyCode] = frozenset(
    {
        AnomalyCode.AMOUNT_MISMATCH,
        AnomalyCode.QTY_MISMATCH,
        AnomalyCode.TAX_RATE_MISMATCH,
        AnomalyCode.SUPPLIER_MISMATCH,
        AnomalyCode.CURRENCY_MISMATCH,
        AnomalyCode.CUMULATIVE_OVER_CONTRACT,
        AnomalyCode.PAYMENT_TERM_VIOLATION,
        AnomalyCode.MISSING_ACCEPTANCE,
    }
)

LOSS_TYPES: dict[AnomalyCode, str] = {
    AnomalyCode.BUYER_MISMATCH: "错抬头（票开给别家）",
    AnomalyCode.OVER_INVOICE_AMOUNT: "超发票付款",
    AnomalyCode.DUPLICATE_PAYMENT: "同票重复申请",
    AnomalyCode.TIME_ORDER_VIOLATION: "倒签（先收货后补单）",
    AnomalyCode.CONTRACT_EXPIRED: "过期合同开票",
    AnomalyCode.SPLIT_PAYMENT: "拆分规避审批",
    AnomalyCode.PAYEE_MISMATCH: "账户变更（诈骗）",
}


@dataclass(frozen=True)
class AuthCase:
    case_id: str
    code: AnomalyCode
    loss_type: str
    title: str
    document_set: DocumentSet
    history: History


def build() -> list[AuthCase]:
    cases: list[AuthCase] = []
    for idx, (code, label) in enumerate(LOSS_TYPES.items(), start=1):
        injector = AUTH_INJECTORS[code]
        for p, (unit, qty) in enumerate(PROFILES):
            case_id = f"AUTH-{idx:02d}{p}"
            ds, hist = profile(unit, qty, case_id=case_id)
            m = injector(ds, hist)
            cases.append(
                AuthCase(
                    case_id=case_id,
                    code=code,
                    loss_type=label,
                    title=f"{label}（{unit}×{qty}）",
                    document_set=m.ds,
                    history=m.history,
                )
            )
    return cases


AUTH_CASES: tuple[AuthCase, ...] = tuple(build())
BY_ID = {c.case_id: c for c in AUTH_CASES}
