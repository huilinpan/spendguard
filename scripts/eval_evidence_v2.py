"""开发集、锁定协议后的留出集和离线轨迹回放。"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.agents import evidence_rank as rank  # noqa: E402
from spendguard.cases import evidence_eval as bench  # noqa: E402
from spendguard.cases import evidence_v2 as data  # noqa: E402
from spendguard.cases.evidence_checks import digest  # noqa: E402


def protocol() -> dict:
    files = [Path(__file__), Path(rank.__file__), Path(bench.__file__), Path(data.__file__),
             data.DATA / "manifest.json"]
    return {
        "files": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
        "model": rank.MODEL, "revision": rank.REVISION, "assets": rank.ASSETS,
        "thresholds": rank.THRESHOLDS, "budget": 1, "candidates": 12,
    }


def check_split(split: str, tasks: dict) -> None:
    manifest = json.loads((data.DATA / "manifest.json").read_text(encoding="utf8"))["splits"][split]
    for file, expected in manifest["files_sha256"].items():
        if hashlib.sha256((data.DATA / split / file).read_bytes()).hexdigest() != expected:
            raise ValueError(f"冻结数据变化 {file}")
    for view in ("titles", "full"):
        hashes = sorted(digest(q.payload(titles_only=view == "titles")) for q in tasks.values())
        if digest(hashes) != manifest["inputs_sha256"][view]:
            raise ValueError(f"取证输入变化 {view}")


def save(path: Path, obj: object) -> None:
    with path.open("x", encoding="utf8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("dev", "holdout"), default="dev")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True, help="新目录，禁止覆盖旧实验")
    parser.add_argument("--lock", type=Path, help="留出集必须传开发集生成的 protocol.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--model-dir", type=Path)
    mode.add_argument("--replay", type=Path, help="包含 protocol.json 和轨迹的实验目录")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("runs 至少为 1")
    lock = protocol()
    if args.split == "holdout" and not args.lock:
        parser.error("留出集需要 --lock 指定开发集协议")
    for file in (args.lock, args.replay / "protocol.json" if args.replay else None):
        if file and json.loads(file.read_text(encoding="utf8")) != lock:
            parser.error("代码、模型或数据与冻结协议不一致")
    tasks = data.requests(args.split)
    check_split(args.split, tasks)
    policies = rank.POLICIES if args.model_dir or args.replay else rank.POLICIES[:2]
    model = None
    meta = {"python": platform.python_version(), "platform": platform.system()}
    if args.model_dir:
        start = perf_counter()
        model = rank.LocalBGE(args.model_dir)
        meta["load_ms"] = round((perf_counter() - start) * 1000, 2)
        for lib in ("onnxruntime", "tokenizers", "numpy"):
            meta[lib] = sys.modules[lib].__version__
    if args.replay:
        original = json.loads((args.replay / "summary.json").read_text(encoding="utf8"))
        if args.split != original["split"]:
            parser.error("回放分组不符")
        policies = tuple(original["policies"])
        if policies not in (rank.POLICIES, rank.POLICIES[:2]):
            parser.error("未知策略组合")
        meta["timing"] = "recorded"
    args.out.mkdir(exist_ok=False, parents=True)
    save(args.out / "protocol.json", lock)
    summary = {"split": args.split, "runs": args.runs, "protocol": digest(lock),
               "runtime": meta, "policies": list(policies), "results": [], "sweep": {}}
    for run in range(1, args.runs + 1):
        for policy in policies:
            filename = f"{policy}-{run}.json"
            if args.replay:
                events = json.loads((args.replay / filename).read_text(encoding="utf8"))
            else:
                events = [bench.trace(key, q, policy, model) for key, q in tasks.items()]
            if any(e["decision"]["policy"] != policy for e in events):
                raise ValueError("轨迹与策略不符")
            labels = {(a.source, a.code): a for a in data.answers(args.split)}
            report = bench.summarize(events, tasks, labels)
            totals = report["overall"]
            if not args.replay:
                save(args.out / filename, events)
            if args.split == "dev" and run == 1 and policy != "title" and not totals["fallback"]:
                grid = [3, 4, 5, 6, 7, 8] if policy == "bm25" else [0, 0.5, 1, 1.5, 2]
                summary["sweep"][policy] = bench.sweep(events, labels, grid)
            summary["results"].append({"run": run, "policy": policy, **report})
            print(run, policy, json.dumps(totals, ensure_ascii=False), flush=True)
    save(args.out / "summary.json", summary)


if __name__ == "__main__":
    main()
