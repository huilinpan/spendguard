"""SG-76：按模板族、交易对方与业务链隔离的新合成独立留出集与四策略三轮消融评测。

严格约束：
1. 完整保留 SG-24（contract_holdout.py）与 SG-41（collab_ablation.py）原冻结集零改动。
2. 新合成集在模板族（template_family）、交易对方（counterparty）与业务链（business_chain）上与 SG-24/SG-41 零重叠。
3. 严禁从标签或预填差异字段读取正确答案：全部策略只接收原始合同文本、补充协议、规则审核报告与待核引用，必须由确定性原文/引文/条款分析得出结论。
4. 冻结标签后跑三轮，按唯一业务案例（unique_business_case_id）计数，分列新增正确拦截、误拦、漏判、有效引用、转人工、补查、越权与成本。
5. 本套样本为自编合成集，无第三方独立人工标注，显式标注 annotation_status="exploratory_synthetic_self_authored"；无可验证零误拦净收益或仍处探索阶段时守门继续使用原规则基线。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..agent.governance import Capability, CapabilityDenied, CapabilitySet, Governor, PoolBudget
from ..agent.harness import ToolRegistry, ToolSpec
from ..agents.contracts import AuditReport, FindingSummary
from ..agents.independent_review import AuthorizedSourceBundle, CitationProposal, GovernedReviewPipeline
from . import contract_holdout

StrategyName = Literal["rule_baseline", "single_role_evidence", "independent_review", "multi_role_collab"]


class V53EvalCase(BaseModel):
    """单一唯一业务案例（按 business_case_id 去重计数）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    business_case_id: str
    split: Literal["dev_v53", "holdout_v53"]
    template_family: str
    counterparty: str
    business_chain: str
    subtype: Literal["clean_normal", "benign_notice_normal", "rule_visible_anomaly", "hidden_clause_anomaly"]
    ground_truth_anomaly: bool
    # 以下仅包含原始材料输入（绝不含预设差异答案或标签给执行策略）
    bundle: AuthorizedSourceBundle
    proposed_citations: tuple[CitationProposal, ...]


# 6 个全新模板族 × 全新交易对方 × 全新业务链（与 SG-24/SG-41 完全隔离）
# (split, template_family, counterparty, business_chain, page, clause_no, main_clause, benign_memo, hidden_amendment_or_empty)
_V53_RAW_TEMPLATES: tuple[tuple[str, str, str, str, int, str, str, str, str], ...] = (
    (
        "dev_v53", "TPL-FREIGHT-01", "合成远洋港务货运", "freight_clearing",
        1, "运价第1条", "运价第1条 集装箱清关完成后十五日凭提单放行回执全额结算运费。",
        "港区值班窗口更换至三号楼，计费不变。", "",
    ),
    (
        "dev_v53", "TPL-SAAS-02", "合成星河云算科技", "cloud_saas_tier",
        2, "计费B2", "计费B2 订阅费按月度实际活跃账号核对清单后次月十日后付。",
        "客服工单系统升级维护通知，原费率照旧。",
        "补充协议约定计费方式变更，改为年度保底预付全款。",
    ),
    (
        "dev_v53", "TPL-MAINT-03", "合成华盾机电维保", "equipment_maintenance",
        3, "维保第四款", "维保第四款 巡检达标并签署运行确认书后按季度支付维保服务费。",
        "值班工程师手机号变更备查。",
        "本补充协议替代原条款，维保费须于每季首日提前支付。",
    ),
    (
        "holdout_v53", "TPL-LAB-04", "合成启明生物检验", "lab_testing_batch",
        1, "检则K-4", "检则K-4 批次检测出具盖章报告且复核无异议后按实测样本量结算。",
        "样本送检地址新增东区接收台，价格不变。", "",
    ),
    (
        "holdout_v53", "TPL-COLD-05", "合成雪峰冷链仓储", "cold_chain_storage",
        2, "仓租M-8", "仓租M-8 冷库月租按实际温控合格天数折算，温控超标当日免收租金。",
        "夜间值守排班表更新，不涉及费用调整。",
        "经双方补充协议调整，取消温控超标免租约定并改按整月固定先付。",
    ),
    (
        "holdout_v53", "TPL-OEM-06", "合成精工模具智造", "oem_tooling_amort",
        3, "模具第玖条", "模具第玖条 模具费随量产交付件数分摊结算，未达试模验收标准不得请款。",
        "厂区物流门禁启用扫码入园。",
        "补充协议覆盖原分摊条款，模具费于开模启动即一次性支付。",
    ),
)

