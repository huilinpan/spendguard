"""Exercise the legacy SG-82..89 reader or the new interview page with an actual local Chromium and synthetic files."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sg_inventory import ROOT, new_run, offline_env

sys.path[:0] = [str(ROOT / name) for name in ("src","tests")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", required=True, type=Path)
    parser.add_argument("--reader", action="store_true")
    args = parser.parse_args()
    folder = new_run("browser-q4" if args.reader else "browser-k")
    print(folder.relative_to(ROOT).as_posix(), flush=True)
    with patch.dict(os.environ, offline_env(), clear=True):
        if args.reader:
            from interview import serve_test
            with TemporaryDirectory(dir=folder, ignore_cleanup_errors=True) as tmp:
                with serve_test(Path(tmp) / "reader.sqlite") as base:
                    subprocess.run(["node", "scripts/sg_de_browser.cjs", str(args.browser), str(folder), str(Path(tmp) / "edge")],
                                   input=json.dumps(dict(phase="reader", base=base))+"\n", encoding="utf8", check=True)
            return
        from test_p2_assistant import _start_server
        from spendguard.app.workspace import Database
        db = Database()
        server, thread, base = _start_server(db)
        try:
            with TemporaryDirectory(dir=folder,prefix="edge-",ignore_cleanup_errors=True) as profile:
                subprocess.run(["node","scripts/sg_de_browser.cjs",str(args.browser),str(folder),profile],
                    input=json.dumps(dict(phase="contract",base=base))+"\n",encoding="utf8",check=True)
        finally:
            server.should_exit = True
            thread.join(10)
            db.close()


if __name__ == "__main__":
    main()
