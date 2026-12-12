"""真实合同字段级评测：拿带人工标注（gold）的真实 PDF 跑 OCR，算字段准确率。

    ZHIPU_API_KEY=... python scripts/eval_real_ocr.py
    ... --pdf-dir <目录> --limit 3 --model glm-4-flash

口径（每个字段四态）：
    ✅ 正确    ❌ 错误    ∅ 未抽出（模型给 null）    —  不适用（gold 为空）

指标：
- 字段准确率 = 正确 / (正确 + 错误 + 未抽出)
- 合同级"关键字段全对" = 合同编号 + 供应商 + 金额 三项都对
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.ingest.extract import ExtractionService  # noqa: E402
from spendguard.ingest.providers import GLMProvider  # noqa: E402
from spendguard.ingest.types import DocType  # noqa: E402

GOLD_HUMAN = ROOT / "data" / "eval" / "real_contracts.json"
GOLD_AUTO = ROOT / "data" / "eval" / "real_contracts_auto.json"
GOLD = GOLD_HUMAN
DEFAULT_PDF_DIR = ROOT.parent / "contractguard" / "data" / "pdf_contracts"
OUT_HUMAN = ROOT / "data" / "eval" / "real_ocr_results.json"
OUT_AUTO = ROOT / "data" / "eval" / "real_ocr_auto_results.json"

# gold 字段 → 抽取字段
FIELD_MAP = {
    "contract_no": "contract_no",
    "party_b": "supplier_name",
    "party_a": "buyer_name",
    "total_amount": "total_amount",
    "signed_on": "signed_on",
}
KEY_FIELDS = ("contract_no", "party_b", "total_amount")


def normalize_name(value: str | None) -> str:
    """公司名归一：去掉括号别名（"X（Y）" 与 "X" 视为同一主体）与公司后缀。"""
    if not value:
        return ""
    text = value.strip()
    text = re.sub(r"[（(][^）)]*[）)]", "", text)  # 去括号别名
    for suffix in ("股份有限公司", "有限责任公司", "有限公司", "公司"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return "".join(text.split())


def normalize_date(value: str | None) -> date | None:
    if not value:
        return None
    text = value.strip().replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d", "%Y年%m月%d日", "%Y-%m", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def normalize_amount(value: str | None) -> Decimal | None:
    if not value:
        return None
    cleaned = value.replace("¥", "").replace("￥", "").replace(",", "").replace("元", "").strip()
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def compare(field: str, gold_value: Any, got_value: str | None) -> str:
    if gold_value in (None, "", []):
        return "na"
    if not got_value:
        return "missing"
    if field in {"party_a", "party_b"}:
        return "ok" if normalize_name(str(gold_value)) == normalize_name(got_value) else "wrong"
    if field == "total_amount":
        gold_amount, got_amount = normalize_amount(str(gold_value)), normalize_amount(got_value)
        return "ok" if gold_amount is not None and gold_amount == got_amount else "wrong"
    if field == "signed_on":
        return "ok" if normalize_date(str(gold_value)) == normalize_date(got_value) else "wrong"
    gold_text = "".join(str(gold_value).split()).lower()
    got_text = "".join(got_value.split()).lower()
    if field == "contract_no":
        # 编号只比"内容"：去掉括号/横线/下划线，且允许一方是另一方的前缀
        # （真实合同里编号常在换行处断开，gold 或抽取都可能只有半截）
        strip = lambda s: re.sub(r"[\[\]（）()\-—_\s]", "", s).lower()  # noqa: E731
        g, o = strip(gold_text), strip(got_text)
        if not g or not o:
            return "wrong"
        if g == o:
            return "ok"
        if min(len(g), len(o)) >= 10 and (g in o or o in g):
            return "ok"
        return "wrong"
    return "ok" if gold_text == got_text else "wrong"


def evaluate_one(item: dict[str, Any], pdf_dir: Path, service: ExtractionService) -> dict[str, Any]:
    pdf = pdf_dir / item["source_pdf"]
    outcome: dict[str, Any] = {"id": item["id"], "pdf": item["source_pdf"], "exists": pdf.exists(), "fields": {}}
    if not pdf.exists():
        outcome["error"] = "PDF 不存在"
        return outcome

    try:
        extraction = service.extract(pdf.read_bytes(), pdf.name, DocType.CONTRACT)
    except Exception as exc:  # noqa: BLE001
        outcome["error"] = f"{type(exc).__name__}: {exc}"
        return outcome

    outcome["provider"] = extraction.provider
    outcome["pages"] = extraction.page_count
    for gold_field, extracted_field in FIELD_MAP.items():
        candidate = extraction.fields.get(extracted_field)
        got = candidate.value if candidate else None
        outcome["fields"][gold_field] = {
            "gold": item.get(gold_field),
            "got": got,
            "confidence": round(candidate.confidence, 3) if candidate else 0.0,
            "status": compare(gold_field, item.get(gold_field), got),
        }
    return outcome


WEB_CORPUS = ROOT / "data" / "eval" / "web_contracts.jsonl"
OUT_WEB = ROOT / "data" / "eval" / "real_ocr_web_results.json"


def evaluate_text_item(item: dict[str, Any], service: ExtractionService) -> dict[str, Any]:
    """文本语料（公开合同公告）：走文本抽取路径，字段与 gold 同源。"""
    outcome: dict[str, Any] = {"id": item["id"], "pdf": item.get("source", "web"), "exists": True, "fields": {}}
    try:
        extraction = service.extract(item["text"].encode("utf-8"), f"{item['id']}.txt", DocType.CONTRACT)
    except Exception as exc:  # noqa: BLE001
        outcome["error"] = f"{type(exc).__name__}: {exc}"
        return outcome
    outcome["provider"] = extraction.provider
    outcome["pages"] = extraction.page_count
    for gold_field, extracted_field in FIELD_MAP.items():
        candidate = extraction.fields.get(extracted_field)
        got = candidate.value if candidate else None
        outcome["fields"][gold_field] = {
            "gold": item.get(gold_field),
            "got": got,
            "confidence": round(candidate.confidence, 3) if candidate else 0.0,
            "status": compare(gold_field, item.get(gold_field), got),
        }
    return outcome


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"ok": 0, "wrong": 0, "missing": 0, "na": 0}
    per_field: dict[str, dict[str, int]] = {}
    key_all_correct = 0
    usable = 0

    for result in results:
        if "error" in result:
            continue
        usable += 1
        for field, detail in result["fields"].items():
            status = detail["status"]
            counts[status] = counts.get(status, 0) + 1
            slot = per_field.setdefault(field, {"ok": 0, "wrong": 0, "missing": 0, "na": 0})
            slot[status] = slot.get(status, 0) + 1
        if all(result["fields"][f]["status"] == "ok" for f in KEY_FIELDS):
            key_all_correct += 1

    judged = counts["ok"] + counts["wrong"] + counts["missing"]
    return {
        "contracts": len(results),
        "usable": usable,
        "field_counts": counts,
        "field_accuracy": round(counts["ok"] / judged, 4) if judged else 0.0,
        "contracts_key_all_correct": key_all_correct,
        "key_all_rate": round(key_all_correct / usable, 4) if usable else 0.0,
        "per_field": per_field,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pdf-dir", default=str(DEFAULT_PDF_DIR))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--model", default=os.environ.get("OCR_MODEL", "glm-4-flash"))
    parser.add_argument("--from-results", action="store_true", help="不重新调模型，按新口径重算已有结果")
    parser.add_argument("--gold", choices=["human", "auto", "web"], default="human")
    args = parser.parse_args(argv)

    key = os.environ.get("ZHIPU_API_KEY") or os.environ.get("GLM_API_KEY") or ""
    if not key and not args.from_results:
        print("缺少 ZHIPU_API_KEY")
        return 2

    if args.gold == "web":
        rows = [json.loads(line) for line in WEB_CORPUS.read_text(encoding="utf-8").splitlines() if line.strip()]
        if args.limit:
            rows = rows[: args.limit]
        key = os.environ.get("ZHIPU_API_KEY") or os.environ.get("GLM_API_KEY") or ""
        if not key:
            print("缺少 ZHIPU_API_KEY")
            return 2
        service = ExtractionService(provider=GLMProvider(api_key=key, model=args.model))
        results = []
        for item in rows:
            result = evaluate_text_item(item, service)
            results.append(result)
            if "error" in result:
                print(f"{item['id']}: 失败 {result['error']}")
            else:
                marks = "".join(
                    {"ok": "✅", "wrong": "❌", "missing": "∅", "na": "—"}[detail["status"]]
                    for detail in result["fields"].values()
                )
                print(f"{item['id']}: {marks}")
        summary = summarize(results)
        OUT_WEB.write_text(
            json.dumps({"model": args.model, "summary": summary, "results": results}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\n字段准确率：{summary['field_accuracy']:.1%}  关键字段全对：{summary['contracts_key_all_correct']}/{summary['usable']}")
        for field, slot in summary["per_field"].items():
            judged = slot["ok"] + slot["wrong"] + slot["missing"]
            if judged:
                print(f"  {field:14s} ✅{slot['ok']} ❌{slot['wrong']} ∅{slot['missing']}  {slot['ok'] / judged:.0%}")
        return 0

    gold_path = GOLD_AUTO if args.gold == "auto" else GOLD_HUMAN
    out_path = OUT_AUTO if args.gold == "auto" else OUT_HUMAN
    gold = json.loads(gold_path.read_text(encoding="utf-8"))
    if args.limit:
        gold = gold[: args.limit]

    if args.from_results:
        saved = json.loads(out_path.read_text(encoding="utf-8"))
        by_id = {item["id"]: item for item in json.loads(gold_path.read_text(encoding="utf-8"))}
        for result in saved["results"]:
            if "error" in result:
                continue
            item = by_id.get(result["id"], {})
            for gold_field, detail in result["fields"].items():
                # 用**当前 gold 文件**重算，而不是结果里存的旧 gold——否则改了 gold 也白改
                gold_value = item.get(gold_field, detail.get("gold"))
                detail["gold"] = gold_value
                detail["status"] = compare(gold_field, gold_value, detail.get("got"))
        summary = summarize(saved["results"])
        saved["summary"] = summary
        out_path.write_text(json.dumps(saved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"字段准确率：{summary['field_accuracy']:.1%}  关键字段全对：{summary['contracts_key_all_correct']}/{summary['usable']}")
        for field, slot in summary["per_field"].items():
            judged = slot["ok"] + slot["wrong"] + slot["missing"]
            if judged:
                print(f"  {field:14s} ✅{slot['ok']} ❌{slot['wrong']} ∅{slot['missing']}  {slot['ok'] / judged:.0%}")
        return 0

    pdf_dir = Path(args.pdf_dir)
    service = ExtractionService(provider=GLMProvider(api_key=key, model=args.model))
    results = []
    for item in gold:
        result = evaluate_one(item, pdf_dir, service)
        results.append(result)
        if "error" in result:
            print(f"{item['id']}: 失败 {result['error']}")
        else:
            marks = "".join(
                {"ok": "✅", "wrong": "❌", "missing": "∅", "na": "—"}[detail["status"]]
                for detail in result["fields"].values()
            )
            print(f"{item['id']}: {marks}  pages={result['pages']}")

    summary = summarize(results)
    payload = {"model": args.model, "summary": summary, "results": results}
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("\n字段准确率：{:.1%}（{} 个字段）".format(summary["field_accuracy"], sum(summary["field_counts"].values())))
    print(f"关键字段全对：{summary['contracts_key_all_correct']}/{summary['usable']} 份")
    for field, slot in summary["per_field"].items():
        judged = slot["ok"] + slot["wrong"] + slot["missing"]
        print(f"  {field:14s} ✅{slot['ok']} ❌{slot['wrong']} ∅{slot['missing']}  准确率 {slot['ok'] / judged:.0%}" if judged else "")
    print(f"\n结果写入 {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
