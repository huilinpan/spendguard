"""模型只负责措辞：三道守卫 + 回退模板。

这组测试证明的不是"模型会说人话"，而是**模型说错话时系统不会跟着错**。
"""

from __future__ import annotations

import pytest

from spendguard.agent import ScriptedLLM, narrate, run_case
from spendguard.agent.llm import NullLLM
from spendguard.agent.narrate import build_prompt, check_text
from spendguard.cases import BY_ID

GOOD_BLOCKED_TEXT = (
    "结论：本次申请不可付款，建议转人工复核。"
    "原因：合同要求验收，但系统中没有有效的验收记录；同时按付款条件计算，"
    "截至审核时点应付额度为 0.00，本次申请 120000.00 超出应付范围。"
    "建议：请先补齐验收单，再复核付款条款后重新提交。"
)

GOOD_PAYABLE_TEXT = (
    "结论：本次单据可以付款。"
    "原因：金额、数量、税率、供应商主体与时序检查全部通过，未发现阻断项，"
    "发票金额与订单一致，验收记录完整。"
    "建议：按正常流程提交付款，并在归档时保留本次审核记录备查。"
)


@pytest.fixture(scope="module")
def blocked_result():
    case = BY_ID["W1-C06"]
    return run_case(case.document_set, case.history)


@pytest.fixture(scope="module")
def payable_result():
    case = BY_ID["W1-N01"]
    return run_case(case.document_set, case.history)


# ---------------------------------------------------------------- 回退


def test_no_client_falls_back(blocked_result) -> None:
    n = narrate(blocked_result, None)
    assert n.status == "fallback"
    assert "结论" in n.text and "建议" in n.text


def test_null_client_falls_back(blocked_result) -> None:
    n = narrate(blocked_result, NullLLM())
    assert n.status == "fallback"
    assert n.reason == "未配置模型"


def test_client_exception_falls_back(blocked_result) -> None:
    n = narrate(blocked_result, ScriptedLLM("", raises=True))
    assert n.status == "fallback"
    assert "模型调用失败" in (n.reason or "")


def test_empty_output_falls_back(blocked_result) -> None:
    n = narrate(blocked_result, ScriptedLLM(""))
    assert n.status == "fallback"


def test_too_short_falls_back(blocked_result) -> None:
    n = narrate(blocked_result, ScriptedLLM("不可付款。"))
    assert n.status == "fallback"
    assert "过短" in (n.reason or "")


def test_too_long_falls_back(blocked_result) -> None:
    n = narrate(blocked_result, ScriptedLLM("不可付款。" * 400))
    assert n.status == "fallback"
    assert "过长" in (n.reason or "")


# ---------------------------------------------------------------- 数字守卫


def test_hallucinated_number_rejected(blocked_result) -> None:
    bad = GOOD_BLOCKED_TEXT + "另外，供应商还欠我们 4567.89 元。"
    n = narrate(blocked_result, ScriptedLLM(bad))
    assert n.status == "fallback"
    assert "无出处的数字" in (n.reason or "")


def test_numbers_from_evidence_allowed(blocked_result) -> None:
    n = narrate(blocked_result, ScriptedLLM(GOOD_BLOCKED_TEXT))
    assert n.status == "ok", n.reason


def test_clause_number_and_page_allowed(blocked_result) -> None:
    """批测发现：9/30 回退全是模型引用了条款号 3.2/5.1 与页码 4/7。这是 bug，不是幻觉。"""
    text = GOOD_BLOCKED_TEXT + "上述判断依据合同条款 5.1（第 7 页）与付款条款 3.2（第 4 页）。"
    n = narrate(blocked_result, ScriptedLLM(text))
    assert n.status == "ok", n.reason


def test_thousands_separator_allowed(blocked_result) -> None:
    text = GOOD_BLOCKED_TEXT.replace("120000.00", "120,000.00")
    n = narrate(blocked_result, ScriptedLLM(text))
    assert n.status == "ok", n.reason


def test_hallucinated_clause_number_still_rejected(blocked_result) -> None:
    text = GOOD_BLOCKED_TEXT + "另外依据合同第 9.9 条，供应商还需支付违约金。"
    n = narrate(blocked_result, ScriptedLLM(text))
    assert n.status == "fallback"
    assert "无出处的数字" in (n.reason or "")


# ---------------------------------------------------------------- 结论守卫


def test_affirmative_text_rejected_when_blocked(blocked_result) -> None:
    bad = (
        "结论：本次单据可以付款。原因：系统复核后认为风险可控，金额与数量均在合理范围内，"
        "供应商信息与合同一致，发票也已经验真通过，综合判断没有实质性问题。"
        "建议：按正常流程提交付款即可。"
    )
    n = narrate(blocked_result, ScriptedLLM(bad))
    assert n.status == "fallback"
    assert "肯定措辞" in (n.reason or "")


def test_negative_text_rejected_when_payable(payable_result) -> None:
    bad = (
        "结论：本次单据驳回，不予支付。原因：虽然金额、数量、税率、供应商与时序各项检查均通过，"
        "但出于谨慎考虑，仍建议退回申请人补充说明后重新走审批流程。"
        "建议：暂缓付款，待补充材料后再评估。"
    )
    n = narrate(payable_result, ScriptedLLM(bad))
    assert n.status == "fallback"
    assert "否定措辞" in (n.reason or "")


def test_negated_affirmative_is_not_a_violation(blocked_result) -> None:
    """"不可以付款""不建议付款"里的"可以付款""建议付款"不算肯定措辞。

    批测时 W1-S08 就是被这个子串匹配误杀的。
    """
    text = GOOD_BLOCKED_TEXT.replace(
        "结论：本次申请不可付款，建议转人工复核。",
        "结论：本次申请不可以付款，也不建议付款，需要转人工复核。",
    )
    n = narrate(blocked_result, ScriptedLLM(text))
    assert n.status == "ok", n.reason


def test_good_text_accepted(payable_result) -> None:
    n = narrate(payable_result, ScriptedLLM(GOOD_PAYABLE_TEXT, tokens=321))
    assert n.status == "ok", n.reason
    assert n.tokens == 321
    assert n.text == GOOD_PAYABLE_TEXT.strip()


# ---------------------------------------------------------------- 边界不变量


def test_narration_never_changes_result(blocked_result) -> None:
    before = (
        blocked_result.codes,
        blocked_result.can_pay,
        blocked_result.disposition,
        tuple((f.code, f.expected, f.actual) for f in blocked_result.findings),
    )
    narrate(blocked_result, ScriptedLLM(GOOD_BLOCKED_TEXT))
    narrate(blocked_result, ScriptedLLM("结论：可以付款。" * 10))
    after = (
        blocked_result.codes,
        blocked_result.can_pay,
        blocked_result.disposition,
        tuple((f.code, f.expected, f.actual) for f in blocked_result.findings),
    )
    assert before == after


def test_prompt_does_not_leak_raw_documents(blocked_result) -> None:
    system, user = build_prompt(blocked_result)
    # 源文件哈希、字段定义这些不该出现在给模型的提示里
    assert "source_hash" not in user
    assert blocked_result.case_id in user
    assert "只能改写" in system


def test_check_text_rejects_empty(blocked_result) -> None:
    ok, reason = check_text(blocked_result, "   ")
    assert ok is False
    assert "空文本" in (reason or "")
