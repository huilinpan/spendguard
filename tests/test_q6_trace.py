"""Q6: verify actual row identities, snapshot timing and corrections via loopback HTTP."""
import base64
from decimal import Decimal
import io
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from test_n_inspection import (
    BASE, SAMPLE, boot, c, change, inspect_book, package, post, site, upload,
)


def two_sheet_sample():
    """Put the same synthetic rows on two tabs, to detect a tab mix-up even with identical data."""
    data = package(SimpleNamespace(snap={"revision": 1}), "multiple")
    buf = io.BytesIO()
    with ZipFile(io.BytesIO(base64.b64decode(data["content"]))) as src, ZipFile(buf, "w", compression=8) as dst:
        for name in src.namelist():
            value = src.read("xl/worksheets/sheet2.xml" if name == "xl/worksheets/sheet1.xml" else name)
            dst.writestr(name, value)
    return buf.getvalue()


def sample(c, **extra):
    return upload(c, kind="xlsx", content=base64.b64encode(SAMPLE.read_bytes()).decode(), **extra)


def amend(value):
    return [dict(row=8, field="amount", value=value)]


def findings(result):
    return {(f["row"], f["key"]): f for f in result["findings"]}


@pytest.mark.parametrize("value,expected,pending", [
    ("4000.01", 5, "23000.01"),
    ("4,000.00", 4, "23000.00"),
    ("3999.99", 4, "22999.99"),
    ("4000.02", 5, "23000.02"),
])
def test_sample_before_and_after(c, value, expected, pending):
    packet = sample(c)
    prior = inspect_book(c, packet)
    revised = inspect_book(c, packet | {"edits": amend(value)})
    assert prior["mapping"] == revised["mapping"] and prior["sheet"] == revised["sheet"]
    assert prior["digest"] == revised["digest"]
    assert len(findings(prior)) == 5 and len(findings(revised)) == expected
    assert revised["summary"]["pending"] == pending
    assert revised["summary"]["unique"] == 8 and revised["size"] == 9
    assert revised["rows"][6]["original"] == {"amount": "4000.01"}
    assert revised["rows"][6]["amount"] == value.replace(",", "")
    assert prior["rows"][6]["amount"] == "4000.01"
    assert findings(prior)[8, "excess"]["sources"] == [7, 8]
    assert ((8, "excess") in findings(revised)) == (expected == 5)
    for key in [(4, "split"), (5, "replay"), (6, "large"), (10, "duplicate")]:
        assert findings(prior)[key] == findings(revised)[key]
    assert inspect_book(c, packet) == prior


def test_evidence_excludes_snapshot_but_not_other_contract(c):
    result = inspect_book(c, sample(c))
    split = findings(result)[4, "split"]
    assert split["sources"] == [2, 3, 4]
    rows = {row["row"]: row for row in result["rows"]}
    sources = [rows[n] for n in split["sources"]]
    assert len({r["contract"] for r in sources}) == 3
    assert [r["status"] for r in sources] == ["已付", "在途", "待审"]
    assert sum(Decimal(r["amount"]) for r in sources) == Decimal("53000.00")
    assert "53000.00" in split["detail"]
    assert findings(result)[5, "replay"]["sources"] == [4, 5]
    assert rows[5]["counted"] == 4 and rows[4]["ref"] == rows[5]["ref"]
    assert rows[9]["counted"] == 9 and rows[10]["counted"] == 10


def test_evidence_respects_review_day_not_later_paid_snapshot(c):
    rows = [BASE[0], BASE[1], change(BASE[2], day="2026-12-29"),
            change(BASE[1], day="2026-12-31", status="已付")]
    result = inspect_book(c, upload(c, rows))
    assert result["rows"][1]["counted"] == 5
    assert findings(result)[4, "split"]["sources"] == [2, 3, 4]
    assert "在途 18000.00" in findings(result)[4, "split"]["detail"]
    assert not any(hit["key"] == "replay" for hit in result["findings"])


@pytest.mark.parametrize("value", ["4,000.001", "4000.001", "4000.000", "4e3", "-4000", "4,00.00"])
def test_invalid_correction_cannot_run_or_poison_retry(c, value):
    body = sample(c)
    old = post(c, body)
    bad = body | dict(edits=amend(value))
    problem = post(c, bad)
    assert not problem["ticket"] and "findings" not in problem
    assert [(e["row"], e["field"]) for e in problem["errors"]] == [(8, "amount")]
    post(c, bad | dict(ticket=old["ticket"]), 409)
    fixed = inspect_book(c, body | dict(edits=amend("4000.00")))
    assert (8, "excess") not in findings(fixed) and (4, "split") in findings(fixed)


def test_identical_tabs_require_separate_confirmation(c):
    packet = upload(c, kind="xlsx", content=base64.b64encode(two_sheet_sample()).decode())
    one, two = post(c, packet)["sheets"]
    body = packet | dict(sheet=one, edits=amend("4000.00"))
    token = post(c, body)["ticket"]
    post(c, body | dict(ticket=token, sheet=two), 409)
    first = inspect_book(c, body)
    second = inspect_book(c, packet | dict(sheet=two))
    assert first["digest"] == second["digest"]
    assert first["sheet"] != second["sheet"]
    assert len(first["findings"]) == 4 and len(second["findings"]) == 5
    assert not second["rows"][6]["original"]


@pytest.mark.parametrize("offset", [11, 12, 24])
def test_multiple_result_pages_preserve_physical_rows(c, offset):
    rows = [change(BASE[0], party=f"独立供应商{i}", ref=f"Q{i}", contract=f"Q{i}",
                   invoice=f"F{i}", amount="50000") for i in range(offset)]
    result = inspect_book(c, upload(c, rows + BASE + [BASE[-1]]))
    assert len(result["findings"]) == offset + 2
    assert findings(result)[offset+4, "split"]["sources"] == [offset+2, offset+3, offset+4]
    assert findings(result)[offset+5, "replay"]["sources"] == [offset+4, offset+5]
    assert boot(c) == c.snap
