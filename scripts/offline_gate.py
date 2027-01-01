"""Run the same local, synthetic release checks on a workstation or CI."""
import argparse
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
import re
import subprocess
import sys

from sg_cluster import isolated
from sg_inventory import ROOT, changes, collect, files, new_run, offline_env, pdf_availability, save

FAST = ["tests/test_" + name + ".py" for name in (
    "offline_release", "service_contract", "enterprise_transaction", "intake", "scope_access", "supplier_finance", "jobs", "role_matrix", "team_access", "workspace", "payment_approvals", "takeover_finance", "web",
    "p0_accounting", "p0_assistant", "p0_fulfillment", "p1_accounting", "p1_governance", "p1_treasury",
    "p2_hardening", "de_workbench", "fg_workbench", "hi_workbench", "j_workbench", "k_contract_review", "l_studio", "m_copilot", "n_inspection", "o_workflow", "p_delivery", "sg60_budget_conversion", "sg69_management_statements", "sg75_verifiable_qa_workpaper",
    "sg76_v53_ablation", "sg78_capacity_optimization", "sg79_runtime_recovery_retention",
    "sg80_offline_exchange", "sg81_joint_delivery")]
SUITES = {
    "verify": ["scripts/verify_delivery.py"],
    "redteam": ["scripts/redteam_probe.py", "--strict"],
    "holdout": ["-m", "spendguard.cases.contract_holdout"],
    "collab": ["-m", "spendguard.cases.collab_ablation"],
}


def discover(root, required):
    found = sorted(f.relative_to(root).as_posix()
                   for f in (root / "tests").glob("showcase_*.cjs") if f.is_file() and not f.is_symlink())
    missing = sorted(set(required) - set(found))
    if not found or missing:
        raise RuntimeError("showcase missing " + ", ".join(missing))
    return found


def check_data(root, expected):
    names = [p.relative_to(root).as_posix() for p in (root / "data").rglob("*") if p.is_file()]
    delta = changes(files(root, names), expected)
    if not expected or delta:
        raise RuntimeError(f"frozen data changed ({len(delta)})")


def checked(log, cmd, env=None):
    label = ["python" if v == sys.executable else v for v in cmd]
    entry = {"command": label, "exit": None}
    log.append(entry)
    result = subprocess.run(cmd, cwd=ROOT, env=env or offline_env(), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    entry["exit"] = result.returncode
    if result.returncode:
        raise RuntimeError(f"command #{len(log)} exited {result.returncode}")
    return result.stdout


def validate_tests(ids, outcomes, pdf_present):
    expected_skips = {k for k in ids if k.startswith("tests/test_parse_real.py::") and not pdf_present}
    if not ids or set(ids) != set(outcomes) or any(
            v != ("skipped" if k in expected_skips else "passed") for k, v in outcomes.items()):
        raise RuntimeError("pytest IDs, failures or skips differ")


def metric(name, text):
    if name == "verify":
        ratios = re.findall(r"\b\d+/\d+\b", text)
        if ratios != ["150/150", "0/45", "150/150", "0/45", "45/45", "0/3", "12/12",
                      "28/28", "28/28", "15/36"] or "离线验收通过" not in text:
            raise RuntimeError("verify metrics changed")
        pairs = re.findall(r"'title': (\d+), 'bm25': (\d+)", text)
        if pairs != [("10", "22"), ("10", "20")]:
            raise RuntimeError("verify retrieval changed")
        return dict(w3=150, agent=150, real=45, evidence=12, recall=28, clean=28,
                    legacy=15, dev_title=10, dev_bm25=22, holdout_title=10, holdout_bm25=20)
    if name == "redteam":
        if not re.search(r"已拦住）：6 条", text) or not re.search(r"待修）：0 条", text):
            raise RuntimeError("strict redteam changed")
        return {"blocked": 6, "missed": 0}
    data = json.loads(text)
    if name == "collab":
        if not data["consistent"] or data["result"]["forbidden_underlying_calls"]:
            raise RuntimeError("collab inconsistent")
        data = data["result"]
        detail = data["collab_suite"]
        expected = (6, 2, 1, 1)
    else:
        detail = data["holdout"]["independent_source_reviewer"]
        expected = (24, 4, 2, 2)
        if detail["system_failures"]:
            raise RuntimeError("holdout system failures")
    actual = (detail["total_cases" if name == "collab" else "total_reports"],
              detail["added_catches"], detail["false_escalations"], detail["missed_anomalies"])
    if (actual != expected or data["decision"] != "keep_rule_baseline" or
            data["real_model_calls"] or Decimal(data["real_cost_cny"]) != 0):
        raise RuntimeError(name + " metrics changed")
    return dict(zip(("total", "added", "false_escalations", "missed"), actual))


def spread(rounds):
    if not rounds or any(r != rounds[0] for r in rounds):
        raise RuntimeError("evaluation drift")
    return {k: max(r[k] for r in rounds) - min(r[k] for r in rounds) for k in rounds[0]}


def execute(args, folder, report):
    checks = json.loads((ROOT / "scripts/sg_checks.json").read_text(encoding="utf-8"))
    log = report["commands"]
    check_data(ROOT, checks["frozen"])
    report["frozen"] = len(checks["frozen"])
    report["node"] = discover(ROOT, checks["required"])
    targets = FAST if args.mode == "fast" else []
    ids = collect(*targets, runner=lambda *cmd: checked(log, list(cmd)))
    report["collected"] = len(ids)
    report["pdf"] = pdf_availability(ROOT.parent / "contractguard/data/pdf_contracts")
    results = (folder / "pytest.json").relative_to(ROOT).as_posix()
    with isolated(args.pg_bin) as env:
        checked(log, [sys.executable, "scripts/sg_pytest.py", results, *targets], env)
    outcomes = json.loads((ROOT / results).read_text(encoding="utf-8"))
    report["pytest"] = dict(Counter(outcomes.values()))
    validate_tests(ids, outcomes, report["pdf"]["fujian_frame_goods.pdf"])
    for suite in report["node"]:
        checked(log, ["node", suite])
    if args.mode != "fast":
        report["evaluation"] = {}
        for name, argv in SUITES.items():
            section = report["evaluation"][name] = {"rounds": []}
            for _ in range(3 if args.mode == "release" else 1):
                section["rounds"].append(metric(name, checked(log, [sys.executable, *argv])))
            section["spread"] = spread(section["rounds"])
    check_data(ROOT, checks["frozen"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("fast", "ci", "release"), default="ci")
    parser.add_argument("--pg-bin", type=Path, required=True)
    args = parser.parse_args()
    folder = new_run(args.mode)
    report = {"mode": args.mode, "commands": [], "status": "failed"}
    print(folder.relative_to(ROOT).as_posix(), flush=True)
    try:
        execute(args, folder, report)
        report["status"] = "passed"
    except (OSError, subprocess.CalledProcessError) as exc:
        report.update(status="environment_incomplete", reason=type(exc).__name__)
        if isinstance(exc, subprocess.CalledProcessError):
            report["exit"] = exc.returncode
    except (ValueError, KeyError, RuntimeError) as exc:
        report["reason"] = str(exc) if type(exc) is RuntimeError else type(exc).__name__
    finally:
        save(folder / "report.json", report)
    print(report["status"], report.get("pytest"), report.get("reason", ""))
    return int(report["status"] != "passed")


if __name__ == "__main__":
    sys.exit(main())
