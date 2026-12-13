"""V2 数据冻结、真实规则输入、泄漏和反例测试。"""
import hashlib
import json
import shutil
from collections import Counter

import pytest

from spendguard.cases.evidence_checks import inspect_splits, verify
from spendguard.cases.evidence_v2 import DATA, QUESTIONS, answers, requests, scenario, sources
from spendguard.contracts import History
from spendguard.match.engine import evaluate


def test_snapshot_and_legacy_capture():
    assert hashlib.sha256((DATA / "manifest.json").read_bytes()).hexdigest() == (
        "91a442efca8fd691a784394ffd85f1b74ead5d513d26e0bf9480d3ec13d5e136"
    )
    report = verify()
    assert report["legacy"]["group_sizes"] == [3] * 12
    assert report["legacy"]["additional_findings_by_target"] == {
        "qty_mismatch + payment_term_violation": 9,
        "tax_rate_mismatch + payment_term_violation": 9,
    }
    assert report["splits"]["unique_bodies"] == 144


@pytest.mark.parametrize("split", ["dev", "holdout"])
def test_single_issue_per_transaction(split):
    for src in sources(split):
        for code in QUESTIONS:
            ds = scenario(src, code)
            verdict = evaluate(ds, History())
            assert [f.code for f in verdict.findings] == [code]
            assert not verdict.can_pay
            assert ds.contract.clauses == src.clauses
            assert ds.contract.title == src.name


@pytest.mark.parametrize("split", ["dev", "holdout"])
def test_request_exposes_no_labels_or_engine_citations(split):
    for row in requests(split).values():
        full, brief = row.payload(), row.payload(titles_only=True)
        assert set(full) == {"finding", "question", "required_kind", "clauses"}
        assert set(full["finding"]) == {"code", "severity", "field_path"}
        assert full["question"] == QUESTIONS[row.finding.code]
        assert all(set(c) == {"kind", "title", "page", "text", "clause_no"} for c in full["clauses"])
        for c in full["clauses"]:
            del c["text"]
        assert full == brief


def test_default_dev_does_not_require_holdout_or_gold(tmp_path):
    (tmp_path / "dev").mkdir()
    shutil.copyfile(DATA / "dev/contracts.json", tmp_path / "dev/contracts.json")
    assert len(requests(root=tmp_path)) == 24


def test_no_titles_or_clause_bodies_reused_across_splits():
    def view(split):
        return {(r.finding.code, tuple(sorted(c.title for c in r.clauses))) for r in requests(split).values()}
    assert view("dev").isdisjoint(view("holdout"))
    for code in QUESTIONS:
        counts = Counter(len(a.acceptable) for s in ("dev", "holdout") for a in answers(s) if a.code == code)
        assert counts == {0: 3, 1: 6, 2: 3}


@pytest.fixture
def copied(tmp_path):
    return shutil.copytree(DATA, tmp_path / "copy")


def rewrite(path, rows):
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf8")


@pytest.mark.parametrize("field", ["source", "name", "body", "titles"])
def test_cross_split_reuse_rejected_even_after_renumbering(copied, field):
    path = copied / "holdout/contracts.json"
    rows = json.loads(path.read_text(encoding="utf8"))
    dev = sources("dev")[0]
    if field == "body":
        rows[0]["clauses"][0]["text"] = "（99） " + dev.clauses[0].text
    elif field == "titles":
        rows[0]["clauses"] = [
            {**c.model_dump(mode="json"), "text": old["text"]}
            for c, old in zip(reversed(dev.clauses), rows[0]["clauses"], strict=True)
        ]
    else:
        rows[0][field] = getattr(dev, field)
    rewrite(path, rows)
    with pytest.raises(ValueError, match="重复"):
        inspect_splits(copied)


@pytest.mark.parametrize("problem", ["unknown", "wrong_kind", "duplicate", "missing", "repeated_key"])
def test_bad_labels_rejected(copied, problem):
    path = copied / "dev/answers.json"
    rows = json.loads(path.read_text(encoding="utf8"))
    if problem == "unknown":
        rows[0]["acceptable"] = ["99.99"]
    elif problem == "wrong_kind":
        rows[0]["acceptable"] = ["3.1"]
    elif problem == "duplicate":
        rows[0]["acceptable"] = ["2.1", "2.1"]
    elif problem == "missing":
        rows.pop()
    else:
        rows.append(rows[0])
    rewrite(path, rows)
    with pytest.raises(ValueError, match="引用|标注"):
        inspect_splits(copied)


def test_changed_rationale_alone_breaks_freeze(copied):
    path = copied / "dev/answers.json"
    rows = json.loads(path.read_text(encoding="utf8"))
    rows[0]["rationale"] = "改动说明"
    rewrite(path, rows)
    with pytest.raises(ValueError, match="冻结清单"):
        verify(copied)
