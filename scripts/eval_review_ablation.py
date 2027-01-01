"""SG-15（V3.1）独立 12 合同 / 48 报告复核价值消融命令行评测脚本（零外部 API 费用）。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.cases.review_ablation import run_ablation


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 SG-15 48 报告合同隔离复核价值消融实验")
    parser.add_argument("--rounds", type=int, default=3, help="重复运行轮次（默认 3 轮验证零波动）")
    parser.add_argument("--json-out", type=Path, default=None, help="可选输出 JSON 文件路径")
    args = parser.parse_args()

    runs = [run_ablation() for _ in range(args.rounds)]
    consistent = all(r == runs[0] for r in runs[1:])
    payload = {"rounds": args.rounds, "consistent": consistent, **runs[0]}

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"SG-15 复核价值消融（{args.rounds} 轮，一致性={consistent}）")
    iso = payload["isolation"]
    print(f"数据集：{iso['total_cases']} 份报告（dev {iso['dev_cases']} / holdout {iso['holdout_cases']}），合同/模板族/供应商重叠均为空")
    for strat, splits in payload["results"].items():
        h = splits["holdout"]
        print(
            f"- {strat:28s} [holdout] 新增拦截={h['added_catches']:2d} | 误拦={h['false_escalations']:2d} | "
            f"系统失败={h['system_failures']:2d} | 转人工率={h['manual_burden_rate']} | 费用=¥{h['total_cost_cny']} | 结论={h['adoption_verdict']}"
        )
    if not consistent:
        sys.exit(1)


if __name__ == "__main__":
    main()