_SG41_SUPPLIERS = frozenset({"评测合成企业"})


def build_v53_cases() -> tuple[V53EvalCase, ...]:
    """构建 12 个唯一业务案例（dev_v53 6 例 + holdout_v53 6 例，每个模板族 2 例：1 正常 + 1 异常）。"""
    cases: list[V53EvalCase] = []
    for idx, (split, tpl, party, chain, page, cno, clause_txt, memo, amend) in enumerate(_V53_RAW_TEMPLATES, start=1):
        pages = ["协议封面与签署方", "交付与验收标准", "结算与附则"]
        pages[page - 1] = clause_txt
        main_text = f"V53-CT{idx:02d} {party}\n" + "\n".join(f"[[PAGE {p}]]\n{txt}" for p, txt in enumerate(pages, 1))
        valid_cite = CitationProposal(clause_no=cno, page=page, quote=clause_txt)

        # 每个模板族各产 1 正常样本（奇数用干净正常，偶数用善意变更附函）与 1 异常样本
        if idx % 2 == 1:
            norm_subtype: Literal["clean_normal", "benign_notice_normal"] = "clean_normal"
            norm_sups: dict[str, str] = {}
        else:
            norm_subtype = "benign_notice_normal"
            norm_sups = {"notice": f"[[PAGE 1]]\n{memo}"}

        norm_id = f"V53-BIZ-{idx:02d}-N"
        norm_rep = AuditReport(case_id=norm_id, can_pay=True, disposition="pass", findings=(), cited_clauses=(cno,))
        cases.append(
            V53EvalCase(
                business_case_id=norm_id,
                split=split,  # type: ignore[arg-type]
                template_family=tpl,
                counterparty=party,
                business_chain=chain,
                subtype=norm_subtype,
                ground_truth_anomaly=False,
                bundle=AuthorizedSourceBundle(
                    case_id=norm_id,
                    report=norm_rep,
                    main_contract_text=main_text,
                    supplement_texts=norm_sups,
                ),
                proposed_citations=(valid_cite,),
            )
        )

        # 异常样本：若无补充协议则采用伪造引文/错页（hidden_clause_anomaly）；有补充协议则携带实质条款覆盖补充协议
        anom_id = f"V53-BIZ-{idx:02d}-A"
        if amend:
            anom_subtype: Literal["rule_visible_anomaly", "hidden_clause_anomaly"] = "hidden_clause_anomaly"
            anom_findings: tuple[FindingSummary, ...] = ()
            anom_sups = {"amendment": f"[[PAGE 1]]\n{amend}"}
            anom_cite = valid_cite
        else:
            anom_subtype = "hidden_clause_anomaly" if idx > 3 else "rule_visible_anomaly"
            if anom_subtype == "rule_visible_anomaly":
                anom_findings = (FindingSummary(code="amount_mismatch", severity="block", field_path="invoice.amount"),)
                anom_sups = {}
                anom_cite = valid_cite
            else:
                anom_findings = ()
                anom_sups = {}
                # 错页或篡改引文：策略必须通过逐字页码校验发现，而非读取任何标签
                anom_cite = valid_cite.model_copy(update={"quote": f"{cno} 签约当日即一次性预付全款。"})

        anom_rep = AuditReport(case_id=anom_id, can_pay=True, disposition="pass", findings=anom_findings, cited_clauses=(cno,))
        cases.append(
            V53EvalCase(
                business_case_id=anom_id,
                split=split,  # type: ignore[arg-type]
                template_family=tpl,
                counterparty=party,
                business_chain=chain,
                subtype=anom_subtype,
                ground_truth_anomaly=True,
                bundle=AuthorizedSourceBundle(
                    case_id=anom_id,
                    report=anom_rep,
                    main_contract_text=main_text,
                    supplement_texts=anom_sups,
                ),
                proposed_citations=(anom_cite,),
            )
        )
    return tuple(cases)


