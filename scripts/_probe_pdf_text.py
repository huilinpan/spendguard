"""临时调研：真实合同 PDF 的文字层长什么样，用于设计 gold 抽取规则。"""

from __future__ import annotations

import sys
from pathlib import Path

import fitz

PDF_DIR = Path(r"C:\Users\hp\Documents\deepseek-harness\default-workspace\work\contractguard\data\pdf_contracts")


def main() -> int:
    for name in ["fujian_lab.pdf", "xiamen_ship_platform.pdf", "shuangcheng_goods.pdf"]:
        path = PDF_DIR / name
        if not path.exists():
            print("missing", name)
            continue
        doc = fitz.open(path)
        text = "\n".join(page.get_text() for page in list(doc)[:3])
        doc.close()
        print("=" * 20, name, "chars:", len(text))
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for line in lines[:28]:
            print("  ", line[:80])
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
