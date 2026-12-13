"""策略预算、模型故障、离线回放、评分分母与实验隔离。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from spendguard.agents.evidence_rank import Decision, choose, select_one
from spendguard.cases.evidence_eval import grade, metrics, replay, summarize, trace
from spendguard.cases.evidence_v2 import Answer, requests

ROOT = Path(__file__).resolve().parents[1]
KEY, QUESTION = next(iter(requests().items()))
VALID = Answer(source=KEY[0], code=KEY[1], acceptable=("4.2", "4.3"), rationale="测试多答案")
MISSING = Answer(source=KEY[0], code=KEY[1], acceptable=(), rationale="测试缺证")


class LocalStub:
    def __init__(self, mode="ok"):
        self.mode = mode

    def score(self, query, documents):
        assert len(documents) == 12
        assert QUESTION.question in query
        assert documents == [c.title + "。 " + c.text for c in QUESTION.clauses]
        if self.mode == "timeout":
            raise TimeoutError("不得外传的异常文本")
        if self.mode == "empty":
            return [], 0
        if self.mode == "nan":
            return [float("nan")] * 12, 0
        return [3.0 if "七成" in doc else -1.0 for doc in documents], 128


@pytest.mark.parametrize("policy", ["title", "bm25", "bge"])
def test_strategy_inputs_and_replay(policy):
    event = trace(KEY, QUESTION, policy, LocalStub())
    encoded = json.dumps(event, allow_nan=False)
    assert "acceptable" not in encoded and "rationale" not in encoded
    assert len(event["input"]["clauses"]) == 12
    assert all(("text" in item) == (policy != "title") for item in event["input"]["clauses"])
    result = replay(json.loads(encoded), QUESTION)
    assert result.path == policy and result.outcome == "cite"
    assert result.cited == ("4.1" if policy == "title" else "4.2")
    assert result.tokens == (128 if policy == "bge" else 0)
    assert (event["model_response"] is not None) == (policy == "bge")


@pytest.mark.parametrize("mode", ["timeout", "empty", "nan"])
def test_failed_inference_is_explicit_and_replayable(mode):
    event = trace(KEY, QUESTION, "bge", LocalStub(mode))
    assert "不得外传" not in json.dumps(event, ensure_ascii=False, allow_nan=False)
    assert event["model_response"] is None
    result = replay(event, QUESTION)
    assert result.path == "fallback_bm25" and result.error
    assert result.cited == choose("bm25", QUESTION.payload()).cited
    score = grade(result, VALID)
    assert score["fallback"] and not score["direct"] and not score["model_success"]


def test_fallback_and_skip_do_not_get_free_credit_for_missing():
    d = Decision("bge", "fallback_bm25", "abstain", None, error="TimeoutError")
    assert not grade(d, MISSING)["correct"]
    payload = QUESTION.payload()
    payload["finding"]["code"] = "duplicate_payment"
    skipped = choose("bge", payload, LocalStub())
    assert skipped.outcome == "skipped" and not grade(skipped, MISSING)["correct"]
    totals = metrics([(skipped, MISSING)])
    assert totals["hit_audited"] is None and totals["p95_us"] is None


def test_metrics_distinguish_citation_from_correct_abstention():
    def ref(no):
        return Decision("title", "title", "cite", no, latency_us=30)
    abstain = Decision("bm25", "bm25", "abstain", None, latency_us=60)
    skipped = Decision("title", "route", "skipped", None)
    result = metrics([(ref("4.3"), VALID), (ref("4.1"), VALID), (ref("4.2"), MISSING),
                      (abstain, MISSING), (skipped, VALID)])
    assert result["hit"] == 1 and result["correct"] == 2 and result["correct_abstain"] == 1
    assert result["hit_all"] == 0.2 and result["hit_audited"] == 0.25
    assert result["missing_citation_rate"] == 0.5 and result["unsupported"] == 2
    assert result["p95_us"] == 60 and result["external_api_cost_cny"] == "0.00"


def test_same_kind_and_single_citation_budget():
    options = QUESTION.payload()["clauses"]
    scores = [100 if c["kind"] != "payment" else 2 for c in options]
    assert select_one(options, "payment", scores, 2) == "4.1"
    assert select_one(options, "payment", scores, 3) is None
    with pytest.raises(ValueError):
        grade(Decision("title", "title", "cite", None), VALID)


@pytest.mark.parametrize("field", ["input", "output", "score"])
def test_tampered_replay_rejected(field):
    event = trace(KEY, QUESTION, "bge", LocalStub())
    if field == "input":
        event["input"]["question"] = "changed"
    elif field == "output":
        event["decision"]["cited"] = "9.9"
    else:
        event["model_response"]["logits"] = [-1.0] * 12
    with pytest.raises(ValueError, match="回放"):
        replay(event, QUESTION)


def test_dropped_or_duplicated_samples_cannot_change_denominators():
    event = trace(KEY, QUESTION, "title", None)
    for batch in ([], [event, event]):
        with pytest.raises(ValueError):
            summarize(batch, {KEY: QUESTION}, {KEY: VALID})


def test_holdout_requires_unchanged_protocol(tmp_path):
    cli = [sys.executable, str(ROOT / "scripts/eval_evidence_v2.py"),
           "--split", "holdout", "--out", str(tmp_path / "eval")]
    lock = tmp_path / "bad.json"
    lock.write_text("{}", encoding="utf8")
    for args in ([], ["--lock", str(lock)]):
        run = subprocess.run(cli + args, capture_output=True)
        assert run.returncode == 2
        assert not (tmp_path / "eval").exists()
