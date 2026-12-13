"""只读检查旧版请求和新版分组，不运行外部模型，不写入评测文件。"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.cases.evidence_checks import verify  # noqa: E402
from spendguard.cases.evidence_v2 import requests  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出完整核验结果")
    parser.add_argument("--example", action="store_true", help="输出开发集第一条策略输入，不含答案")
    args = parser.parse_args()
    if args.example:
        print(json.dumps(next(iter(requests().values())).payload(), ensure_ascii=False, indent=2))
        return
    result = verify()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    old, splits = result["legacy"], result["splits"]
    print(f"旧集 {old['requests']} 次请求，{old['unique_inputs']} 种不同输入")
    for pair, count in old["additional_findings_by_target"].items():
        print(f"  {pair}  {count} 条")
    for name in ("dev", "holdout"):
        r = splits[name]
        print(f"{name}  {r['sources']} 份合同 / {r['questions']} 题，单答案 {r['single']}，"
              f"多答案 {r['alternatives']}，缺证 {r['no_answer']}，同标题 {r['same_title']}")
    print(f"核验通过，{splits['unique_bodies']} 条不同正文。未对留出集打分。")


if __name__ == "__main__":
    main()
