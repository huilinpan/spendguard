"""打印真实合同的字段候选上下文，供人工核对标注。

    python scripts/probe_real.py --show fujian_frame_goods.pdf
"""

from __future__ import annotations

import glob
import os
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
FIELDS = ("contract_no", "party_a", "party_b", "sign_date", "total_amount", "payment_page")

_AMOUNT = re.compile(r"[¥￥]?\s?[0-9][0-9,]{3,}\.\d{2}")


def show(name: str) -> None:
    path = Path(PDF_DIR) / name
    r = extract(path)
    print(f"== {name}  pages={r.pages}")
    for k in FIELDS:
        print(f"   {k:14s}= {getattr(r, k)}")
    pages = read_pages(path)
    full = _compact(" ".join(p.text for p in pages))
    print("   -- 金额候选 --")
    for m in _AMOUNT.finditer(full):
        print("     ", full[max(0, m.start() - 24) : m.end() + 4])
    print("   -- 付款条款 --")
    print("     page", r.payment_page, "|", (r.payment_clause or "")[:160])
    print()


def main(argv: list[str]) -> int:
    if "--show" in argv:
        idx = argv.index("--show")
        names = argv[idx + 1 :]
        for n in names:
            show(n)
        return 0
    files = sorted(glob.glob(os.path.join(str(PDF_DIR), "*.pdf")))
    perfect = 0
    for f in files:
        r = extract(Path(f))
        got = sum(1 for k in FIELDS if getattr(r, k))
        perfect += 1 if got == len(FIELDS) else 0
        print(f"{os.path.basename(f)[:30]:32s} {got}/6  total={r.total_amount} date={r.sign_date} no={r.contract_no}")
    print(f"\nall6: {perfect}/{len(files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
