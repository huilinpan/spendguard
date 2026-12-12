"""Auditor：判定 + 取证。

判定部分**不由模型做**（金额、数量由规则引擎判定，这是红线）；
模型能做的是**取证选择**：看到引擎发现了什么类型的问题，自己决定去合同里查哪条条款。

这条设计让"模型介入"和"数字不可被模型改"同时成立。

取证任务的形式：
- `list_clauses(case_id)` 只返回条款号 / 类型 / 标题，**不给正文**；
- `fetch_clause(case_id, clause_no)` 才给正文和页码；
- Auditor 必须自己完成"问题类型 → 条款类型 → 具体条款"的映射。

gold 是「必须引用的条款类型集合」，由异常矩阵推导（见 `contracts.required_clause_kinds_from_codes`）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from ..app import api
from .contracts import (
    AuditReport,
    HIGH_RISK_CODES,
    required_clause_kinds_from_codes,
    summarize_findings,
)


@dataclass(frozen=True)
class ClauseOption:
    """列条款时给 Auditor 看的信息——刻意不含正文，逼它自己去查。"""

    clause_no: str
    kind: str
    title: str
    page: int | None


def list_clauses(case_id: str) -> tuple[ClauseOption, ...]:
    ds, _ = api.load_documents(case_id)
    return tuple(
        ClauseOption(
            clause_no=c.clause_no,
            kind=c.kind.value,
            title=c.title,
            page=c.page,
        )
        for c in ds.contract.clauses
    )


def fetch_clause(case_id: str, clause_no: str) -> dict[str, Any] | None:
    """取条款正文；不存在返回 None（调用方据此记"无效引用"）。"""
    ds, _ = api.load_documents(case_id)
    for c in ds.contract.clauses:
        if c.clause_no == clause_no:
            return {
                "clause_no": c.clause_no,
                "title": c.title,
                "text": c.text,
                "page": c.page,
                "kind": c.kind.value,
            }
    return None


def evidence_targets(case_id: str) -> tuple[str, ...]:
    """该用例"可被满足"的条款类型：既有问题要求，合同里又真的存在这类条款。

    为什么要交集：W3 的合同只有 payment / acceptance 两类条款，
    而 delivery / invoice 类异常在合同里找不到对应条款——这不是 agent 的错，
    评测时不能把它算进分母（否则会误判成"取证失败"）。
    """
    case = api.get_case(case_id)
    codes = [f["code"] for f in case["findings"] if f["code"] != "normal"]
    required = required_clause_kinds_from_codes(codes)
    available = {o.kind for o in list_clauses(case_id)}
    return tuple(k for k in required if k in available)


def missing_kinds(case_id: str) -> tuple[str, ...]:
    """要求了、但合同里没有对应条款的类型——单独统计，不算失败。"""
    case = api.get_case(case_id)
    codes = [f["code"] for f in case["findings"] if f["code"] != "normal"]
    required = required_clause_kinds_from_codes(codes)
    available = {o.kind for o in list_clauses(case_id)}
    return tuple(k for k in required if k not in available)

class AuditorPolicy(Protocol):
    name: str

    def audit(self, case_id: str) -> AuditReport: ...


def _base_report(case_id: str) -> tuple[AuditReport, tuple[str, ...]]:
    """公共部分：拿引擎结论 + 找出需要哪些条款类型。"""
    case = api.get_case(case_id)
    codes = [f["code"] for f in case["findings"] if f["code"] != "normal"]
    report = AuditReport(
        case_id=case_id,
        can_pay=case["can_pay"],
        disposition=case["disposition"],
        findings=summarize_findings([_as_finding(f) for f in case["findings"]]),
    )
    return report, required_clause_kinds_from_codes(codes)


def _as_finding(raw: dict[str, Any]):
    """把 api 返回的 dict 包成有 code/severity/field_path 的轻量对象，供 summarize_findings 用。"""
    from types import SimpleNamespace

    return SimpleNamespace(code=raw["code"], severity=raw["severity"], field_path=raw["field"])


@dataclass(frozen=True)
class RuleAuditor:
    """基线：用异常矩阵里的 `clause_kind` 映射，直接选每条类型下的第一个条款。"""

    name: str = "rule"

    def audit(self, case_id: str) -> AuditReport:
        report, kinds = _base_report(case_id)
        options = list_clauses(case_id)
        cited: list[str] = []
        for kind in kinds:
            for option in options:
                if option.kind == kind:
                    cited.append(option.clause_no)
                    break
        invalid = tuple(no for no in cited if fetch_clause(case_id, no) is None)
        return report.model_copy(
            update={
                "cited_clauses": tuple(cited),
                "invalid_citations": invalid,
                "steps_used": 1 + len(kinds) + 1,  # 审核 + 按类型查 + 复核
            }
        )


AUDITOR_GUIDE = """\
你是审核助手的取证环节。判定已由规则引擎完成，你**不能改结论**，只负责决定引用哪些合同条款。

给你的信息：
- findings：引擎发现的问题（code / 严重度 / 字段）
- clauses：合同里的条款清单（只有条款号、类型、标题，没有正文）

要求：
1. 每个"阻断级"问题，找到能支撑它的条款类型：
   delivery（交付/时间）、acceptance（验收）、payment（付款）、invoice（发票/税率）；
2. 只允许从 clauses 里选条款号，不要编造；
3. 同一个条款类型选一条即可（选最相关的）。

只输出 JSON：{"cited": ["3.2", "5.1"], "reason": "..."}
"""


@dataclass
class ModelAuditor:
    """模型选条款；解析失败、选到不存在的条款、或一条都没选，都回退到规则。"""

    model: Any
    fallback: AuditorPolicy = RuleAuditor()
    name: str = "model"

    def audit(self, case_id: str) -> AuditReport:
        report, kinds = _base_report(case_id)
        options = list_clauses(case_id)
        payload = {
            "findings": [f.model_dump() for f in report.findings],
            "clauses": [{"clause_no": o.clause_no, "kind": o.kind, "title": o.title} for o in options],
            "required_kinds": list(kinds),
        }
        try:
            reply = self.model.complete(
                [
                    {"role": "system", "content": AUDITOR_GUIDE},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
                ]
            )
            data = _extract_json(getattr(reply, "text", "") or "")
            cited = [str(x).strip() for x in data.get("cited", []) if str(x).strip()]
            known = {o.clause_no for o in options}
            invalid = tuple(no for no in cited if no not in known)
            valid = tuple(no for no in cited if no in known)
            if not valid:
                raise ValueError("没有可用条款")
            return report.model_copy(
                update={
                    "cited_clauses": valid,
                    "invalid_citations": invalid,
                    "steps_used": 2 + len(valid),  # 列条款 + 选择 + 逐条引用
                }
            )
        except Exception:  # noqa: BLE001 —— 模型不可靠是前提
            fallback = self.fallback.audit(case_id)
            return fallback


def _extract_json(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("没有 JSON")
    return json.loads(text[start : end + 1])


__all__ = [
    "AUDITOR_GUIDE",
    "AuditorPolicy",
    "ClauseOption",
    "ModelAuditor",
    "RuleAuditor",
    "evidence_targets",
    "fetch_clause",
    "list_clauses",
    "missing_kinds",
]
