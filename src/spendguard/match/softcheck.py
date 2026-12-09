"""软校验：把"数据坏了"变成一条发现项，而不是让整条链路崩掉。

真实场景里，脏数据（缺字段、类型错、引用断裂）比业务异常常见得多。
如果它们直接抛异常，业务方看到的不是"这单有问题"，而是"系统又挂了"——
下一步就是绕过系统走邮件审批。

所以：
- `safe_load()` 用契约校验，失败时把错误位置压成一条 `data_invalid`，
  同时尽量保留能解析的部分；
- `assess()` 在业务判定之外补一条 `data_incomplete`，说明"哪项检查没做"。
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from ..contracts import DocumentSet, Finding, History, Severity, Verdict
from .anomaly import AnomalyCode, spec
from .engine import evaluate


def _mk(code: AnomalyCode, *, field_path: str, message: str) -> Finding:
    s = spec(code)
    return Finding(
        code=code.value,
        severity=s.default_severity,
        disposition=s.disposition,
        field_path=field_path,
        message=message,
    )


def safe_load(payload: dict[str, Any]) -> tuple[DocumentSet | None, Finding | None]:
    """返回 (单据集, 错误发现)。成功时错误为 None，失败时单据集为 None。"""
    try:
        return DocumentSet.model_validate(payload), None
    except ValidationError as exc:
        errors = exc.errors()
        first = errors[0] if errors else {}
        loc = ".".join(str(p) for p in first.get("loc", ())) or "document_set"
        msg = first.get("msg", "结构非法")
        detail = f"{loc}：{msg}"
        if len(errors) > 1:
            detail += f"（另有 {len(errors) - 1} 处）"
        return None, _mk(
            AnomalyCode.DATA_INVALID,
            field_path=loc,
            message=f"单据无法通过契约校验，已转人工补数据 —— {detail}",
        )


def incomplete_findings(ds: DocumentSet) -> list[Finding]:
    """列出"因为缺字段所以没查"的项。缺失不等于异常，但必须让人知道。"""
    out: list[Finding] = []
    if ds.contract.tax_rate is None:
        out.append(
            _mk(
                AnomalyCode.DATA_INCOMPLETE,
                field_path="contract.tax_rate",
                message="合同未约定税率，税率一致性检查已跳过",
            )
        )
    if ds.contract.payee_account is None or ds.payment_request.payee_account is None:
        out.append(
            _mk(
                AnomalyCode.DATA_INCOMPLETE,
                field_path="contract.payee_account",
                message="合同或付款申请缺少收款账户，账户一致性检查已跳过",
            )
        )
    return out


def assess(ds: DocumentSet, history: History | None = None) -> Verdict:
    """业务判定 + 数据质量标注。

    数据质量项是 INFO，不会让 can_pay 变 False ——
    它们的作用是"不许沉默"，不是"加一道卡"。
    """
    base = evaluate(ds, history)
    findings = [*base.findings, *incomplete_findings(ds)]
    findings.sort(key=lambda f: spec(AnomalyCode(f.code)).priority)
    return Verdict(case_id=base.case_id, findings=tuple(findings))


def quality_findings(verdict: Verdict) -> tuple[Finding, ...]:
    return tuple(f for f in verdict.findings if f.code in {c.value for c in (AnomalyCode.DATA_INCOMPLETE, AnomalyCode.DATA_INVALID)})


def business_findings(verdict: Verdict) -> tuple[Finding, ...]:
    q = {c.value for c in (AnomalyCode.DATA_INCOMPLETE, AnomalyCode.DATA_INVALID)}
    return tuple(f for f in verdict.findings if f.code not in q)
