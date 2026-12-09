"""审核报告渲染（纯函数，不调模型）。

W2 阶段报告是模板化生成；W3 会把「措辞」交给模型，但**结论、数字、条款引用全部来自代码**。
"""

from __future__ import annotations

from ..contracts import Disposition, Finding, Severity
from .state import Evidence

_DISPOSITION_TEXT = {
    Disposition.PASS: "通过",
    Disposition.REMEDIATE: "补材料后可过",
    Disposition.MANUAL: "转人工复核",
    Disposition.REJECT: "拒绝",
}


def render_report(
    *,
    case_id: str,
    findings: tuple[Finding, ...],
    evidence: tuple[Evidence, ...],
    disposition: Disposition,
    audit_calls: int = 0,
    budget_calls: int = 0,
    quality: tuple[Finding, ...] = (),
) -> str:
    blocking = [f for f in findings if f.severity is Severity.BLOCK]
    lines = [
        f"# 审核报告 · {case_id}",
        "",
        f"**结论**：{'可付款' if not blocking else '不可付款'}（处置建议：{_DISPOSITION_TEXT[disposition]}）",
        "",
        f"- 命中异常：{len([f for f in findings if f.code != 'normal'])} 类，其中阻断 {len(blocking)} 条",
        f"- 工具调用：{audit_calls} 次（预算 {budget_calls}）",
        "",
    ]

    if not blocking:
        lines += ["## 结果", "", "11 类异常均未命中，可直接通过。", ""]
    else:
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
) -> str:
    """模板版"人话说明"：结构与模型输出对齐（结论 / 原因 / 建议），便于直接对比。

    这是 `narrate()` 的回退文本，也是可读性对比的基线。
    """
    blocking = [f for f in findings if f.severity is Severity.BLOCK]
    if blocking:
        head = f"结论：单据 {case_id} 不可付款，建议{_DISPOSITION_TEXT[disposition]}。"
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
        reasons.append("11 类异常均未命中，金额、数量、税率、供应商、时序、验收与累计额度检查全部通过")
    if evidence:
        refs = "、".join(f"{e.ref}（第 {e.page} 页）" if e.page else e.ref for e in evidence[:3])
        reasons.append(f"判断依据为合同条款 {refs}")

    if blocking:
        advice = "建议：先按上述问题补齐材料或核实来源，处理完成后再提交；涉及金额与数量的，须由经办人书面确认。"
    elif warn:
        advice = "建议：差异在容差内，可正常付款，但请在付款备注中记录该差异备查。"
    else:
        advice = "建议：按正常流程提交付款。"

    return "\n".join([head, "原因：" + "；".join(reasons) + "。", advice])
