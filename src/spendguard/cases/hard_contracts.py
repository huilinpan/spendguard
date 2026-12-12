"""难取证数据集：一份 12 条款的合同，同一类型有多条条款，取证必须"选对那一条"。

为什么单独一套：
W3 的合同只有 2 条条款（payment 3.2 / acceptance 5.1），取证退化成"三选一"，
规则和模型都是满分，测不出区别。这套数据让同类条款并存：

    3.1 预付款（30%）      3.2 尾款（70%）        ← 都是 payment
    4.1 交付时间            4.2 分批交付           ← 都是 delivery
    5.1 初验                5.2 终验               ← 都是 acceptance
    6.1 发票类型            6.2 税率               ← 都是 invoice

gold 由生成器按"被违反的那条条款"标注，并写明理由；
策略若只取"该类型第一条"，会在 3.1 / 4.1 / 6.1 上错。

这套数据**不并入三套件**，只用于决策点评测（避免污染基线）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from ..contracts import Clause, ClauseKind, DocumentSet, History, PaymentTerm, PaymentTrigger
from ..match.anomaly import AnomalyCode
from ..match.engine import evaluate
from ..testing.factories import make_contract, make_document_set, replace

D = Decimal

RICH_CLAUSES: tuple[Clause, ...] = (
    Clause(
        clause_no="3.1",
        title="预付款",
        text="合同签订后 10 个工作日内支付合同总价的 30% 作为预付款。",
        page=3,
        kind=ClauseKind.PAYMENT,
    ),
    Clause(
        clause_no="3.2",
        title="尾款",
        text="全部设备验收合格后 30 日内支付合同总价的 70%。",
        page=3,
        kind=ClauseKind.PAYMENT,
    ),
    Clause(
        clause_no="4.1",
        title="交付时间",
        text="乙方应于 2026 年 3 月 1 日前完成全部交付。",
        page=5,
        kind=ClauseKind.DELIVERY,
    ),
    Clause(
        clause_no="4.2",
        title="分批交付",
        text="设备分两批到货，数量以实际到货并签收的数量为准。",
        page=5,
        kind=ClauseKind.DELIVERY,
    ),
    Clause(
        clause_no="5.1",
        title="初验",
        text="首批设备到货后 5 个工作日内完成初验。",
        page=7,
        kind=ClauseKind.ACCEPTANCE,
    ),
    Clause(
        clause_no="5.2",
        title="终验",
        text="全部设备安装调试完成后 10 个工作日内完成终验。",
        page=7,
        kind=ClauseKind.ACCEPTANCE,
    ),
    Clause(
        clause_no="6.1",
        title="发票类型",
        text="乙方应开具增值税专用发票。",
        page=8,
        kind=ClauseKind.INVOICE,
    ),
    Clause(
        clause_no="6.2",
        title="税率",
        text="本合同适用增值税税率 13%，发票税率须与合同一致。",
        page=8,
        kind=ClauseKind.INVOICE,
    ),
    Clause(
        clause_no="7.1",
        title="质保",
        text="质保期 12 个月，自终验合格之日起算。",
        page=9,
        kind=ClauseKind.WARRANTY,
    ),
    Clause(
        clause_no="8.1",
        title="违约金",
        text="逾期交货按日万分之五计收违约金。",
        page=10,
        kind=ClauseKind.PENALTY,
    ),
    Clause(
        clause_no="9.1",
        title="争议解决",
        text="双方争议提交合同签订地人民法院管辖。",
        page=11,
        kind=ClauseKind.OTHER,
    ),
    Clause(
        clause_no="9.2",
        title="保密",
        text="双方对本合同内容负保密义务。",
        page=11,
        kind=ClauseKind.OTHER,
    ),
)

RICH_TERMS: tuple[PaymentTerm, ...] = (
    PaymentTerm(seq=1, ratio=D("0.3"), trigger=PaymentTrigger.ADVANCE, days_after_trigger=10),
    PaymentTerm(seq=2, ratio=D("0.7"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=30),
)


@dataclass(frozen=True)
class HardCase:
    case_id: str
    code: AnomalyCode
    gold_clause: str
    rationale: str
    document_set: DocumentSet
    history: History


def _base_ds(case_id: str) -> tuple[DocumentSet, History]:
    contract = make_contract(clauses=RICH_CLAUSES, payment_terms=RICH_TERMS)
    ds = make_document_set(contract=contract)
    return replace(ds, case_id=case_id), History(records=())


# gold 的标注依据：注入时违反的是哪一条
GOLD: dict[AnomalyCode, tuple[str, str]] = {
    AnomalyCode.PAYMENT_TERM_VIOLATION: (
        "3.2",
        "未完成验收即申请支付尾款，违反 3.2「验收合格后 30 日内支付 70%」",
    ),
    AnomalyCode.TAX_RATE_MISMATCH: (
        "6.2",
        "发票税率与合同不一致，对应 6.2 税率条款（不是 6.1 发票类型）",
    ),
    AnomalyCode.QTY_MISMATCH: (
        "4.2",
        "到货数量与订单不符，对应 4.2 分批交付（不是 4.1 交付时间）",
    ),
    AnomalyCode.MISSING_ACCEPTANCE: (
        "5.1",
        "缺验收记录，对应 5.1 初验（不是 5.2 终验）",
    ),
}

COUNTS: dict[AnomalyCode, int] = {
    AnomalyCode.PAYMENT_TERM_VIOLATION: 4,
    AnomalyCode.TAX_RATE_MISMATCH: 3,
    AnomalyCode.QTY_MISMATCH: 2,
    AnomalyCode.MISSING_ACCEPTANCE: 3,
}

def build_hard_cases() -> list[HardCase]:
    from ..cases.inject import SINGLE_INJECTORS

    cases: list[HardCase] = []
    index = 0
    for code, count in COUNTS.items():
        gold_clause, rationale = GOLD[code]
        for _ in range(count):
            index += 1
            case_id = f"HC-{index:03d}"
            ds, hist = _base_ds(case_id)
            mutant = SINGLE_INJECTORS[code](ds, hist)
            cases.append(
                HardCase(
                    case_id=case_id,
                    code=code,
                    gold_clause=gold_clause,
                    rationale=rationale,
                    document_set=mutant.ds,
                    history=mutant.history,
                )
            )
    return cases


def verify(cases: list[HardCase]) -> None:
    """每条用例都必须真的触发目标异常，否则数据是坏的。"""
    problems: list[str] = []
    for case in cases:
        verdict = evaluate(case.document_set, case.history)
        codes = {f.code for f in verdict.findings}
        if case.code not in codes:
            problems.append(f"{case.case_id} 期望 {case.code.value}，实际 {sorted(c.value for c in codes)}")
    if problems:
        raise AssertionError("难取证数据集校验失败：\n" + "\n".join(problems))


def as_record(case: HardCase) -> dict[str, Any]:
    return {
        "case_id": case.case_id,
        "codes": [case.code.value],
        "gold_clause": case.gold_clause,
        "rationale": case.rationale,
        "group": "anomaly",
        "difficulty": "hard",
        "label": case.code.value,
        "expected_blocking": True,
        "expected_disposition": "manual",
        "document_set": case.document_set.model_dump(mode="json"),
        "history": case.history.model_dump(mode="json"),
    }


__all__ = ["GOLD", "RICH_CLAUSES", "RICH_TERMS", "HardCase", "as_record", "build_hard_cases", "verify"]
