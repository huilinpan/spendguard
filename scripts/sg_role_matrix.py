"""Isolated two-company HTTP matrix or interactive loopback fixture for manual UI checks."""
import argparse
import os
from pathlib import Path
import secrets
import sys
import time
from unittest.mock import patch

from sg_cluster import isolated
from sg_inventory import ROOT, new_run, save

sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    folder = new_run("roles")
    print(folder.relative_to(ROOT).as_posix(), flush=True)
    with isolated(args.pg_bin) as env, patch.dict(os.environ, env, clear=True):
        from test_role_matrix import Database, _start_server, run_matrix, seed, team
        db = Database(env["SG_TEST_DATABASE_URL"], signup=secrets.token_hex(24), company_pages=0, guest_pages=0)
        try:
            if not args.browser:
                save(folder / "http.json", run_matrix(db))
                return
            teams = {tag: seed(db, tag, browser=True)[0] for tag in "ab"}
            server, thread, base = _start_server(db)
            try:
                print(base + "/enterprise", flush=True)
                for _ in range(1500):
                    if (folder / "done").is_file():
                        break
                    for tag, users in teams.items():
                        flag = folder / ("revoke-" + tag)
                        if flag.is_file() and not flag.with_suffix(".done").exists():
                            team.change(users[0], team.Change(
                                actor=users[1].actor, role="operator", version=1, active=False))
                            flag.with_suffix(".done").touch()
                    time.sleep(1)
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                save(folder / "ui-audit.json", {
                    tag: [{k: event[k] for k in ("operation", "role", "status")}
                          for event in team.recent(users[0])["events"]] for tag, users in teams.items()})
        finally:
            db.close()


if __name__ == "__main__":
    main()
