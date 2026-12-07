"""打印候选合同的字段上下文，供人工核定（半真实 holdout 的标注步骤）。

    python scripts/dump_real_fields.py fujian_frame_goods.pdf sichuan_chengdu_lease.pdf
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

from spendguard.parse.contract_extract import _compact, extract, read_pages  # noqa: E402

PDF_DIR = ROOT.parent / "contractguard" / "data" / "pdf_contracts"
_AMOUNT = re.compile(r"[¥￥]?[0-9][0-9,]{3,}\.\d{2}")


def dump(name: str) -> None:
    path = PDF_DIR / name
    pages = read_pages(path)
    full = _compact(" ".join(p.text for p in pages))
    r = extract(path)
    print("=" * 20, name, f"pages={len(pages)}")
    print("extracted:", r.as_dict())

    print("-- 金额出现处（前 6 个）--")
    for i, m in enumerate(_AMOUNT.finditer(full)):
        if i >= 6:
            break
        print("  ", full[max(0, m.start() - 40) : m.end() + 6])
    print("-- 签订时间出现处 --")
    for m in re.finditer(r"(签订时间|签订日期|签署日期)[^。]{0,30}", full):
        print("  ", m.group(0)[:60])
        break
    print("-- 付款相关段落（按页）--")
    shown = 0
    for p in pages:
        for m in re.finditer(r"(付款|支付)", p.text):
            seg = _compact(p.text)[max(0, m.start() - 60) : m.start() + 200]
            print(f"   p{p.no}: {seg[:220]}")
            shown += 1
            break
        if shown >= 2:
            break
    print()


if __name__ == "__main__":
    for n in sys.argv[1:]:
        dump(n)
