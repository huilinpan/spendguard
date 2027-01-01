"""Browser acceptance with disposable records, no company access."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from interview import serve_test
from sg_inventory import new_run, offline_env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", required=True,type=Path)
    parser.add_argument("--copilot",action="store_true")
    parser.add_argument("--rehearsal",action="store_true")
    parser.add_argument("--trace",action="store_true")
    parser.add_argument("--payment",action="store_true")
    parser.add_argument("--dialogue",action="store_true")
    parser.add_argument("--trend",action="store_true")
    parser.add_argument("--shell",action="store_true")
    parser.add_argument("--prep",action="store_true")
    parser.add_argument("--workflow",action="store_true")
    parser.add_argument("--inspection",action="store_true")
    args = parser.parse_args()
    folder = new_run("browser-q7" if args.rehearsal else "browser-q6" if args.trace else "browser-q5" if args.payment else "browser-q3" if args.dialogue else "browser-q2" if args.trend else "browser-q1" if args.shell else "browser-p" if args.prep else "browser-o" if args.workflow else "browser-n" if args.inspection else "browser-m" if args.copilot else "browser-l")
    print(folder.name,flush=True)
    with patch.dict(os.environ,offline_env(),clear=True):
        with TemporaryDirectory(dir=folder,ignore_cleanup_errors=True) as tmp:
            if args.trace:
                import sys
                sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"tests"))
                from test_q6_trace import two_sheet_sample
                (Path(tmp)/"sheets.xlsx").write_bytes(two_sheet_sample())
            with serve_test(Path(tmp)/"ephemeral.sqlite") as base:
                subprocess.run(["node","scripts/sg_de_browser.cjs",str(args.browser),str(folder),str(Path(tmp)/"edge")],
                    input=json.dumps(dict(phase="rehearsal" if args.rehearsal else "trace" if args.trace else "payment" if args.payment else "dialogue" if args.dialogue else "trend" if args.trend else "shell" if args.shell else "prep" if args.prep else "workflow" if args.workflow else "inspection" if args.inspection else "copilot" if args.copilot else "studio",base=base))+"\n",encoding="utf8",check=True)


if __name__=="__main__":
    main()
