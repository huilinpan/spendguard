"""只读核验：分组独立性、标签约束与送给策略的实际输入。"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from itertools import product
from pathlib import Path
from types import SimpleNamespace

from ..agents.auditor import ModelAuditor
from .evidence_v2 import DATA, answers, requests, sources


def digest(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def normalized(text: str) -> str:
    """不把改金额、编号、标点和空白当作新增语料。"""
    return re.sub(r"[\W_\d]+", "", unicodedata.normalize("NFKC", text).casefold())


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _grams(text: str) -> set[str]:
    return {text[i:i+3] for i in range(len(text) - 2)}


def inspect_splits(root: Path = DATA) -> dict:
    report = {}
    seen_ids, seen_names, seen_bodies, seen_titles = set(), set(), set(), set()
    seen_inputs = {"titles": set(), "full": set()}
    corpora = {}
    for split in ("dev", "holdout"):
        contracts = sources(split, root)
        _require(len(contracts) == 6, f"{split} 合同数错误")
        corpora[split] = []
        for src in contracts:
            _require(src.source not in seen_ids, "重复来源编号")
            seen_ids.add(src.source)
            name = normalized(src.name)
            _require(bool(name) and name not in seen_names, "重复合同名称")
            seen_names.add(name)
            _require(len(src.clauses) == len({c.clause_no for c in src.clauses}) == 12,
                     f"{src.source} 候选数或编号错误")
            titles = tuple(sorted((c.kind.value, normalized(c.title)) for c in src.clauses))
            _require(titles not in seen_titles, "标题模板重复")
            seen_titles.add(titles)
            for clause in src.clauses:
                body = normalized(clause.text)
                _require(len(body) >= 5 and body not in seen_bodies, "正文重复或过短")
                _require(bool(clause.page and clause.title.strip()), "缺少标题或来源页")
                seen_bodies.add(body)
                corpora[split].append(_grams(body))

        tasks = requests(split, root)
        labels = answers(split, root)
        keys = {(a.source, a.code) for a in labels}
        _require(keys == set(tasks) and len(labels) == len(keys), f"{split} 标注缺失、重复或多余")
        counts, tied = Counter(), 0
        for a in labels:
            row = tasks[a.source, a.code]
            candidates = [c for c in row.clauses if c.kind.value == row.required_kind]
            _require(len(candidates) == 3, "每题须有三个同类候选")
            _require(len(set(a.acceptable)) == len(a.acceptable), "可选引用重复")
            _require(set(a.acceptable) <= {c.clause_no for c in candidates}, "引用越界或类型不符")
            counts[len(a.acceptable)] += 1
            tied += len({c.title for c in candidates}) == 1
        _require(counts == {0: 6, 1: 12, 2: 6}, f"{split} 标注分布错误")
        _require(tied == 16, f"{split} 同标题题数错误")
        views = {}
        for mode in ("titles", "full"):
            hashes = sorted(digest(q.payload(titles_only=mode == "titles")) for q in tasks.values())
            _require(len(hashes) == len(set(hashes)) == 24, f"{split} 策略输入重复")
            _require(seen_inputs[mode].isdisjoint(hashes), "跨集策略输入重复")
            seen_inputs[mode].update(hashes)
            views[mode] = digest(hashes)
        report[split] = {
            "sources": len(contracts), "questions": len(tasks), "same_title": tied,
            "no_answer": counts[0], "single": counts[1], "alternatives": counts[2],
            "inputs_sha256": views,
            "files_sha256": {
                name: hashlib.sha256((root / split / name).read_bytes()).hexdigest()
                for name in ("contracts.json", "answers.json")
            },
        }

    # 最大相似度供人工复核，不能据此宣称语义独立。
    report["max_cross_split_trigram_jaccard"] = round(max(
        len(a & b) / len(a | b) for a, b in product(corpora["dev"], corpora["holdout"])
    ), 4)
    report["unique_bodies"] = len(seen_bodies)
    return report


class _Capture:
    """在模型接口处截取实际请求。固定应答只用于收集输入，不用于打分。"""

    def __init__(self):
        self.messages = []

    def complete(self, messages):
        self.messages.append(messages)
        first = json.loads(messages[-1]["content"])["clauses"][0]["clause_no"]
        return SimpleNamespace(text=json.dumps({"cited": [first]}))


def legacy_audit() -> dict:
    old = DATA.parent / "eval" / "hard_cases.jsonl"
    rows = [json.loads(line) for line in old.read_text(encoding="utf8").splitlines() if line.strip()]
    capture = _Capture()
    auditor = ModelAuditor(capture)
    groups = Counter()
    extra = Counter()
    for row in rows:
        capture.messages.clear()
        auditor.audit(row["case_id"])
        _require(len(capture.messages) == 1, "旧版请求未被正确采集")
        messages = capture.messages[0]
        groups[digest(messages)] += 1
        payload = json.loads(messages[-1]["content"])
        codes = {item["code"] for item in payload["findings"]}
        _require(set(row["codes"]) <= codes, "旧版目标异常未触发")
        for other in codes - set(row["codes"]):
            extra[f"{row['codes'][0]} + {other}"] += 1
    return {
        "sha256": hashlib.sha256(old.read_bytes()).hexdigest(),
        "requests": len(rows), "unique_inputs": len(groups),
        "group_sizes": sorted(groups.values()), "additional_findings_by_target": dict(extra),
    }


def verify(root: Path = DATA) -> dict:
    expected = json.loads((root / "manifest.json").read_text(encoding="utf8"))
    actual = inspect_splits(root)
    _require(actual == expected["splits"], "新集文件或策略输入与冻结清单不一致")
    old = legacy_audit()
    _require(old == expected["legacy"], "旧集摘要、重复分布或异常组合变化")
    return {"legacy": old, "splits": actual}