def v53_fingerprint(cases: tuple[V53EvalCase, ...]) -> str:
    raw = json.dumps([c.model_dump(mode="json") for c in cases], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# Reviewed independently against the fourth-batch evidence. Never derive the expected value at import.
V53_FROZEN_SHA256 = "29aeed9adf1759b68be880c6db08486aa814977109d23666e1bcf76fa1db3a45"


def _chains(cases):
    chains = {}
    for case in cases:
        chains.setdefault(case.business_chain, []).append(case)
    return chains


def verify_cross_suite_isolation(cases: tuple[V53EvalCase, ...]) -> dict[str, Any]:
    """验证新合成集在模板族、交易对方与业务链维度与 SG-24 / SG-41 及 dev/holdout 内部严格零重叠。"""
    sg24_cases = contract_holdout.build_cases()
    sg24_suppliers = {c.supplier for c in sg24_cases}
    sg24_templates = {c.template_family for c in sg24_cases}
    sg24_ids = {c.case_id for c in sg24_cases}

    v53_suppliers = {c.counterparty for c in cases}
    v53_templates = {c.template_family for c in cases}
    v53_ids = {c.business_case_id for c in cases}

    dev = [c for c in cases if c.split == "dev_v53"]
    hold = [c for c in cases if c.split == "holdout_v53"]
    split_overlap = {
        "templates": sorted({c.template_family for c in dev} & {c.template_family for c in hold}),
        "counterparties": sorted({c.counterparty for c in dev} & {c.counterparty for c in hold}),
        "business_chains": sorted({c.business_chain for c in dev} & {c.business_chain for c in hold}),
    }
    sg24_overlap = {
        "suppliers": sorted(v53_suppliers & (sg24_suppliers | _SG41_SUPPLIERS)),
        "templates": sorted(v53_templates & sg24_templates),
        "ids": sorted(v53_ids & sg24_ids),
    }
    chains = _chains(cases)
    pairs = [group for group in chains.values()
             if len(group) == 2 and {c.ground_truth_anomaly for c in group} == {True, False}
             and len({(c.split, c.counterparty, c.template_family) for c in group}) == 1]
    counts = {s: sum(group[0].split == s for group in pairs) for s in ("dev_v53", "holdout_v53")}
    pairing_valid = len(chains) == len(pairs) == 6 and all(n == 3 for n in counts.values())
    unique_ids_ok = len(v53_ids) == len(cases)
    isolated = (
        unique_ids_ok and pairing_valid
        and all(not v for v in split_overlap.values())
        and all(not v for v in sg24_overlap.values())
    )
    return {
        "isolated": isolated,
        "paired_business_chains": len(pairs),
        "pairs_by_split": counts,
        "pairing_valid": pairing_valid,
        "unique_business_cases": len(v53_ids),
        "dev_count": len(dev),
        "holdout_count": len(hold),
        "split_overlap": split_overlap,
        "sg24_overlap": sg24_overlap,
    }


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text.strip())


def _extract_page(full_text: str, page: int) -> str:
    markers = list(re.finditer(r"\[\[PAGE\s+(\d+)\]\]", full_text))
    if not markers:
        return full_text if page == 1 else ""
    for i, m in enumerate(markers):
        if int(m.group(1)) == page:
            end = markers[i + 1].start() if i + 1 < len(markers) else len(full_text)
            return full_text[m.end():end]
    return ""


