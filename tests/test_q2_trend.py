"""Q2: reconcile the chart to settled documents, not to the chart's own totals."""
from decimal import Decimal

import pytest

from test_l_studio import ROOT, base, boot, client, payment, send
from spendguard.app import studio_data


@pytest.fixture(scope="module")
def documents():
    return studio_data.build([])


@pytest.mark.parametrize("dept", ("", *studio_data.DEPTS))
def test_monthly_comparison(client, documents, dept):
    response = client.get(ROOT, params={"dept": dept})
    assert response.status_code == 200
    snap = response.json()
    assert snap["dept"] == dept
    assert [m["month"] for m in snap["months"]] == [f"{i:02}" for i in range(1, 13)]
    for m in snap["months"]:
        def settled(kind, status):
            return [r for r in documents[kind] if r.status == status
                    and r.day[5:7] == m["month"] and (not dept or r.dept == dept)]
        receipts = settled("receivables", "已收")
        payments = settled("payments", "已付")
        income = sum((row.amount for row in receipts), Decimal(0))
        cost = sum((row.amount for row in payments), Decimal(0))
        assert m["income"] == f"{income:.2f}" and m["cost"] == f"{cost:.2f}"
        params = dict(revision=snap["revision"], dept=dept, month=m["month"], kind="flows")
        for query, count, total in [
            ("", len(receipts) + len(payments), income-cost),
            ("客户回款", len(receipts), income), ("采购支出", len(payments), -cost),
        ]:
            result = client.get(ROOT+"/rows", params=params | {"query": query})
            assert result.status_code == 200
            body = result.json()
            assert body["count"] == count and body["total"] == f"{total:.2f}"
            assert len(body["rows"]) == min(count, 25)
            for row in body["rows"]:
                assert row["day"][5:7] == m["month"] and (not dept or row["dept"] == dept)
                assert not query or row["status"] == query


def test_fresh_revision_preserves_cent_and_excludes_pending(client):
    old = boot(client)
    params = dict(kind="flows", month="12", revision=old["revision"])
    send(client, "save", payment(old["revision"], first="20000.01"))
    assert client.get(ROOT+"/rows", params=params).status_code == 409
    new = boot(client)
    assert old["months"][:-1] == new["months"][:-1]
    assert new["months"][-1]["cost"] == "240000.01"
    current = client.get(ROOT+"/rows", params=params | {"revision": new["revision"]}).json()
    assert current["count"] == 202 and current["total"] == "747540.36"


def test_filtered_flow_pages(client):
    snapshot = boot(client)
    params = dict(kind="flows", month="11", query="采购支出", revision=snapshot["revision"])
    seen = set()
    signed = Decimal(0)
    for page in range(1, 12):
        data = client.get(ROOT+"/rows", params=params | {"page": page}).json()
        assert data["page"] == page and data["count"] == 264
        assert data["total"] == "-950501.88"
        for row in data["rows"]:
            assert row["ref"] not in seen and row["status"] == "采购支出"
            seen.add(row["ref"])
            signed += Decimal(row["amount"])
    assert len(seen) == 264 and signed == Decimal("-950501.88")
