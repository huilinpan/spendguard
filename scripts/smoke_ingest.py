"""端到端冒烟：造一份合同 PDF → 抽取 → 出草稿。

    ZHIPU_API_KEY=... python scripts/smoke_ingest.py            # 真调模型
    python scripts/smoke_ingest.py --offline                    # 只看加载与草稿逻辑

只用于人工验证，不进 CI（依赖网络）。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.ingest.draft import build_draft  # noqa: E402
from spendguard.ingest.extract import ExtractionService  # noqa: E402
from spendguard.ingest.providers import GLMProvider, ReplayProvider  # noqa: E402
from spendguard.ingest.types import DocType  # noqa: E402

CONTRACT_TEXT = """\
设备采购合同

合同编号：HT-2026-0042
甲方（采购方）：上海恒达制造股份有限公司
乙方（供应商）：北京云启科技有限公司

合同总金额：人民币 120,000.00 元（含税）
增值税税率：13%
签订日期：2026-01-10
生效日期：2026-01-15
到期日期：2026-12-31

第三条 付款方式
3.1 合同签订后 10 个工作日内支付合同总价的 30% 作为预付款。
3.2 全部设备验收合格后 30 日内支付合同总价的 70%。

第五条 验收
5.1 首批设备到货后 5 个工作日内完成初验。
"""


def make_pdf(text: str) -> bytes:
    import fitz

    document = fitz.open()
    page = document.new_page()
    # 用内置字体写中文会缺字，这里先写入 ASCII 行 + 中文行分开处理
    y = 60
    for line in text.splitlines():
        try:
            page.insert_text((50, y), line, fontsize=9, fontname="china-s")
        except Exception:  # noqa: BLE001
            page.insert_text((50, y), line.encode("ascii", "ignore").decode("ascii"), fontsize=9)
        y += 14
    raw = document.tobytes()
    document.close()
    return raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--model", default="glm-4-flash")
    args = parser.parse_args(argv)

    pdf = make_pdf(CONTRACT_TEXT)
    print(f"造了一份 PDF：{len(pdf)} bytes")

    if args.offline:
        provider = ReplayProvider(
            payload={
                "fields": {
                    "contract_no": {"value": "HT-2026-0042", "confidence": 0.98},
                    "supplier_name": {"value": "北京云启科技有限公司", "confidence": 0.96},
                    "buyer_name": {"value": "上海恒达制造股份有限公司", "confidence": 0.95},
                    "total_amount": {"value": "120000.00", "confidence": 0.94},
                    "tax_rate": {"value": "0.13", "confidence": 0.93},
                    "signed_on": {"value": "2026-01-10", "confidence": 0.9},
                    "effective_from": {"value": "2026-01-15", "confidence": 0.9},
                    "effective_to": {"value": "2026-12-31", "confidence": 0.9},
                }
            }
        )
    else:
        key = os.environ.get("ZHIPU_API_KEY") or os.environ.get("GLM_API_KEY") or ""
        if not key:
            print("缺少 ZHIPU_API_KEY")
            return 2
        provider = GLMProvider(api_key=key, model=args.model)

    service = ExtractionService(provider=provider, use_cache=False)
    extraction = service.extract(pdf, "contract.pdf", DocType.CONTRACT)
    draft = build_draft(extraction)

    print(f"\nprovider={extraction.provider}  pages={extraction.page_count}")
    for field in draft.fields:
        marker = {"auto": "✓", "confirm": "?", "missing": "×"}[field.tier]
        print(f"  {marker} {field.label:24s} {field.value!r:32s} {field.confidence:.0%}")
    print(f"\nready={draft.ready}  needs_confirmation={draft.needs_confirmation}")
    if draft.issues:
        print("问题：")
        for issue in draft.issues:
            print("  -", issue)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
