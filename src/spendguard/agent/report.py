"""审核报告渲染（纯函数，不调模型）。

W2 阶段报告是模板化生成；W3 会把「措辞」交给模型，但**结论、数字、条款引用全部来自代码**。
"""

from __future__ import annotations

from ..contracts import Disposition, Finding, Severity
from ..match.coverage import RuleCheck, limited
from .state import Evidence

_DISPOSITION_TEXT = {
    Disposition.PASS: "通过",
    Disposition.REMEDIATE: "补材料后可过",
    Disposition.MANUAL: "转人工复核",
    Disposition.REJECT: "拒绝",
}


def coverage_section(checks: tuple[RuleCheck, ...]) -> str:
    lines = ["## 检查范围", "", "| 规则 | 状态 | 说明 |", "|---|---|---|"]
    for c in checks:
        detail = "，".join(filter(None, ("命中" if c.hit else "", c.reason))) or "未命中"
        lines.append(f"| {c.title} | {c.label} | {detail} |")
    return "\n".join(lines)


def render_report(
    *,
    case_id: str,
    findings: tuple[Finding, ...],
    evidence: tuple[Evidence, ...],
    disposition: Disposition,
    audit_calls: int = 0,
    budget_calls: int = 0,
    quality: tuple[Finding, ...] = (),
    coverage: tuple[RuleCheck, ...] = (),
) -> str:
    blocking = [f for f in findings if f.severity is Severity.BLOCK]
    conclusion = f"不可付款（处置建议为{_DISPOSITION_TEXT[disposition]}）"
    if not blocking:
        conclusion = "已执行的检查未发现阻断项，尚需补齐资料才能确认是否可付款" if limited(coverage) or quality else "可付款"
    lines = [
        f"# 审核报告 · {case_id}",
        "",
        f"**结论**　{conclusion}",
        "",
        f"- 命中异常：{len({f.code for f in findings if f.code != 'normal'})} 类，其中阻断 {len(blocking)} 条",
        f"- 工具调用：{audit_calls} 次（预算 {budget_calls}）",
        "",
    ]

    if blocking:
        lines += ["## 阻断项", "", "| 码 | 字段 | 期望 | 实际 | 说明 |", "|---|---|---|---|---|"]
        for f in blocking:
            lines.append(
                f"| `{f.code}` | `{f.field_path}` | {f.expected or '—'} | {f.actual or '—'} | {f.message} |"
            )
        lines.append("")

    warn = [f for f in findings if f.severity is Severity.WARN]
    if warn:
        lines += ["## 提示项", ""]
        for f in warn:
            lines.append(f"- `{f.code}` @ `{f.field_path}`：{f.message}")
        lines.append("")

    if evidence:
        lines += ["## 依据", ""]
        for e in evidence:
            page = f"（第 {e.page} 页）" if e.page else ""
            lines.append(f"- **{e.ref}**{page}：{e.text}")
        lines.append("")

    if coverage:
        lines += [coverage_section(coverage), ""]
    if quality:
        lines += ["## 数据质量（未执行的检查）", ""]
        for q in quality:
            lines.append(f"- `{q.field_path}`：{q.message}")
        lines.append("")

    return "\n".join(lines)


def render_narrative(
    *,
    case_id: str,
    findings: tuple[Finding, ...],
    evidence: tuple[Evidence, ...],
    disposition: Disposition,
    coverage: tuple[RuleCheck, ...] = (),
) -> str:
    """模板版"人话说明"：结构与模型输出对齐（结论 / 原因 / 建议），便于直接对比。

    这是 `narrate()` 的回退文本，也是可读性对比的基线。
    """
    blocking = [f for f in findings if f.severity is Severity.BLOCK]
    if blocking:
        head = f"结论：单据 {case_id} 不可付款，建议{_DISPOSITION_TEXT[disposition]}。"
    elif limited(coverage):
        head = f"结论：单据 {case_id} 已执行的检查未发现阻断项，仍需补齐资料。"
    else:
        head = f"结论：单据 {case_id} 可以付款。"

    reasons: list[str] = []
    for f in blocking:
        exp = f.expected or "—"
        act = f.actual or "—"
        reasons.append(f"{f.message}（期望 {exp}，实际 {act}）")
    warn = [f for f in findings if f.severity is Severity.WARN]
    for f in warn:
        reasons.append(f"另有提示项：{f.message}")
    if not reasons:
        reasons.append("已执行的检查未发现异常")
    clauses = [e for e in evidence if e.kind == "clause"]
    if clauses:
        refs = "、".join(f"{e.ref}（第 {e.page} 页）" if e.page else e.ref for e in clauses[:3])
        reasons.append(f"判断依据为合同条款 {refs}")
    if any(e.kind == "history" for e in evidence):
        reasons.append("请按报告中的合同号和申请号逐笔核对付款记录")

    if blocking:
        advice = "建议：先按上述问题补齐材料或核实来源，处理完成后再提交；涉及金额与数量的，须由经办人书面确认。"
    elif limited(coverage):
        advice = "建议：补齐或核实以下资料再审核。" + "。".join(dict.fromkeys(
            c.reason for c in coverage if c.status in ("partial", "needs_data", "not_run")
        )) + "。"
    elif warn:
        advice = "建议：差异在容差内，可正常付款，但请在付款备注中记录该差异备查。"
    else:
        advice = "建议：按正常流程提交付款。"

    return "\n".join([head, "原因：" + "；".join(reasons) + "。", advice])
