"""取证 V2 的三种单引用策略。只接收去除标签的请求视图。"""
from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns
from typing import Protocol

from .contracts import Route, route_for

MODEL = "Xenova/bge-reranker-base"
REVISION = "280bcc27a84e0b898c251e06fddb25171bd9b101"
ASSETS = {
    "model_int8.onnx": "2059d8ef0b6e935b4845e11b38c9af9e9e2e7b91f69fc99efe03254e0a7da8d3",
    "tokenizer.json": "48564c5c7d3fa64d85d95e65414a542385f88b0f128fd8d4163fd7a57f2be05c",
}
POLICIES = ("title", "bm25", "bge")
# 问题扩展只按业务类型配置，正文检索与模型使用相同查询。
TERMS = {
    "payment": "尾款 余款 末期款 最后一期 剩余 结清 到期 验收合格后 支付条件",
    "invoice": "税率 适用税率 增值税率 百分之 计征 税率栏",
    "delivery": "实收 数量 交付量 台数 件数 清点 签收 点收 短少 到货数量",
    "acceptance": "到货 初验 开箱 入库 到场 交接 验收记录 初次验收 签署 验收凭证",
}
THRESHOLDS = {"title": 0.0, "bm25": 6.0, "bge": 0.5}


class Reranker(Protocol):
    def score(self, query: str, documents: list[str]) -> tuple[list[float], int]: ...


class LocalBGE:
    """固定权重、分词器和 CPU 线程数。只在显式启用模型时加载。"""

    def __init__(self, directory: Path):
        for name, expected in ASSETS.items():
            with (directory / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"{name} 摘要不匹配")
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id("<pad>"), pad_token="<pad>")
        self.tokenizer.enable_truncation(max_length=512)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.session = ort.InferenceSession(str(directory / "model_int8.onnx"), options,
                                            providers=["CPUExecutionProvider"])

    def score(self, query: str, documents: list[str]) -> tuple[list[float], int]:
        batch = self.tokenizer.encode_batch([(query, text) for text in documents])
        arrays = {
            "input_ids": self.np.asarray([x.ids for x in batch], dtype=self.np.int64),
            "attention_mask": self.np.asarray([x.attention_mask for x in batch], dtype=self.np.int64),
        }
        logits = self.session.run(["logits"], arrays)[0]
        return logits.reshape(-1).tolist(), int(arrays["attention_mask"].sum())


def bigrams(text: str) -> list[str]:
    parts = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())
    return [part[i:i+2] for part in parts for i in range(len(part) - 1)]


def bm25(query: str, documents: list[str]) -> list[float]:
    """按当前合同的全部候选计算文档频率，同分遵循输入顺序。"""
    docs = [Counter(bigrams(text)) for text in documents]
    n = len(docs)
    avg = sum(doc.total() for doc in docs) / n or 1
    frequencies = Counter(term for doc in docs for term in doc)
    weights = {term: math.log(1 + (n - frequencies[term] + 0.5) / (frequencies[term] + 0.5))
               for term in sorted(set(bigrams(query)))}
    return [sum(w * doc[t] * 2.2 / (doc[t] + 1.2 * (0.25 + 0.75 * doc.total() / avg))
                for t, w in weights.items() if doc[t]) for doc in docs]


@dataclass(frozen=True)
class Decision:
    policy: str
    path: str
    outcome: str
    cited: str | None
    scores: tuple[float, ...] = ()
    error: str | None = None
    tokens: int = 0
    latency_us: int = 0


def inputs(payload: dict) -> tuple[str, list[str]]:
    query = payload["question"] + " " + TERMS[payload["required_kind"]]
    return query, [c["title"] + "。 " + c["text"] for c in payload["clauses"]]


def select_one(options: list[dict], kind: str, scores: list | tuple, threshold: float) -> str | None:
    if len(scores) != len(options) or not all(math.isfinite(s) for s in scores):
        raise ValueError("无效候选分数")
    eligible = [i for i, c in enumerate(options) if c["kind"] == kind and scores[i] >= threshold]
    return options[max(eligible, key=lambda i: scores[i])]["clause_no"] if eligible else None


def choose(policy: str, payload: dict, model: Reranker | None = None) -> Decision:
    if policy not in POLICIES:
        raise ValueError(policy)
    start = perf_counter_ns()
    if route_for([payload["finding"]["code"]]) != Route.AUDIT:
        return Decision(policy, "route", "skipped", None)
    kind = payload["required_kind"]
    options = payload["clauses"]
    if not options or len({c["clause_no"] for c in options}) != len(options):
        raise ValueError("候选为空或编号重复")
    path, error, tokens = policy, None, 0
    if policy == "title":
        scores = [sum(term in c["title"] for term in TERMS[kind].split()) for c in options]
    else:
        query, documents = inputs(payload)
        if policy == "bge":
            try:
                if model is None:
                    raise RuntimeError("未加载重排模型")
                scores, tokens = model.score(query, documents)
                if len(scores) != len(options) or not all(math.isfinite(s) for s in scores):
                    raise ValueError("无效模型输出")
            except Exception as exc:
                # 不把异常原文、环境路径或密钥写入可分享的轨迹。
                path, error = "fallback_bm25", type(exc).__name__
                scores = bm25(query, documents)
        else:
            scores = bm25(query, documents)
    threshold = THRESHOLDS["bm25" if error else policy]
    cited = select_one(options, kind, scores, threshold)
    return Decision(policy, path, "cite" if cited else "abstain", cited,
                    tuple(scores), error, tokens, (perf_counter_ns() - start) // 1000)
