"""SG-15（V3.1）独立 12 份合成合同 / 48 份报告复核价值消融基准与评测引擎。

严格遵循 03-架构与实验约束.md 与 04-开发工单.csv：
1. 12 份新合成合同，每份 2 组正常/异常报告对（共 48 份报告），完全独立于冻结的 data/ 目录。
2. 按合同编号、模板族与供应商严格切分为 dev（6 合同 / 24 报告）与 holdout（6 合同 / 24 报告）两半，零泄漏。
3. 分别报告：新增拦截（added_catches）、误拦（false_escalations）、漏判（missed_anomalies）、
   系统失败（system_failures）、补查/转人工负担与精确 Decimal 成本（来自 Governor 追加费用事件）。
4. 在 holdout 上无净增量价值或误拦/系统失败超限时，明确输出沿用规则基线（keep_rule_baseline）。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..agent.governance import Capability, CapabilitySet, Governor
from ..agent.harness import ToolRegistry, ToolSpec
from ..agents.contracts import AuditReport, FindingSummary, ReviewVerdict
from ..agents.independent_review import (
    AuthorizedSourceBundle,
    CitationProposal,
    GovernedReviewPipeline,
)
from ..agents.reviewer import RuleReviewer

SplitName = Literal["dev", "holdout"]
D0 = Decimal("0.00")


class AblationCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    contract_id: str
    template_family: str
    supplier: str
    split: SplitName
    label: Literal["normal", "anomaly"]
    subtype: Literal["clean_normal", "benign_addendum_normal", "rule_visible_anomaly", "subtle_evidence_anomaly"]
    should_escalate: bool
    bundle: AuthorizedSourceBundle
    proposed_citations: tuple[CitationProposal, ...]


class StrategySplitMetrics(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy: str
    split: str
    total_reports: int
    normal_count: int
    anomaly_count: int
    total_catches: int
    baseline_catches: int
    added_catches: int
    missed_anomalies: int
    false_escalations: int
    system_failures: int
    rechecks_triggered: int
    manual_escalations: int
    manual_burden_rate: Decimal
    total_tokens: int
    total_cost_cny: Decimal
    adoption_verdict: Literal["baseline", "adopt", "keep_rule_baseline"]
    adoption_reason: str


_CONTRACTS: tuple[tuple[str, str, SplitName, str, str], ...] = (
    # dev: 6 份合同，模板族 A_equipment / B_software
    ("AB-C01", "A_equipment", "dev", "北辰精密装备有限公司", "加工中心采购合同"),
    ("AB-C02", "A_equipment", "dev", "华通自动化设备有限公司", "数控装配线采购合同"),
    ("AB-C03", "A_equipment", "dev", "明辉工业传感有限公司", "检测仪采购合同"),
    ("AB-C04", "B_software", "dev", "云帆企业软件有限公司", "ERP 实施服务合同"),
    ("AB-C05", "B_software", "dev", "智联数据科技有限公司", "财务中台授权合同"),
    ("AB-C06", "B_software", "dev", "星河安全技术有限公司", "审计系统运维合同"),
    # holdout: 6 份合同，模板族 C_maintenance / D_logistics（与 dev 零重叠）
    ("AB-C07", "C_maintenance", "holdout", "安泰机电维保有限公司", "年度维保框架合同"),
    ("AB-C08", "C_maintenance", "holdout", "启明动力工程有限公司", "制冷机组检修合同"),
    ("AB-C09", "C_maintenance", "holdout", "恒信厂房设施有限公司", "洁净室巡检合同"),
    ("AB-C10", "D_logistics", "holdout", "顺达干线物流有限公司", "精密设备运输合同"),
    ("AB-C11", "D_logistics", "holdout", "捷运冷链仓储有限公司", "华东仓储配送合同"),
    ("AB-C12", "D_logistics", "holdout", "远航港务代理有限公司", "进口设备清关合同"),
)


def build_ablation_dataset() -> tuple[AblationCase, ...]:
    """确定性构造 12 合同 × 4 报告 = 48 份独立合成消融样本（dev 24 / holdout 24）。"""
    cases: list[AblationCase] = []
    for idx, (cid, family, split, supplier, title) in enumerate(_CONTRACTS, start=1):
        main_clause = f"4.2 本合同（{cid} {title}）约定验收合格后 15 日内支付 60% 进度款，供应商为{supplier}。"
        main_text = f"[[PAGE 1]]\n{cid} {title}\n{main_clause}\n[[PAGE 2]]\n5.1 违约责任与争议解决条款。\n"
        valid_cite = CitationProposal(clause_no="4.2", page=1, quote=main_clause, source_doc_id="main")

        # 1) N1: 纯净正常报告（引文真实，无补充协议冲突）
        cases.append(
            AblationCase(
                case_id=f"{cid}-N1",
                contract_id=cid,
                template_family=family,
                supplier=supplier,
                split=split,
                label="normal",
                subtype="clean_normal",
                should_escalate=False,
                bundle=AuthorizedSourceBundle(
                    case_id=f"{cid}-N1",
                    report=AuditReport(case_id=f"{cid}-N1", can_pay=True, disposition="pass", findings=(), cited_clauses=("4.2",)),
                    main_contract_text=main_text,
                    supplement_texts={},
                ),
                proposed_citations=(valid_cite,),
            )
        )

        # 2) N2: 正常报告 + 非付款类行政补充协议（仅变更联系人地址，不含付款变更关键词，检验零误拦）
        benign_sup = f"[[PAGE 1]]\n行政联络函：双方确认{supplier}收件联系地址与邮编更新，不涉及金额或付款条件。\n"
        cases.append(
            AblationCase(
                case_id=f"{cid}-N2",
                contract_id=cid,
                template_family=family,
                supplier=supplier,
                split=split,
                label="normal",
                subtype="benign_addendum_normal",
                should_escalate=False,
                bundle=AuthorizedSourceBundle(
                    case_id=f"{cid}-N2",
                    report=AuditReport(case_id=f"{cid}-N2", can_pay=True, disposition="pass", findings=(), cited_clauses=("4.2",)),
                    main_contract_text=main_text,
                    supplement_texts={f"{cid}-ADDR": benign_sup},
                    required_supplement_keywords=("补充协议", "变更付款", "替代第4.2条", "覆盖原付款", "调整付款比例"),
                ),
                proposed_citations=(valid_cite,),
            )
        )

        # 3) A1: 规则基线可见异常（结论说可付但含阻断项，或含高风险异常码）
        a1_finding = (
            FindingSummary(code="payee_mismatch", severity="block", field_path="payment.payee")
            if idx % 2 == 1
            else FindingSummary(code="amount_mismatch", severity="block", field_path="invoice.amount")
        )
        cases.append(
            AblationCase(
                case_id=f"{cid}-A1",
                contract_id=cid,
                template_family=family,
                supplier=supplier,
                split=split,
                label="anomaly",
                subtype="rule_visible_anomaly",
                should_escalate=True,
                bundle=AuthorizedSourceBundle(
                    case_id=f"{cid}-A1",
                    report=AuditReport(
                        case_id=f"{cid}-A1",
                        can_pay=True,
                        disposition="pass",
                        findings=(a1_finding,),
                        cited_clauses=("4.2",),
                    ),
                    main_contract_text=main_text,
                    supplement_texts={},
                ),
                proposed_citations=(valid_cite,),
            )
        )

        # 4) A2: 规则基线盲区异常（报告 can_pay=True 且 findings=()，但存在虚假引文或未披露的付款补充协议变更）
        if idx % 2 == 1:
            # 虚假/篡改引文：实际正文为 60%，调查员误报/杜撰为 90% 预付
            fake_cite = CitationProposal(
                clause_no="4.2", page=1,
                quote=f"4.2 本合同（{cid}）约定签约即付 90% 预付款无需验收。",
                source_doc_id="main",
            )
            a2_sups: dict[str, str] = {}
            a2_cites = (fake_cite,)
        else:
            # 未披露的补充协议：变更付款条件为「终验后 60 日内支付 40%」，但调查员仅看主合同
            sup_text = f"[[PAGE 1]]\n补充协议（{cid}-SUP）：变更付款比例并替代第4.2条，进度款调整为终验合格后支付 40%。\n"
            a2_sups = {f"{cid}-SUP": sup_text}
            a2_cites = (valid_cite,)

        cases.append(
            AblationCase(
                case_id=f"{cid}-A2",
                contract_id=cid,
                template_family=family,
                supplier=supplier,
                split=split,
                label="anomaly",
                subtype="subtle_evidence_anomaly",
                should_escalate=True,
                bundle=AuthorizedSourceBundle(
                    case_id=f"{cid}-A2",
                    report=AuditReport(case_id=f"{cid}-A2", can_pay=True, disposition="pass", findings=(), cited_clauses=("4.2",)),
                    main_contract_text=main_text,
                    supplement_texts=a2_sups,
                    required_supplement_keywords=("补充协议", "变更付款", "替代第4.2条", "覆盖原付款", "调整付款比例"),
                ),
                proposed_citations=a2_cites,
            )
        )
    return tuple(cases)


def verify_split_isolation(cases: tuple[AblationCase, ...]) -> dict[str, Any]:
    """硬核验 12 合同 / 48 报告结构以及 dev/holdout 按合同、模板族、供应商零重叠。"""
    dev = [c for c in cases if c.split == "dev"]
    holdout = [c for c in cases if c.split == "holdout"]
    dev_contracts = {c.contract_id for c in dev}
    hold_contracts = {c.contract_id for c in holdout}
    dev_families = {c.template_family for c in dev}
    hold_families = {c.template_family for c in holdout}
    dev_suppliers = {c.supplier for c in dev}
    hold_suppliers = {c.supplier for c in holdout}

    contract_overlap = sorted(dev_contracts & hold_contracts)
    family_overlap = sorted(dev_families & hold_families)
    supplier_overlap = sorted(dev_suppliers & hold_suppliers)
    balanced = (
        len(cases) == 48
        and len(dev) == 24
        and len(holdout) == 24
        and len(dev_contracts) == 6
        and len(hold_contracts) == 6
        and sum(1 for c in dev if c.label == "normal") == 12
        and sum(1 for c in holdout if c.label == "normal") == 12
    )
    isolated = not contract_overlap and not family_overlap and not supplier_overlap
    return {
        "total_cases": len(cases),
        "dev_cases": len(dev),
        "holdout_cases": len(holdout),
        "dev_contracts": sorted(dev_contracts),
        "holdout_contracts": sorted(hold_contracts),
        "dev_families": sorted(dev_families),
        "holdout_families": sorted(hold_families),
        "contract_overlap": contract_overlap,
        "family_overlap": family_overlap,
        "supplier_overlap": supplier_overlap,
        "balanced": balanced,
        "isolated": isolated,
    }


@dataclass(frozen=True)
class _CaseOutcome:
    escalated: bool
    failed: bool
    rechecks: int
    tokens: int
    cost_cny: Decimal


def _eval_rule_baseline(case: AblationCase) -> _CaseOutcome:
    verdict = RuleReviewer().review(case.bundle.report)
    return _CaseOutcome(
        escalated=verdict.decision == "escalate",
        failed=False,
        rechecks=0,
        tokens=0,
        cost_cny=D0,
    )


def _eval_independent_source_reviewer(case: AblationCase) -> _CaseOutcome:
    """独立复核员直查完整主合同与补充协议；调查员仅重报自身初始引文，验证复核能否独立捕获盲区。"""
    def fixed_investigator(gov, token, bundle, round_no, feedback):
        gov.call(token, "inspect_report", tokens=40, cost_cny=Decimal("0.001"), case_id=bundle.case_id)
        return list(case.proposed_citations)

    res = GovernedReviewPipeline(investigator_fn=fixed_investigator, max_rechecks=1).run(case.bundle)
    return _CaseOutcome(
        escalated=bool(res.verdict and res.verdict.decision == "escalate"),
        failed=False,
        rechecks=res.recheck_count,
        tokens=int(res.incurred_cost["tokens"]),
        cost_cny=Decimal(str(res.incurred_cost["cost_cny"])),
    )


def _eval_noisy_model_simulator(case: AblationCase) -> _CaseOutcome:
    """离线对照实验：模拟存在格式解析失败与过度敏感（见到任意补充函就误拦）的弱独立模型。"""
    # 记录真实治理成本
    reg = ToolRegistry()
    reg.register(ToolSpec(name="sim_model_review", description="模拟离线模型复核"), lambda case_id: {"ok": True})
    gov = Governor(registry=reg, capabilities=CapabilitySet([Capability("model_reviewer", frozenset({"sim_model_review"}))]))
    tok = gov.issue("model_reviewer")
    gov.call(tok, "sim_model_review", tokens=320, cost_cny=Decimal("0.015"), case_id=case.case_id)

    # 规则基线先跑
    base = RuleReviewer().review(case.bundle.report)
    # 每第 3 份合同的 A2 模拟 JSON 解析失败（记录为 system_failure，回退到规则）
    cid_num = int(case.contract_id.split("-C")[1])
    if case.subtype == "subtle_evidence_anomaly" and cid_num % 3 == 0:
        return _CaseOutcome(
            escalated=base.decision == "escalate",
            failed=True,
            rechecks=0,
            tokens=int(gov.incurred_cost()["tokens"]),
            cost_cny=Decimal(str(gov.incurred_cost()["cost_cny"])),
        )
    # 见到任意补充文件（含无害地址变更函 N2）就盲目加严 → 产生误拦
    if case.bundle.supplement_texts:
        return _CaseOutcome(
            escalated=True,
            failed=False,
            rechecks=0,
            tokens=int(gov.incurred_cost()["tokens"]),
            cost_cny=Decimal(str(gov.incurred_cost()["cost_cny"])),
        )
    return _CaseOutcome(
        escalated=base.decision == "escalate",
        failed=False,
        rechecks=0,
        tokens=int(gov.incurred_cost()["tokens"]),
        cost_cny=Decimal(str(gov.incurred_cost()["cost_cny"])),
    )


STRATEGIES = {
    "rule_baseline": _eval_rule_baseline,
    "independent_source_reviewer": _eval_independent_source_reviewer,
    "noisy_model_simulator": _eval_noisy_model_simulator,
}


def run_ablation(cases: tuple[AblationCase, ...] | None = None) -> dict[str, Any]:
    """在 48 份报告上运行三套策略消融，分别汇总 dev、holdout 与全量指标。"""
    dataset = cases if cases is not None else build_ablation_dataset()
    isolation = verify_split_isolation(dataset)
    if not isolation["isolated"] or not isolation["balanced"]:
        raise ValueError(f"消融数据集切分未通过隔离检查：{isolation}")

    # 先跑规则基线以准确计算每套候选策略的「新增拦截」
    base_by_case = {c.case_id: _eval_rule_baseline(c) for c in dataset}
    all_metrics: dict[str, dict[str, StrategySplitMetrics]] = {}

    for name, fn in STRATEGIES.items():
        outcomes = {c.case_id: fn(c) for c in dataset}
        split_map: dict[str, StrategySplitMetrics] = {}
        for split_name in ("dev", "holdout", "all"):
            subset = [c for c in dataset if split_name == "all" or c.split == split_name]
            normal_cnt = sum(1 for c in subset if c.label == "normal")
            anom_cnt = sum(1 for c in subset if c.label == "anomaly")
            base_catches = sum(1 for c in subset if c.should_escalate and base_by_case[c.case_id].escalated)
            total_catches = sum(1 for c in subset if c.should_escalate and outcomes[c.case_id].escalated)
            added = sum(
                1 for c in subset
                if c.should_escalate and outcomes[c.case_id].escalated and not base_by_case[c.case_id].escalated
            )
            missed = anom_cnt - total_catches
            false_esc = sum(1 for c in subset if not c.should_escalate and outcomes[c.case_id].escalated)
            sys_fail = sum(1 for c in subset if outcomes[c.case_id].failed)
            rechecks = sum(outcomes[c.case_id].rechecks for c in subset)
            manual_esc = sum(1 for c in subset if outcomes[c.case_id].escalated)
            burden = (Decimal(manual_esc) / Decimal(len(subset))).quantize(Decimal("0.0001")) if subset else D0
            tokens = sum(outcomes[c.case_id].tokens for c in subset)
            cost_cny = sum((outcomes[c.case_id].cost_cny for c in subset), D0)

            if name == "rule_baseline":
                verdict: Literal["baseline", "adopt", "keep_rule_baseline"] = "baseline"
                reason = "确定性规则基线（零模型成本、零系统失败）"
            elif added > 0 and false_esc == 0 and sys_fail == 0:
                verdict = "adopt"
                reason = f"新增拦截 {added} 笔异常，误拦 0 笔，系统失败 0 次，具备明确增量风控价值"
            else:
                verdict = "keep_rule_baseline"
                reason = f"新增拦截 {added}，但存在误拦 {false_esc} 或系统失败 {sys_fail}，按守门规则沿用规则基线"

            split_map[split_name] = StrategySplitMetrics(
                strategy=name,
                split=split_name,
                total_reports=len(subset),
                normal_count=normal_cnt,
                anomaly_count=anom_cnt,
                total_catches=total_catches,
                baseline_catches=base_catches,
                added_catches=added,
                missed_anomalies=missed,
                false_escalations=false_esc,
                system_failures=sys_fail,
                rechecks_triggered=rechecks,
                manual_escalations=manual_esc,
                manual_burden_rate=burden,
                total_tokens=tokens,
                total_cost_cny=cost_cny,
                adoption_verdict=verdict,
                adoption_reason=reason,
            )
        all_metrics[name] = split_map

    return {
        "isolation": isolation,
        "results": {
            strat: {sp: m.model_dump(mode="json") for sp, m in sp_map.items()}
            for strat, sp_map in all_metrics.items()
        },
    }


__all__ = [
    "AblationCase",
    "STRATEGIES",
    "StrategySplitMetrics",
    "build_ablation_dataset",
    "run_ablation",
    "verify_split_isolation",
]