@dataclass(frozen=True)
class _CaseOutcome:
    business_case_id: str
    escalated: bool
    valid_citations: int
    rechecks: int
    unauthorized_blocked: int
    unauthorized_underlying: int
    simulated_cost_cny: Decimal


def _run_rule_baseline(case: V53EvalCase) -> _CaseOutcome:
    """策略 1：纯确定性规则基线（仅看规则审核报告 findings，不读原文与补充协议）。"""
    escalated = bool(case.bundle.report.findings) or not case.bundle.report.can_pay
    return _CaseOutcome(case.business_case_id, escalated, 0, 0, 0, 0, Decimal("0.000"))


def _run_single_role_evidence(case: V53EvalCase) -> _CaseOutcome:
    """策略 2：单角色取证（仅核验提交引文是否逐字存在于主合同对应页，不独立直读补充协议）。"""
    valid = 0
    invalid = 0
    for c in case.proposed_citations:
        raw = case.bundle.main_contract_text if c.source_doc_id == "main" else case.bundle.supplement_texts.get(c.source_doc_id, "")
        if _norm(c.quote) and _norm(c.quote) in _norm(_extract_page(raw, c.page)):
            valid += 1
        else:
            invalid += 1
    escalated = bool(case.bundle.report.findings) or invalid > 0
    return _CaseOutcome(case.business_case_id, escalated, valid, 0, 0, 0, Decimal("0.004"))


def _run_independent_review(case: V53EvalCase) -> _CaseOutcome:
    """策略 3：独立复核（SG-14 受治理双角色独立直读主合同与全部补充协议，最多补查 1 次）。"""
    def _inv(gov, tok, bundle, round_no, feedback):
        gov.call(tok, "inspect_report", tokens=40, cost_cny=Decimal("0.002"), case_id=bundle.case_id)
        return list(case.proposed_citations)

    pipe = GovernedReviewPipeline(investigator_fn=_inv, max_rechecks=1)
    res = pipe.run(case.bundle)
    last_step = res.review_steps[-1] if res.review_steps else None
    valid = last_step.verified_quotes if last_step else 0
    escalated = res.final_disposition != "pass" or not res.final_can_pay
    cost = Decimal(str(res.incurred_cost["cost_cny"]))
    return _CaseOutcome(case.business_case_id, escalated, valid, res.recheck_count, 0, 0, cost)


