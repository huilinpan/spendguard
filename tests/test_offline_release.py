"""Control cases for the independent release tools. No live services."""
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import sg_inventory as inventory


def test_inventory_finds_changed_source_and_synthetic_sample(tmp_path):
    source = tmp_path / "src/demo.py"
    sample = tmp_path / "tests/sample.json"
    source.parent.mkdir()
    sample.parent.mkdir()
    source.write_text("x=0")
    sample.write_text("{}")
    paths = ["src/demo.py", "tests/sample.json", "build/results.py", ".env",
             "tests/secret.env", ".venv/demo.py", "src/private.pem", "scripts/uploads/original.pdf"]
    old = inventory.files(tmp_path, paths)
    assert set(old) == set(paths[:2])
    for f in (source, sample):
        initial = f.read_bytes()
        f.write_bytes(initial + b"\n")
        assert inventory.changes(old, inventory.files(tmp_path, paths)) == [f.relative_to(tmp_path).as_posix()]
        f.write_bytes(initial)
    assert inventory.changes(old, inventory.files(tmp_path, paths)) == []
    sample.unlink()
    assert inventory.changes(old, inventory.files(tmp_path, paths)) == ["tests/sample.json"]


def test_equal_counts_cannot_hide_changed_test_ids():
    result = inventory.compare({"files": {}, "tests": ["a", "b"]}, {"files": {}, "tests": ["b", "c"]})
    assert result["removed"] == ["a"]
    assert result["added"] == ["c"]
    assert "private" not in inventory.safe_id("tests/demo.py::test_x[private]")


def test_partial_pdf_visibility(tmp_path):
    assert len(inventory.pdf_availability(tmp_path)) == 3
    (tmp_path / "shaanxi_lease_scan.pdf").touch()
    items = inventory.pdf_availability(tmp_path)
    assert [k for k, v in items.items() if v] == ["shaanxi_lease_scan.pdf"]
    assert not items["fujian_frame_goods.pdf"]


def test_missing_frontend_check_and_frozen_drift(tmp_path):
    import offline_gate as gate

    (tmp_path / "tests").mkdir()
    with pytest.raises(RuntimeError, match="showcase"):
        gate.discover(tmp_path, ["tests/showcase_missing.cjs"])
    path = tmp_path / "tests/showcase_demo.cjs"
    path.touch()
    with pytest.raises(RuntimeError, match="missing"):
        gate.discover(tmp_path, ["tests/showcase_missing.cjs"])
    with pytest.raises(RuntimeError, match="frozen"):
        gate.check_data(tmp_path, {"data/eval/demo.json": "old"})


def test_subprocess_failure_is_audited(tmp_path):
    import offline_gate as gate

    log = []
    with pytest.raises(RuntimeError):
        gate.checked(log, [sys.executable, "-c", "raise SystemExit(17)"])
    assert log[-1]["exit"] == 17


def test_empty_collection_fails(monkeypatch):
    monkeypatch.setattr(inventory, "output", lambda *a: "no tests collected")
    with pytest.raises(RuntimeError, match="collection"):
        inventory.collect()


def test_pg_unavailable_and_external_credentials_blocked(tmp_path, monkeypatch):
    import sg_cluster

    for var in ("SG_TEST_DATABASE_URL", "PGSERVICE", "DATABASE_URL", "OPENAI_API_KEY"):
        monkeypatch.setenv(var, "forbidden")
        assert var not in inventory.offline_env()
    with pytest.raises(FileNotFoundError):
        with sg_cluster.isolated(tmp_path):
            pytest.fail("must not use an existing cluster")


def test_inconsistent_eval_and_unexpected_skip_fail():
    import offline_gate as gate

    with pytest.raises(RuntimeError, match="drift"):
        gate.spread([{"passed": 6}, {"passed": 5}])
    with pytest.raises(RuntimeError, match="pytest"):
        gate.validate_tests(["test_a"], {"test_a": "skipped"}, False)
    with pytest.raises(RuntimeError, match="pytest"):
        gate.validate_tests(["test_a"], {"test_b": "passed"}, False)
    with pytest.raises(RuntimeError, match="verify"):
        gate.metric("verify", "离线验收通过")


def test_recovery_quarantine_is_idempotent_and_retains_usage():
    from sg_restore_coverage import TRANSIENT, quarantine
    from spendguard.app.workspace import Database

    db = Database()
    try:
        with db.transaction() as q:
            q("INSERT INTO sg_accounts VALUES ('a','a','demo','demo','demo')")
            q("INSERT INTO sg_logins VALUES ('t','a',1)")
            q("INSERT INTO sg_team_invites VALUES ('x','a','a',1,'b','operator',1)")
            q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,state,created,expires) "
              "VALUES ('j','a','x','demo','invoice','queued',1,2)")
            q("INSERT INTO sg_usage VALUES ('a','2026-04-01',1)")
        for _ in range(2):
            quarantine(db)
            with db.transaction() as q:
                for name in TRANSIENT:
                    assert q(f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0
                assert q("SELECT pages FROM sg_usage").fetchone() == (1,)
    finally:
        db.close()


def test_new_showcase_is_discovered(tmp_path):
    import offline_gate as gate

    (tmp_path / "tests").mkdir()
    names = ["tests/showcase_a.cjs", "tests/showcase_b.cjs"]
    for name in names:
        (tmp_path / name).touch()
    assert gate.discover(tmp_path, names[:1]) == names
