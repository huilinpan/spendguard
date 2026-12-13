"""V2 取证评分。只评测固定的合成输入，标注在推理后关联。"""
from __future__ import annotations

from dataclasses import asdict, replace
from math import ceil
from typing import Iterable

from ..agents.evidence_rank import Decision, Reranker, choose, select_one
from .evidence_checks import digest
from .evidence_v2 import Answer, Request


def trace(key: tuple[str, str], request: Request, policy: str, model: Reranker | None) -> dict:
    payload = request.payload(titles_only=policy == "title")
    decision = choose(policy, payload, model)
    result = asdict(decision)
    scores = list(result.pop("scores"))
    return {
        "schema": "spendguard.evidence.v1", "source": key[0], "code": key[1],
        "input_sha256": digest(payload), "input": payload,
        "model_response": {"logits": scores} if decision.path == "bge" else None,
        "rule_scores": None if decision.path == "bge" else scores,
        "decision": result,
    }


def replay(event: dict, request: Request) -> Decision:
    """只读回放。模型成功时注入已记录的 logits，失败时重走正文回退。"""
    stored = event["decision"]
    policy = stored["policy"]
    payload = request.payload(titles_only=policy == "title")
    if event["schema"] != "spendguard.evidence.v1" or event["input"] != payload or (
        digest(payload) != event["input_sha256"]
    ):
        raise ValueError("回放输入不匹配")

    class Recorded:
        def score(self, query, documents):
            return event["model_response"]["logits"], stored["tokens"]

    model = Recorded() if event["model_response"] is not None else None
    actual = choose(policy, payload, model)
    if actual.path == "fallback_bm25":
        if not stored["error"] or model is not None:
            raise ValueError("模型故障记录不完整")
        actual = replace(actual, error=stored["error"], tokens=stored["tokens"])
    expected = {**stored, "latency_us": actual.latency_us}
    response = asdict(actual)
    scores = list(response.pop("scores"))
    if response != expected or (actual.path != "bge" and event["rule_scores"] != scores):
        raise ValueError("回放决策不匹配")
    return replace(actual, latency_us=stored["latency_us"])


def grade(d: Decision, a: Answer) -> dict:
    if d.outcome not in {"cite", "abstain", "skipped"} or (d.outcome == "cite") != bool(d.cited):
        raise ValueError("引用与状态不一致")
    audited = d.outcome != "skipped"
    hit = bool(d.cited) and d.cited in a.acceptable
    abstained = d.outcome == "abstain"
    # 调用失败、跳过和空输出均不能充当正确弃答。
    rejected = not a.acceptable and abstained and not d.error
    return {
        "audited": audited, "skipped": not audited, "answerable": bool(a.acceptable),
        "hit": hit, "correct": hit or rejected, "abstain": abstained,
        "correct_abstain": rejected, "unsupported": bool(d.cited) and not hit,
        "missing": not a.acceptable, "missing_cited": not a.acceptable and bool(d.cited),
        "model_success": d.path == "bge", "fallback": d.path == "fallback_bm25",
        "direct": d.path in ("title", "bm25"), "tokens": d.tokens,
    }


def metrics(rows: list[tuple[Decision, Answer]]) -> dict:
    if not rows:
        raise ValueError("空评测")
    flags = [grade(d, a) for d, a in rows]
    totals = {name: sum(r[name] for r in flags) for name in flags[0]}
    times = sorted(d.latency_us for d, _ in rows if d.outcome != "skipped")

    def rate(num, denom):
        return round(num / denom, 6) if denom else None

    def percentile(p):
        return times[ceil(len(times) * p) - 1] if times else None

    return {
        "n": len(rows), **totals,
        "hit_all": rate(totals["hit"], len(rows)),
        "hit_audited": rate(totals["hit"], totals["audited"]),
        "hit_answerable": rate(totals["hit"], totals["answerable"]),
        "missing_citation_rate": rate(totals["missing_cited"], totals["missing"]),
        "accuracy": rate(totals["correct"], len(rows)),
        "p50_us": percentile(0.5), "p95_us": percentile(0.95),
        "external_api_cost_cny": "0.00",
    }


def summarize(events: Iterable[dict], tasks: dict, labels: dict) -> dict:
    results = {}
    for event in events:
        key = event["source"], event["code"]
        if key not in tasks or key in results:
            raise ValueError("未知或重复样本")
        results[key] = replay(event, tasks[key]), labels[key]
    if set(results) != set(tasks) or set(results) != set(labels):
        raise ValueError("缺失样本或标注")
    if len({d.policy for d, _ in results.values()}) != 1:
        raise ValueError("策略混用")
    by_source = {s: metrics([row for (src, _), row in results.items() if src == s])
                 for s in sorted({k[0] for k in tasks})}
    return {"overall": metrics(list(results.values())), "by_source": by_source}


def sweep(events: list[dict], labels: dict, thresholds: list[float]) -> list[dict]:
    """只在开发集使用。重用一次推理分数，按相同候选和预算扫描拒答阈值。"""
    rows = []
    for threshold in thresholds:
        correct = unsupported = 0
        for event in events:
            if event["decision"]["error"] or event["decision"]["outcome"] == "skipped":
                raise ValueError("不得用失败或跳过样本校准")
            payload = event["input"]
            scores = (event["model_response"] or {}).get("logits", event["rule_scores"])
            ref = select_one(payload["clauses"], payload["required_kind"], scores, threshold)
            valid = labels[event["source"], event["code"]].acceptable
            correct += ref in valid if ref else not valid
            unsupported += bool(ref) and ref not in valid
        rows.append({"threshold": threshold, "correct": correct, "unsupported": unsupported})
    return rows