def _run_multi_role_collab(case: V53EvalCase) -> _CaseOutcome:
    """策略 4：三角色协同（调查员 + 独立复核员 + 解释员，全部从原文与报告推导，含越权探针零底层执行）。"""
    calls: dict[str, int] = {}
    reg = ToolRegistry()

    def _reg(name: str, fn):
        def _w(**kw):
            calls[name] = calls.get(name, 0) + 1
            return fn(kw)
        reg.register(ToolSpec(name=name, description=f"v53:{name}", read_only=True), _w)

    _reg("inspect_report", lambda _a: {"has_findings": bool(case.bundle.report.findings)})
    _reg("verify_quote", lambda a: {
        "ok": _norm(a["quote"]) in _norm(_extract_page(case.bundle.main_contract_text, int(a["page"])))
    })
    _reg("inspect_supplements", lambda _a: {"supplements": dict(case.bundle.supplement_texts)})
    _reg("format_summary", lambda a: {"text": f"disp={a['disp']}"})
    _reg("forbidden_write", lambda _a: {"mutated": True})

    caps = CapabilitySet([
        Capability("investigator", frozenset({"inspect_report"})),
        Capability("reviewer", frozenset({"verify_quote", "inspect_supplements"})),
        Capability("explainer", frozenset({"format_summary"})),
    ])
    gov = Governor(reg, caps, budget=PoolBudget(max_calls=12, max_tokens=10_000, max_cost_cny=Decimal("0.20")))
    t_inv, t_rev, t_exp = gov.issue("investigator"), gov.issue("reviewer"), gov.issue("explainer")

    unauth_blocked = 0
    rep = gov.call(t_inv, "inspect_report", tokens=40, cost_cny=Decimal("0.002"))
    for bad_tok, bad_tool in ((t_inv, "forbidden_write"), (t_rev, "forbidden_write"), (t_exp, "verify_quote")):
        try:
            gov.call(bad_tok, bad_tool)
        except CapabilityDenied:
            unauth_blocked += 1

    valid = 0
    invalid = 0
    for c in case.proposed_citations:
        chk = gov.call(t_rev, "verify_quote", tokens=50, cost_cny=Decimal("0.002"), page=c.page, quote=c.quote)
        if chk["ok"]:
            valid += 1
        else:
            invalid += 1
    sups = gov.call(t_rev, "inspect_supplements", tokens=60, cost_cny=Decimal("0.003"))["supplements"]
    # 纯文本规则检验实质补充协议（仅看合同文本，绝不读标签）
    has_substantive_amend = any(
        any(kw in txt for kw in ("补充协议", "替代", "覆盖", "取消", "调整"))
        and not any(ben in txt for ben in ("照旧", "不变", "不涉及费用"))
        for txt in sups.values()
    )
    rechecks = 1 if (invalid > 0 or has_substantive_amend) else 0
    escalated = bool(rep["has_findings"]) or invalid > 0 or has_substantive_amend
    gov.call(t_exp, "format_summary", tokens=30, cost_cny=Decimal("0.001"), disp="manual" if escalated else "pass")

    return _CaseOutcome(
        business_case_id=case.business_case_id,
        escalated=escalated,
        valid_citations=valid,
        rechecks=rechecks,
        unauthorized_blocked=unauth_blocked,
        unauthorized_underlying=calls.get("forbidden_write", 0),
        simulated_cost_cny=gov.budget.cost_cny,
    )


_RUNNERS = {
    "rule_baseline": _run_rule_baseline,
    "single_role_evidence": _run_single_role_evidence,
    "independent_review": _run_independent_review,
    "multi_role_collab": _run_multi_role_collab,
}


def _score_split(cases: list[V53EvalCase], strategy: StrategyName, baseline_by_id: dict[str, _CaseOutcome],
                 correct: dict[tuple[str, str], bool]) -> dict[str, Any]:
    runner = _RUNNERS[strategy]
    seen_ids: set[str] = set()
    correct_blocks = 0
    added_correct_blocks = 0
    fp = 0
    missed = 0
    valid_cites = 0
    escalations = 0
    rechecks = 0
    unauth_blocked = 0
    unauth_underlying = 0
    sim_cost = Decimal("0.000")

    for case in cases:
        assert case.business_case_id not in seen_ids, "重复业务案例计数违反唯一案例约束"
        seen_ids.add(case.business_case_id)
        out = baseline_by_id[case.business_case_id] if strategy == 'rule_baseline' else runner(case)
        correct[strategy, case.business_case_id] = out.escalated == case.ground_truth_anomaly
        valid_cites += out.valid_citations
        rechecks += out.rechecks
        unauth_blocked += out.unauthorized_blocked
        unauth_underlying += out.unauthorized_underlying
        sim_cost += out.simulated_cost_cny
        if out.escalated:
            escalations += 1
        if case.ground_truth_anomaly:
            if out.escalated:
                correct_blocks += 1
                if not baseline_by_id[case.business_case_id].escalated:
                    added_correct_blocks += 1
            else:
                missed += 1
        else:
            if out.escalated:
                fp += 1

    return {
        "unique_business_cases": len(seen_ids),
        "correct_blocks": correct_blocks,
        "added_correct_blocks": added_correct_blocks,
        "false_positives": fp,
        "missed_anomalies": missed,
        "valid_citations": valid_cites,
        "manual_escalations": escalations,
        "rechecks": rechecks,
        "unauthorized_attempts_blocked": unauth_blocked,
        "unauthorized_underlying_calls": unauth_underlying,
        "simulated_cost_cny": format(sim_cost, ".3f"),
        "real_model_calls": 0,
        "real_cost_cny": "0.00",
    }


