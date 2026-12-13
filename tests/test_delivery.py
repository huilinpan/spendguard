"""验证公开演示命令可以离线复现，并且不会改写仓库中的评测文件。"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_script(name, *args, cwd):
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", str(ROOT / "scripts" / name), *args],
                            cwd=cwd, capture_output=True, encoding="utf8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_installment_demo_matches_captured_cases(tmp_path):
    rows = json.loads(run_script("demo_installment.py", "--json", cwd=tmp_path))
    snapshot = json.loads((ROOT / "docs" / "分期额度复现.json").read_bytes())
    assert rows == snapshot["current"]
    keys = ("status", "contract", "as_of", "due", "committed", "requested")
    for old, new in zip(snapshot["2db4919"], rows, strict=True):
        assert all(old[key] == new[key] for key in keys)
        assert old["codes"] == ["normal"]
    assert [r["can_pay"] for r in rows] == [False, False, True, True, False]


def test_offline_delivery_does_not_overwrite_reports(tmp_path):
    def fingerprints():
        paths = [ROOT / name for name in (
            "docs/W3-基线.md", "docs/W4-半真实Holdout.md", "docs/W5-真实性套件.md",
            "data/eval/hard_evidence_rule.json",
        )]
        return [hashlib.sha256(p.read_bytes()).digest() for p in paths]
    before = fingerprints()
    output = run_script("verify_delivery.py", cwd=tmp_path)
    assert "离线验收通过" in output and "V2 holdout 本地规则实算" in output
    assert before == fingerprints()
