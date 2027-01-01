"""Verify the guide's spoken claims with the local service and its actual samples."""
import base64
from decimal import Decimal

import pytest

from test_p_delivery import ROOT, base, boot, client, launcher, payment, send
from test_k_contract_review import API, _Client, file
from test_m_copilot import answer, facts, proof
from test_n_inspection import SAMPLE, inspect_book, post


def workbook(client):
    return dict(kind="xlsx", revision=client.snap["revision"],
                content=base64.b64encode(SAMPLE.read_bytes()).decode())


def test_initial_december_outflow(client):
    initial = boot(client)
    december = initial["months"][-1]
    assert december["month"] == "12" and december["cost"] == "220000.00"
    payments = client.get(ROOT+"/rows", dict(kind="flows", month="12", revision=initial["revision"],
                                             query="采购支出")).json()
    assert payments["count"] == 30
    assert Decimal(payments["total"]) == -Decimal(december["cost"])
    assert boot(client) == initial


def test_claims_link_to_the_followup_scope(client):
    client.snap = boot(client)
    first = answer(client, "最近三个月有哪些疑似拆单？")
    second = answer(client, "那技术研发部呢？", first["run"])
    assert second["followup"] and first["scope"] != second["scope"]
    for result, count in [(first, 10), (second, 2)]:
        assert facts(result)["risks"] == str(count)
        records = proof(client, result, "risks")
        assert records["count"] == len(records["rows"]) == count
        assert all(row["status"] == "疑似拆单" for row in records["rows"])
        if result is second:
            assert all(row["dept"] == "技术研发" for row in records["rows"])
    assert boot(client) == client.snap


@pytest.mark.parametrize("question,expected", [
    ("验收后多久付尾款？", "3.2 剩余 40% 尾款在验收合格后 30 日内支付。"),
    ("保险费是多少？", None),
])
def test_read_actual_contract_example(client, question, expected):
    script = client.get("/contract-review.js").text
    content = script.split("const example=`", 1)[1].split("`", 1)[0]
    code, result = _Client(client.base).req("POST", API+"/ask", dict(source=file(value=content), question=question))
    assert code == 200
    if expected:
        assert expected in content and result["citations"][0]["quote"] == expected
        assert "30 日内" in result["summary"]
    else:
        assert result["status"] == "insufficient" and not result["citations"]


def test_sheet_does_not_change_assistant_or_independent_trial(client):
    client.snap = boot(client)
    before = answer(client, "最近三个月有哪些疑似拆单？")
    packet = workbook(client)
    sample = inspect_book(client, packet)
    assert sample["size"] == 9 and sample["summary"]["unique"] == 8
    sources = {hit["key"]: hit["sources"] for hit in sample["findings"]}
    assert sources["split"] == [2, 3, 4] and sources["replay"] == [4, 5]
    edited = inspect_book(client, packet | {"edits": [dict(row=8, field="amount", value="4000.00")]})
    assert len(sample["findings"]) == 5 and len(edited["findings"]) == 4
    trial = send(client, "preview", payment(client.snap["revision"], third="11999.99"))
    assert not trial["hits"] and trial["total"] == "49999.99"
    after = answer(client, "最近三个月有哪些疑似拆单？")
    assert facts(before) == facts(after) and facts(after)["risks"] == "10"
    assert proof(client, before, "risks")["rows"] == proof(client, after, "risks")["rows"]
    assert boot(client) == client.snap


@pytest.mark.parametrize("amount", ["11999.999", "11999.990", "12,000.00", "-0.01"])
def test_trial_error_retry_never_adds_a_payment(client, amount):
    initial = boot(client)
    body = payment(initial["revision"], third="12000.00")
    check = send(client, "preview", body)
    assert check["hits"] == ["split"] and check["total"] == check["line"] == "50000.00"
    send(client, "preview", body | {"third": amount}, 400)
    fixed = send(client, "preview", body | {"third": "11999.99"})
    assert fixed["kind"] == "clear" and fixed["total"] == "49999.99"
    assert fixed["refs"] == check["refs"] and boot(client) == initial
    assert not client.get(ROOT+"/flows").json()["cases"]


def test_end_session_replay_requires_new_context(client):
    client.snap = boot(client)
    packet = workbook(client)
    token = post(client, packet)["ticket"]
    result = answer(client, "最近三个月有哪些疑似拆单？")
    assert proof(client, result, "risks")["count"] == 10
    send(client, "delivery/end", dict(revision=client.snap["revision"], confirm=True))
    assert boot(client) == client.snap
    assert not client.get(ROOT+"/activity").json()["items"]
    post(client, packet | {"ticket": token}, 409)
    assert inspect_book(client, packet)["summary"]["unique"] == 8
    assert facts(answer(client, "最近三个月有哪些疑似拆单？")) == facts(result)
    assert boot(client) == client.snap
