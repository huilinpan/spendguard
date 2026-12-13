"""离线交付验收。沿用原评测入口，生成物只写入临时目录。"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import demo_installment
import eval_authenticity
import eval_hard_evidence
import eval_real
import eval_w3
from spendguard.app import ingest_api
from spendguard.cases.evidence_checks import verify
from spendguard.ingest.sample import AS_OF

def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def check_demo() -> None:
    rows = [demo_installment.review(status, amount) for status, amount in demo_installment.CASES]
    recorded = json.loads((ROOT / "docs" / "分期额度复现.json").read_bytes())
    require(rows == recorded["current"], "当前分期输出与本次交付记录不同")
    for row, allowed in zip(rows, (False, False, True, True, False), strict=True):
        expected = "normal" if allowed else "payment_term_violation"
        require(row["can_pay"] == allowed and row["codes"] == [expected], f"分期边界变化 {row}")
    require(Decimal(rows[0]["remaining_from_finding"]) == Decimal("6000")
            and Decimal(rows[0]["overage_from_finding"]) == Decimal("14000"), "分期额度变化")
    print("分期通过　已付和在途均占额度，剩余 6000.00，超出 14000.00")

    drafts = ingest_api.sample_bundle()["documents"]
    ids = {name: draft["session_id"] for name, draft in drafts.items()}
    for sid in ids.values():
        ingest_api.confirm_document(sid, {})
    day = date.fromisoformat(AS_OF)
    first = ingest_api.audit_bundle(ids, as_of=day)
    require(set(first["actual"]) == {"qty_mismatch", "data_invalid"} and not first["can_pay"]
            and len(first["coverage"]) == 15, "五单漏报或检查范围变化")
    receipt = ids["goods_receipt"]
    ingest_api.confirm_document(receipt, {"lines": '[{"sku":"A01","qty_ordered":"10","qty_received":"10"}]'})
    second = ingest_api.audit_bundle(ids, as_of=day)
    require(second["actual"] == ["data_invalid"] and not second["can_pay"]
            and second["sources"]["goods_receipt"]["revision"] == 2, "修正数量后应保留账本提示")
    ingest_api.confirm_document(receipt, {"po_no": "OTHER"})
    last = ingest_api.audit_bundle(ids, as_of=day)
    require(last["steps"] == ["compose"] and len(last["coverage"]) == 15 and not last["can_pay"]
            and all(c["status"] == "not_run" for c in last["coverage"]), "关联冲突必须停在组装阶段")
    print("五单通过　实收 8 → 10 后保留账本问题，改错订单号后 15 项均未执行")


def check_suite(module, out: Path, expected: tuple[str, ...], **kwargs) -> None:
    manifest = json.loads(module.MANIFEST.read_bytes()) if hasattr(module, "MANIFEST") else None
    if manifest:
        require(hashlib.sha256(module.DATA.read_bytes()).hexdigest() == manifest["sha256"],
                f"{module.DATA.name} 与冻结摘要不符")
    original = module.OUT
    stream = StringIO()
    try:
        module.OUT = out / original.name
        with redirect_stdout(stream):
            rc = module.main(**kwargs)
    finally:
        module.OUT = original
    line = stream.getvalue().strip().splitlines()[-1]
    require(rc == 0 and all(word in line for word in expected), f"{module.__name__} 回归失败 {line}")
    print(module.__name__, "agent" if kwargs else "", line)


def check_v2(out: Path, traces: Path | None) -> None:
    verify()
    cli = [sys.executable, "-B", str(ROOT / "scripts" / "eval_evidence_v2.py")]
    for split in ("dev", "holdout"):
        dest = out / split
        args = ["--split", split, "--out", str(dest)]
        if split == "holdout":
            args.extend(["--lock", str(out / "dev/protocol.json")])
        if traces:
            args.extend(["--replay", str(traces / split)])
        subprocess.run(cli + args, stdout=subprocess.DEVNULL, check=True)
        summary = json.loads((dest / "summary.json").read_bytes())
        rows = summary["results"]
        expected = {"title": 10, "bm25": 22 if split == "dev" else 20}
        if traces:
            original = json.loads((traces / split / "summary.json").read_bytes())
            require(original["results"] == rows, "回放结果与记录不符")
            expected["bge"] = 20
        require(len(rows) == 3 * len(expected) and {r["policy"] for r in rows} == set(expected),
                "策略或轮数不完整")
        for row in rows:
            scores = row["overall"]
            require(scores["n"] == scores["audited"] == 24 and scores["fallback"] == 0
                    and scores["correct"] == expected[row["policy"]], f"{split} 结果变化 {scores}")
        mode = "历史轨迹回放" if traces else "本地规则实算"
        print(f"V2 {split} {mode}，三轮综合正确数", expected)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--traces", type=Path, help="含 dev 和 holdout 的三轮完整轨迹根目录")
    args = parser.parse_args()
    check_demo()
    with TemporaryDirectory(prefix="spendguard-") as directory:
        out = Path(directory)
        check_suite(eval_w3, out, ("exact 150/150", "fp 0/45"))
        check_suite(eval_w3, out, ("exact 150/150", "fp 0/45"), use_agent=True)
        check_suite(eval_real, out, ("exact 45/45", "fp 0/3", "evidence 12/12"))
        check_suite(eval_authenticity, out, ("recall 28/28", "clean 28/28"))
        check_v2(out, args.traces)
        original = eval_hard_evidence.OUT_DIR
        try:
            eval_hard_evidence.OUT_DIR = out
            with redirect_stdout(StringIO()):
                rc = eval_hard_evidence.main(["--policy", "rule", "--runs", "3"])
        finally:
            eval_hard_evidence.OUT_DIR = original
        legacy = json.loads((out / "hard_evidence_rule.json").read_bytes())
        require(rc == 0 and len(legacy["per_run"]) == 3 and all(
            r["cases"] == 36 and r["exact_all"] == 15 / 36 for r in legacy["per_run"]
        ), "旧集基线变化")
        print("旧取证集规则三轮均命中 15/36。离线验收通过。")


if __name__ == "__main__":
    main()
