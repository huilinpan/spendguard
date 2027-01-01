"""Record only sanitized pytest identifiers and outcomes for offline_gate."""
from pathlib import Path
import sys

import pytest

from sg_inventory import ROOT, safe_id, save

sys.path.insert(0, str(ROOT))


class Outcomes:
    def __init__(self):
        self.results = {}

    def pytest_runtest_logreport(self, report):
        key = safe_id(report.nodeid)
        if report.when == "call" or not report.passed:
            self.results[key] = report.outcome


if __name__ == "__main__":
    plugin = Outcomes()
    rc = pytest.main(["-o", "addopts=", "-q", "-rs", "--tb=short", *sys.argv[2:]], plugins=[plugin])
    save(Path(sys.argv[1]), plugin.results)
    sys.exit(rc)
