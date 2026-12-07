"""半真实 holdout 评测：真实合同字段 + 合成单据 + 11 类注入。

    python scripts/eval_real.py

产出 `docs/W4-半真实Holdout.md`，除检出率外还核对**证据页码**是否落在真实条款页。
"""

from __future__ import annotations

import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.agent import run_case  # noqa: E402
from spendguard.cases.realhold import build_base, build_cases, load  # noqa: E402
from spendguard.match.anomaly import AnomalyCode  # noqa: E402
from spendguard.match.engine import evaluate  # noqa: E402

OUT = ROOT / "docs" / "W4-半真实Holdout.md"

# 这些异常在取证时会去拉条款，因此可以核对页码
CLAUSE_CODES = {
    AnomalyCode.AMOUNT_MISMATCH,
    AnomalyCode.CUMULATIVE_OVER_CONTRACT,
    AnomalyCode.PAYMENT_TERM_VIOLATION,
    AnomalyCode.MISSING_ACCEPTANCE,
}


def main() -> int:
    contracts = {c.id: c for c in load()}
    cases = build_cases()

    rows = []
    exact = 0
    evidence_ok = 0
    evidence_total = 0
    fp = 0
    normals = 0

    for case in cases:
        rc = contracts[case.case_id.split("-")[0] + "-" + case.case_id.split("-")[1]]
        actual = {f.code for f in evaluate(case.ds, case.history).findings}
        expected = {c.value for c in case.codes} or {"normal"}
        ok = actual == expected
        exact += 1 if ok else 0
        if not case.codes:
            normals += 1
            fp += 0 if actual == {"normal"} else 1

        ev_page = "-"
        if case.codes and case.codes[0] in CLAUSE_CODES:
            evidence_total += 1
            result = run_case(case.ds, case.history)
            want = rc.payment_page
            for clause in rc.clauses:
                if clause.kind.value == "acceptance" and case.codes[0] is AnomalyCode.MISSING_ACCEPTANCE:
                    want = clause.page
            hit = [e for e in result.evidence if e.page == want]
            if hit:
                evidence_ok += 1
                ev_page = str(want)
            else:
                ev_page = f"期望{want} 实际{[e.page for e in result.evidence]}"

        rows.append((case, rc, sorted(expected), sorted(actual), ok, ev_page))

    lines = [
        "# W4 半真实 Holdout",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ 合同 {len(contracts)} 份 ｜ 用例 {len(cases)} 条",
        ">",
        "> **合同侧真实**（金额/日期/主体/条款原文与页码人工核定，来自公开政府采购合同 PDF）；",
        "> **单据侧合成**（采购订单/收货单/发票/付款申请按合同金额构造）。",
        "",
        "## 一、总览",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 用例全部正确 | **{exact}/{len(cases)}** |",
        f"| 正常组误报 | {fp}/{normals} |",
        f"| 证据页码命中 | {evidence_ok}/{evidence_total} |",
        "",
        "## 二、真实合同清单",
        "",
        "| 合同 | 来源 PDF | 编号 | 金额 | 签约日 | 付款条款页 | 备注 |",
        "|---|---|---|---|---|---:|---|",
    ]
    for rc in contracts.values():
        lines.append(
            f"| {rc.id} | `{rc.source_pdf}` | {rc.contract_no} | {rc.total_amount:,} | {rc.signed_on} "
            f"| {rc.payment_page} | {rc.note} |"
        )

    lines += [
        "",
        "## 三、逐条",
        "",
        "| 用例 | 异常 | 期望 | 实际 | 证据页 | 结果 |",
        "|---|---|---|---|---|---|",
    ]
    for case, rc, exp, act, ok, ev in rows:
        lines.append(
            f"| `{case.case_id}` | {case.codes[0].value if case.codes else '正常'} | {', '.join(exp)} "
            f"| {', '.join(act)} | {ev} | {'✅' if ok else '❌'} |"
        )

    lines += [
        "",
        "## 四、真实数据带来的三个观察",
        "",
        "1. **大金额不影响判定**：4,687,000.00 这种量级下 `Decimal` 与 0.01 容差仍然正确，没有浮点漂移；",
        "2. **真实条款是表格/表单文本**：付款方式在 PDF 里是"
        "「期次 支付金额 计划支付日期 收款人 支付说明」的表格行，"
        "系统仍能引用到正确页码，报告可读性没被拖垮；",
        "3. **真实合同自己就不一致**：RC-03 的付款计划写 1,020,000，合同总额却是 997,000。"
        "我们的 `PaymentTerm` 只有**比例**字段、没有**计划金额**字段，**表达不了这个差异**。"
        "这是真实数据暴露的建模缺口，已记入 backlog。",
        "",
        "## 五、局限",
        "",
        "- 合同只有 3 份，且都是政府采购模板，条款结构单一；",
        "- 单据侧全为合成，真实发票/收货单没有公开可用的样本；",
        "- 因真实合同不写税率，`tax_rate_mismatch` 在 holdout 中被跳过"
        "（合同未约定税率时引擎本就不判，这是设计而非缺陷）；",
        "- 条款只有「付款」「验收」两类，数量/时序类异常取证时拉不到条款。",
        "",
    ]

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"written: {OUT}")
    print(f"exact {exact}/{len(cases)}  fp {fp}/{normals}  evidence {evidence_ok}/{evidence_total}")
    return 0 if exact == len(cases) and fp == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