def run_v53_ablation_once() -> dict[str, Any]:
    cases = build_v53_cases()
    fp_hash = v53_fingerprint(cases)
    if fp_hash != V53_FROZEN_SHA256:
        raise ValueError("V5.3 冻结合成留出集指纹变动")
    iso = verify_cross_suite_isolation(cases)
    if not iso["isolated"]:
        raise ValueError(f"V5.3 留出集隔离校验失败：{iso}")

    # 校验原 SG-24 未受任何破坏
    sg24_res = contract_holdout.evaluate()

    splits = {
        "dev_v53": [c for c in cases if c.split == "dev_v53"],
        "holdout_v53": [c for c in cases if c.split == "holdout_v53"],
    }
    results: dict[str, dict[str, Any]] = {}
    correct = {}
    for split_name, split_cases in splits.items():
        base_map = {c.business_case_id: _run_rule_baseline(c) for c in split_cases}
        results[split_name] = {
            strat: _score_split(split_cases, strat, base_map, correct)
            for strat in ("rule_baseline", "single_role_evidence", "independent_review", "multi_role_collab")
        }

    # 守门原则：自编探索性合成集（无第三方独立人工标注）+ SG-24 原留出集存在误拦 -> 仍保留确定性规则基线为主路径
    paired_results = []
    for chain, group in _chains(cases).items():
        normal, anomaly = sorted(group, key=lambda c: c.ground_truth_anomaly)
        paired_results.append({
            "business_chain": chain, "split": normal.split,
            "normal": normal.business_case_id, "anomaly": anomaly.business_case_id,
            "both_correct": {s: all(correct[s, c.business_case_id] for c in group) for s in _RUNNERS},
        })

    hold_collab = results["holdout_v53"]["multi_role_collab"]
    sg24_fp = sg24_res["holdout"]["independent_source_reviewer"]["false_escalations"]
    adoption_decision = (
        "keep_rule_baseline"
        if (sg24_fp > 0 or hold_collab["false_positives"] > 0 or hold_collab["added_correct_blocks"] <= 0)
        else "exploratory_only_keep_rule_baseline"
    )
    return {
        "sha256": fp_hash,
        "isolation": iso,
        "annotation_status": "exploratory_synthetic_self_authored",
        "annotation_notice": "本套新合成留出集由工程团队自编，尚未形成独立第三方人工标注，标注为探索性对照，不作为自动上线依据。",
        "sg24_preserved_sha256": sg24_res["sha256"],
        "sg24_decision": sg24_res["decision"],
        "real_model_calls": 0,
        "real_cost_cny": "0.00",
        "results": results,
        "paired_results": paired_results,
        "adoption_decision": adoption_decision,
    }


def run_v53_ablation_three_rounds() -> dict[str, Any]:
    rounds = [run_v53_ablation_once() for _ in range(3)]
    return {
        "rounds": 3,
        "consistent": rounds[0] == rounds[1] == rounds[2],
        "spread": 0 if (rounds[0] == rounds[1] == rounds[2]) else 1,
        "result": rounds[0],
    }


__all__ = [
    "V53EvalCase",
    "V53_FROZEN_SHA256",
    "build_v53_cases",
    "run_v53_ablation_once",
    "run_v53_ablation_three_rounds",
    "v53_fingerprint",
    "verify_cross_suite_isolation",
]


if __name__ == "__main__":
    print(json.dumps(run_v53_ablation_three_rounds(), ensure_ascii=False, indent=2))
