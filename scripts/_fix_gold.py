"""一次性脚本：修正人工 gold 的两处错误（以原文为准），并留下证据。

依据（sichuan_scgov_lease.pdf 前两页原文）：
    单价(元)：997,000.00
    总金额(元):¥ 997,000.00          ← 明细行金额，不是合同总价
    合计金额人民币（大写）：壹佰零贰万元整 （¥1,020,000.00 ）   ← 合同总价
    采购人（甲方）：四川省人民政府办公厅机关服务中心               ← 甲方全称
"""

from __future__ import annotations

import json
from pathlib import Path

GOLD = Path(r"C:\Users\hp\Documents\deepseek-harness\default-workspace\work\spendguard\data\eval\real_contracts.json")

CORRECTIONS = {
    "RC-03": {
        "total_amount": {
            "from": "997000.00",
            "to": "1020000.00",
            "evidence": "单价(元)：997,000.00 / 总金额(元):¥ 997,000.00 是明细行；合计金额人民币（大写）：壹佰零贰万元整（¥1,020,000.00）才是合同总价",
        },
        "party_a": {
            "from": "四川省人民政府办公厅",
            "to": "四川省人民政府办公厅机关服务中心",
            "evidence": "采购人（甲方）：四川省人民政府办公厅机关服务中心",
        },
    }
}


def main() -> None:
    rows = json.loads(GOLD.read_text(encoding="utf-8"))
    for row in rows:
        fixes = CORRECTIONS.get(row["id"])
        if not fixes:
            continue
        applied = []
        for field, detail in fixes.items():
            if row.get(field) == detail["from"]:
                row[field] = detail["to"]
                applied.append({"field": field, "from": detail["from"], "to": detail["to"], "evidence": detail["evidence"]})
                print(f"{row['id']}.{field}: {detail['from']} -> {detail['to']}")
        if applied:
            row.setdefault("corrections", []).extend(applied)
    GOLD.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("patched gold:", GOLD)


if __name__ == "__main__":
    main()
