"""Offline source, frozen fixture and pytest inventory. Only digests leave the workspace."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PDFS = ("fujian_frame_goods.pdf", "shaanxi_lease_scan.pdf", "fujian_lab.pdf")
TOP = {"tests/fixtures/split_payment.csv", "启动SpendGuard.cmd", "AGENTS.md", "BACKLOG.md", "README.md", "ROADMAP.md", "requirements.txt",
       "pyproject.toml", "render.yaml", ".gitattributes", ".gitignore"}
EXTENSIONS = {
    "src": {".py", ".json"}, "tests": {".py", ".cjs", ".json", ".jsonl"},
    "scripts": {".py", ".json", ".cjs"}, "app/static": {".js", ".html", ".css", ".json", ".svg", ".xlsx"},
    "data/eval": {".json", ".jsonl"}, "data/evidence_v2": {".json", ".jsonl"},
    "docs": {".json", ".md", ".svg", ".png"}, "examples/documents": {".txt"},
    ".github/workflows": {".yml", ".yaml"},
}


def offline_env():
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("PG", "SG_", "OPENAI_", "DEEPSEEK_", "ZHIPU_", "GLM_", "LLM_"))
           and not k.upper().endswith(("DATABASE_URL", "TOKEN", "API_KEY", "PASSWORD", "SECRET", "PROXY"))
           and k.upper() not in {"RENDER", "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "NODE_OPTIONS"}}
    env.update(PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    return env


def output(*cmd):
    return subprocess.check_output(cmd, cwd=ROOT, env=offline_env(), encoding="utf-8",
                                   stderr=subprocess.DEVNULL).strip()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def files(root, names):
    result = {}
    for name in sorted(set(names)):
        rel = Path(name)
        if rel.is_absolute() or ".." in rel.parts or any(
                p.lower() in {"__pycache__", "uploads", "private", "secrets", "build", ".venv", "cache"}
                for p in rel.parts):
            continue
        if name not in TOP and not any(name.startswith(d + "/") and rel.suffix in suffixes
                                       for d, suffixes in EXTENSIONS.items()):
            continue
        if name != "app/static/tokens.css" and re.search(r"(^|[./_-])(credentials?|secrets?|passwords?|tokens?|\.env)([./_-]|$)", name, re.I):
            continue
        path = root / rel
        if path.is_file() and path.resolve() == path.absolute():
            result[name] = digest(path.read_bytes())
    return result


def pdf_availability(directory):
    return {name: (directory / name).is_file() for name in PDFS}


def safe_id(nodeid):
    base, sep, params = nodeid.partition("[")
    return base.replace("\\", "/") + ("[" + digest(params.encode())[:20] + "]" if sep else "")


def collect(*selection, runner=None):
    text = (runner or output)(sys.executable, "-m", "pytest", "-o", "addopts=", "--collect-only", "-q", *selection)
    nodes = [safe_id(line) for line in text.splitlines() if line.startswith("tests/") and "::" in line]
    if not nodes or len(nodes) != len(set(nodes)) or not re.search(
            rf"^{len(nodes)} tests? collected\b", text, re.M):
        raise RuntimeError("pytest collection empty, ambiguous or incomplete")
    return sorted(nodes)


def changes(a, b):
    return sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))


def compare(a, b):
    return {"changed": changes(a["files"], b["files"]),
            "added": sorted(set(b["tests"]) - set(a["tests"])),
            "removed": sorted(set(a["tests"]) - set(b["tests"]))}


def version(exe):
    try:
        return re.search(r"\d+(?:\.\d+)+", output(str(exe), "--version"))[0]
    except (OSError, TypeError, subprocess.CalledProcessError):
        return "unavailable"


def snapshot(pg_bin=None):
    tracked = set(output("git", "ls-files", "-z").rstrip("\0").split("\0"))
    untracked = set(output("git", "ls-files", "-z", "--others", "--exclude-standard").rstrip("\0").split("\0"))
    hashes = files(ROOT, tracked | untracked)
    dirty = set(output("git", "diff", "HEAD", "--name-only", "-z").rstrip("\0").split("\0"))
    tests = collect()
    stable = {"files": hashes, "tests": tests}
    return {
        **stable, "sha256": digest(json.dumps(stable, sort_keys=True).encode()),
        "head": output("git", "rev-parse", "HEAD"),
        "modified": sorted(dirty & hashes.keys()), "untracked": sorted(untracked & hashes.keys()),
        "deleted": sorted(n for n in dirty if n and not (ROOT / n).exists() and
                          (n in TOP or any(n.startswith(d + "/") and Path(n).suffix in suffixes
                                           for d, suffixes in EXTENSIONS.items()))),
        "frozen": {k: v for k, v in hashes.items() if k.startswith("data/")},
        "dependencies": {k: hashes[k] for k in ("requirements.txt", "pyproject.toml")},
        "environment": {"os": platform.system(), "release": platform.release(),
                        "python": platform.python_version(), "node": version("node"),
                        "postgres": version(pg_bin / "postgres" if pg_bin else "postgres"),
                        "utc": datetime.now(timezone.utc).isoformat(),
                        "pdf_available": pdf_availability(ROOT.parent / "contractguard/data/pdf_contracts")},
    }


def new_run(label):
    root = ROOT / "build" / "offline"
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=root, prefix=label + "-"))


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path)
    parser.add_argument("--compare", type=Path, help="Prior inventory.json, read only")
    args = parser.parse_args()
    folder = new_run("inventory")
    result = snapshot(args.pg_bin)
    save(folder / "inventory.json", result)
    print(folder.relative_to(ROOT).as_posix(), result["sha256"], len(result["tests"]))
    if args.compare:
        diff = compare(json.loads(args.compare.read_text(encoding="utf-8-sig")), result)
        save(folder / "diff.json", diff)
        if any(diff.values()):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
