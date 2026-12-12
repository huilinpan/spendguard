"""为真实合同 PDF 自动标注 gold（半自动，供评测用）。

为什么需要：人工标注只有 3 份，样本太小；自动标注能扩到 10+ 份。
代价：自动标注可能有错，所以**每份都记 `gold_source: auto`**，报告里与人工 gold 分开统计。

抽取规则（按优先级，命中第一条即止；多条冲突则判为歧义、弃用该字段）：
- 合同编号：`合同编号：xxx`
- 甲方：`甲方：xxx` / `甲方（全称）：xxx` / `采购单位（甲方）xxx` / `甲   方：xxx`
- 乙方：同上（乙方 / 供应商（乙方））
- 金额：**只认"合同金额/合同总价/合同价款/合计"**，明确排除 `总金额(元):` 这种明细行字段
- 签订日期：`签订时间：YYYY-MM-DD`（`signTimePostilSign` 这种占位符视为没有）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

PDF_DIR = ROOT.parent / "contractguard" / "data" / "pdf_contracts"
OUT = ROOT / "data" / "eval" / "real_contracts_auto.json"

PARTY = r"([^\n：:（(]{2,40})"

PATTERNS = {
    "contract_no": [
        re.compile(r"合同编号[：:]\s*([^\s\n]{4,40})"),
        re.compile(r"项目编号[：:]\s*([^\s\n]{4,40})"),
    ],
    "party_a": [
        re.compile(r"采购单位（甲方）\s*" + PARTY),
        re.compile(r"甲\s*方(?:（全称）)?[：:]\s*" + PARTY),
    ],
    "party_b": [
        re.compile(r"供\s*应\s*商（乙方）\s*" + PARTY),
        re.compile(r"乙\s*方(?:（全称）)?[：:]\s*" + PARTY),
    ],
    "total_amount": [
        re.compile(r"合同金额小写[：:]\s*[¥￥]?\s*([\d,]+(?:\.\d{1,2})?)"),
        re.compile(r"合同总价款?\(?人民币\)?[：:]\s*([\d,]+(?:\.\d{1,2})?)\s*元"),
        re.compile(r"合同价款与支付[^\d]{0,20}小写[：:]\s*([\d,]+(?:\.\d{1,2})?)"),
        re.compile(r"合计金额人民币（大写）[^）)]*[）)]?\s*[（(]?[¥￥]\s*([\d,]+(?:\.\d{1,2})?)"),
    ],
    "signed_on": [
        re.compile(r"签订时间[：:]\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2})"),
        re.compile(r"签订日期[：:]\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2})"),
    ],
}

NOISE = re.compile(r"(signTimePostilSign|（试行）|^\s*$)")


def _clean(value: str, field: str) -> str | None:
    text = value.strip().strip("：:，,。 ")
    text = re.sub(r"\s+", "", text) if field != "total_amount" else text.replace(" ", "")
    if not text or NOISE.search(text):
        return None
    if field in {"party_a", "party_b"}:
        text = re.sub(r"[（(].*?[）)]", "", text)
        if len(text) < 2:
            return None
    if field == "total_amount":
        text = text.replace("¥", "").replace("￥", "").replace(",", "").replace("元", "")
        try:
            float(text)
        except ValueError:
            return None
    if field == "signed_on":
        text = text.replace("年", "-").replace("月", "-").replace("/", "-").rstrip("-")
    if field == "contract_no":
        text = text.rstrip("-—_ ")
        if len(text) < 6:
            return None
    if field in {"party_a", "party_b"} and len(text) >= 38:
        return None  # 大概率被截断（换行导致），宁可不要
    return text or None


def extract_one(text: str) -> dict[str, object]:
    found: dict[str, object] = {}
    evidence: dict[str, str] = {}
    for field, patterns in PATTERNS.items():
        values: list[str] = []
        for pattern in patterns:
            for match in pattern.finditer(text):
                cleaned = _clean(match.group(1), field)
                if cleaned and cleaned not in values:
                    values.append(cleaned)
            if values:
                break  # 命中优先级更高的一类规则就不再往下找
        if len(values) == 1:
            found[field] = values[0]
            evidence[field] = values[0]
        elif len(values) > 1:
            found[field] = None  # 歧义：宁可不给，也不给错的 gold
            evidence[field] = "AMBIGUOUS: " + " | ".join(values[:3])
    return {"fields": found, "evidence": evidence}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pdf-dir", default=str(PDF_DIR))
    parser.add_argument("--max-pages", type=int, default=4)
    args = parser.parse_args(argv)

    import fitz

    pdf_dir = Path(args.pdf_dir)
    records: list[dict[str, object]] = []
    for index, pdf in enumerate(sorted(pdf_dir.glob("*.pdf")), start=1):
        doc = fitz.open(pdf)
        text = "\n".join(page.get_text() for page in list(doc)[: args.max_pages])
        doc.close()
        result = extract_one(text)
        fields = result["fields"]
        usable = bool(fields.get("contract_no")) and bool(fields.get("total_amount"))
        record = {
            "id": f"RA-{index:02d}",
            "source_pdf": pdf.name,
            "gold_source": "auto",
            "usable": usable,
            **{k: fields.get(k) for k in ("contract_no", "party_a", "party_b", "total_amount", "signed_on")},
            "evidence": result["evidence"],
        }
        records.append(record)
        marks = "".join("✓" if record.get(k) else "·" for k in ("contract_no", "party_a", "party_b", "total_amount", "signed_on"))
        print(f"{record['id']} {pdf.name:38s} {marks} {'可用' if usable else '字段不足'}")

    usable_records = [r for r in records if r["usable"]]
    OUT.write_text(json.dumps(usable_records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n可用 {len(usable_records)}/{len(records)} 份，写入 {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
