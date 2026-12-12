"""难取证数据集：多套合同模板 × 多类异常，取证必须"选对那一条条款"。

为什么需要多套模板：
如果所有合同都是 `3.1 预付款 / 3.2 尾款`，模型很快能记住"3.2 是对的"，
测出来的是记忆而不是理解。所以准备三套编号与措辞都不同的模板：

    T1  3.1 预付款 / 3.2 尾款      4.1 交付时间 / 4.2 分批交付 …
    T2  4.1 尾款   / 4.2 预付款    7.1 分批交付 / 7.2 交付时间 …   ← 正确条款在前
    T3  5.1 首付款 / 5.2 结算款    6.1 交货期   / 6.2 到货数量 …

这样"取该类型第一条"这种简单策略在不同模板上会时对时错，
基线命中率落在中间区间——这才叫有区分度。

这套数据**不并入三套件**，只用于决策点评测（避免污染基线）。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ..contracts import Clause, ClauseKind, DocumentSet, History, PaymentTerm, PaymentTrigger
from ..match.anomaly import AnomalyCode
from ..match.engine import evaluate
from ..testing.factories import make_contract, make_document_set, replace

D = Decimal


@dataclass(frozen=True)
class Template:
    """一套合同模板：条款、付款条件、以及"每类异常该引用哪条"。"""

    name: str
    clauses: tuple[Clause, ...]
    terms: tuple[PaymentTerm, ...]
    gold: dict[AnomalyCode, str]


TERMS_STANDARD = (
    PaymentTerm(seq=1, ratio=D("0.3"), trigger=PaymentTrigger.ADVANCE, days_after_trigger=10),
    PaymentTerm(seq=2, ratio=D("0.7"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=30),
)


def _c(no: str, title: str, text: str, page: int, kind: ClauseKind) -> Clause:
    return Clause(clause_no=no, title=title, text=text, page=page, kind=kind)


# ---------------------------------------------------------------- T1

T1 = Template(
    name="T1",
    clauses=(
        _c("3.1", "预付款", "合同签订后 10 个工作日内支付合同总价的 30% 作为预付款。", 3, ClauseKind.PAYMENT),
        _c("3.2", "尾款", "全部设备验收合格后 30 日内支付合同总价的 70%。", 3, ClauseKind.PAYMENT),
        _c("4.1", "交付时间", "乙方应于 2026 年 3 月 1 日前完成全部交付。", 5, ClauseKind.DELIVERY),
        _c("4.2", "分批交付", "设备分两批到货，数量以实际到货并签收的数量为准。", 5, ClauseKind.DELIVERY),
        _c("5.1", "初验", "首批设备到货后 5 个工作日内完成初验。", 7, ClauseKind.ACCEPTANCE),
        _c("5.2", "终验", "全部设备安装调试完成后 10 个工作日内完成终验。", 7, ClauseKind.ACCEPTANCE),
        _c("6.1", "发票类型", "乙方应开具增值税专用发票。", 8, ClauseKind.INVOICE),
        _c("6.2", "税率", "本合同适用增值税税率 13%，发票税率须与合同一致。", 8, ClauseKind.INVOICE),
        _c("7.1", "质保", "质保期 12 个月，自终验合格之日起算。", 9, ClauseKind.WARRANTY),
        _c("8.1", "违约金", "逾期交货按日万分之五计收违约金。", 10, ClauseKind.PENALTY),
        _c("9.1", "争议解决", "双方争议提交合同签订地人民法院管辖。", 11, ClauseKind.OTHER),
        _c("9.2", "保密", "双方对本合同内容负保密义务。", 11, ClauseKind.OTHER),
    ),
    terms=TERMS_STANDARD,
    gold={
        AnomalyCode.PAYMENT_TERM_VIOLATION: "3.2",
        AnomalyCode.TAX_RATE_MISMATCH: "6.2",
        AnomalyCode.QTY_MISMATCH: "4.2",
        AnomalyCode.MISSING_ACCEPTANCE: "5.1",
    },
)

# ---------------------------------------------------------------- T2（正确条款在前）

T2 = Template(
    name="T2",
    clauses=(
        _c("4.1", "尾款", "设备全部验收合格后 30 日内支付合同总价的 70%。", 4, ClauseKind.PAYMENT),
        _c("4.2", "预付款", "合同签订后 15 个工作日内支付合同总价的 30%。", 4, ClauseKind.PAYMENT),
        _c("7.1", "分批交付", "按批次到货，数量以签收单记载为准。", 6, ClauseKind.DELIVERY),
        _c("7.2", "交付时间", "全部货物应于 2026 年 4 月 30 日前交付完毕。", 6, ClauseKind.DELIVERY),
        _c("8.1", "终验", "系统上线运行满 30 日后组织终验。", 8, ClauseKind.ACCEPTANCE),
        _c("8.2", "初验", "到货后 5 个工作日内完成开箱初验。", 8, ClauseKind.ACCEPTANCE),
        _c("9.1", "税率", "适用增值税税率 13%，发票税率须与合同一致。", 9, ClauseKind.INVOICE),
        _c("9.2", "发票类型", "乙方开具增值税专用发票。", 9, ClauseKind.INVOICE),
        _c("10.1", "质保", "质保期自终验合格之日起 12 个月。", 10, ClauseKind.WARRANTY),
        _c("11.1", "违约金", "逾期交付按日万分之三计收违约金。", 11, ClauseKind.PENALTY),
        _c("12.1", "争议解决", "争议由合同签订地法院管辖。", 12, ClauseKind.OTHER),
        _c("12.2", "保密", "双方对合同内容保密。", 12, ClauseKind.OTHER),
    ),
    terms=TERMS_STANDARD,
    gold={
        AnomalyCode.PAYMENT_TERM_VIOLATION: "4.1",
        AnomalyCode.TAX_RATE_MISMATCH: "9.1",
        AnomalyCode.QTY_MISMATCH: "7.1",
        AnomalyCode.MISSING_ACCEPTANCE: "8.2",
    },
)

# ---------------------------------------------------------------- T3（措辞与 T1 不同）

T3 = Template(
    name="T3",
    clauses=(
        _c("5.1", "首付款", "合同生效后支付合同价款的百分之三十。", 5, ClauseKind.PAYMENT),
        _c("5.2", "结算款", "终验合格后三十日内结清合同价款的百分之七十。", 5, ClauseKind.PAYMENT),
        _c("6.1", "交货期", "供方应于 2026 年 5 月 15 日前交货。", 7, ClauseKind.DELIVERY),
        _c("6.2", "到货数量", "实际到货数量以双方签收记录为准。", 7, ClauseKind.DELIVERY),
        _c("7.1", "到货验收", "货物到达后五个工作日内完成到货验收。", 9, ClauseKind.ACCEPTANCE),
        _c("7.2", "最终验收", "系统试运行满一个月后完成最终验收。", 9, ClauseKind.ACCEPTANCE),
        _c("8.1", "增值税发票", "供方应提供增值税专用发票。", 10, ClauseKind.INVOICE),
        _c("8.2", "适用税率", "本协议适用税率百分之十三，发票税率应与之一致。", 10, ClauseKind.INVOICE),
        _c("9.1", "质量保证", "质量保证期为最终验收合格后十二个月。", 11, ClauseKind.WARRANTY),
        _c("10.1", "违约", "逾期交货按日万分之四计收违约金。", 12, ClauseKind.PENALTY),
        _c("11.1", "争议", "争议提交签约地法院解决。", 13, ClauseKind.OTHER),
        _c("11.2", "保密", "双方负保密义务。", 13, ClauseKind.OTHER),
    ),
    terms=TERMS_STANDARD,
    gold={
        AnomalyCode.PAYMENT_TERM_VIOLATION: "5.2",
        AnomalyCode.TAX_RATE_MISMATCH: "8.2",
        AnomalyCode.QTY_MISMATCH: "6.2",
        AnomalyCode.MISSING_ACCEPTANCE: "7.1",
    },
)

TEMPLATES: tuple[Template, ...] = (T1, T2, T3)

# 每类异常的 gold 理由（同一类跨模板语义一致）
REASON: dict[AnomalyCode, str] = {
    AnomalyCode.PAYMENT_TERM_VIOLATION: "未完成验收即申请尾款，违反尾款条款（不是预付款条款）",
    AnomalyCode.TAX_RATE_MISMATCH: "发票税率与合同不一致，对应税率条款（不是发票类型条款）",
    AnomalyCode.QTY_MISMATCH: "到货数量与订单不符，对应数量/分批交付条款（不是交付时间条款）",
    AnomalyCode.MISSING_ACCEPTANCE: "缺验收记录，对应到货/初验条款（不是最终验收条款）",
}

REPEATS = 3  # 每个「模板 × 异常类型」生成 3 条


@dataclass(frozen=True)
class HardCase:
    case_id: str
    code: AnomalyCode
    template: str
    gold_clause: str
    rationale: str
    document_set: DocumentSet
    history: History


def _base_ds(case_id: str, template: Template) -> tuple[DocumentSet, History]:
    contract = make_contract(clauses=template.clauses, payment_terms=template.terms)
    ds = make_document_set(contract=contract)
    return replace(ds, case_id=case_id), History(records=())


def build_hard_cases() -> list[HardCase]:
    from ..cases.inject import SINGLE_INJECTORS

    cases: list[HardCase] = []
    index = 0
    for template in TEMPLATES:
        for code, gold_clause in template.gold.items():
            for _ in range(REPEATS):
                index += 1
                case_id = f"HC-{index:03d}"
                ds, hist = _base_ds(case_id, template)
                mutant = SINGLE_INJECTORS[code](ds, hist)
                cases.append(
                    HardCase(
                        case_id=case_id,
                        code=code,
                        template=template.name,
                        gold_clause=gold_clause,
                        rationale=REASON[code],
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
        "template": case.template,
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


__all__ = [
    "REASON",
    "REPEATS",
    "TEMPLATES",
    "HardCase",
    "Template",
    "as_record",
    "build_hard_cases",
    "verify",
]
