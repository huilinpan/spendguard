"""临时调研：真实合同里"合同总价"是怎么写的（决定 gold 抽取规则）。"""

from __future__ import annotations

import re
from pathlib import Path

import fitz

PDF_DIR = Path(r"C:\Users\hp\Documents\deepseek-harness\default-workspace\work\contractguard\data\pdf_contracts")
KEYS = ("合同总价", "合同金额", "合同价款", "总价", "合计", "总金额", "金额")


def main() -> int:
    for path in sorted(PDF_DIR.glob("*.pdf"))[:8]:
        doc = fitz.open(path)
        text = "\n".join(page.get_text() for page in list(doc)[:4])
        doc.close()
        print("=" * 16, path.name, "chars", len(text))
        hits = 0
        for line in text.splitlines():
            line = line.strip()
            if not line or not any(k in line for k in KEYS):
                continue
            if not re.search(r"\d", line):
                continue
            print("   ", line[:100])
            hits += 1
            if hits >= 6:
                break
        if hits == 0:
            print("    （没有含金额关键字的行）")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
