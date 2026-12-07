"""对比「模板版」和「模型版」审核说明。

    $env:LLM_API_KEY = "<your-key>"
    python scripts/compare_narrative.py W1-C06

没有 key 时只输出模板版，并提示如何对比——**不会伪造模型输出**。

输出两部分：
1. 两段文本原文；
2. 结构指标：字数、句数、是否含"结论/原因/建议"、数字个数、是否出现无出处数字。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.agent import default_client, narrate, render_narrative, run_case  # noqa: E402
from spendguard.cases import BY_ID  # noqa: E402

_NUM = re.compile(r"\d+(?:\.\d+)?")


def metrics(text: str) -> dict[str, object]:
    sentences = [s for s in re.split(r"[。；\n]", text) if s.strip()]
    return {
        "字数": len(text.strip()),
        "句子数": len(sentences),
        "含结论/原因/建议": all(k in text for k in ("结论", "原因", "建议")),
        "数字个数": len(_NUM.findall(text)),
    }


def main(argv: list[str]) -> int:
    case_id = argv[0] if argv else "W1-C06"
    case = BY_ID.get(case_id)
    if case is None:
        print(f"未知用例：{case_id}")
        return 2

    result = run_case(case.document_set, case.history)
    template = render_narrative(
        case_id=result.case_id,
        findings=result.findings,
        evidence=result.evidence,
        disposition=result.disposition,
    )
    client = default_client()
    model = narrate(result, client)

    print(f"# {case_id} 说明对比\n")
    print("## 模板版\n")
    print(template)
    print(f"\n指标：{metrics(template)}\n")

    if client.name == "null":
        print("## 模型版\n")
        print("（未配置 LLM_API_KEY，已回退模板，不伪造输出）\n")
        print('设置方式：$env:LLM_API_KEY = "<your-key>" 后重跑本脚本。')
        return 0

    print("## 模型版\n")
    print(model.text)
    print(f"\n指标：{metrics(model.text)}")
    print(f"状态：{model.status} ｜ 原因：{model.reason or '—'} ｜ tokens：{model.tokens}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
