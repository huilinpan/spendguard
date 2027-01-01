"""SG-24 · 独立合成条款。复用 SG-15 的两种确定性复核器，禁止调整原评测。"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from ..agents.contracts import AuditReport, FindingSummary
from ..agents.independent_review import AuthorizedSourceBundle, CitationProposal
from .review_ablation import AblationCase, run_ablation, verify_split_isolation

# 每行独立编写正文与两类附函。前三列为供应商、页码和引用编号。
# 第六列为空时，隐蔽异常采用错页或引文篡改，非空时模拟遗漏一份实质修改。
DEV = (
    ("合成岩松制造", 1, "2.1", "2.1 签收付30%，试车通过再结60%，余款留作质保。", "收件邮箱改为项目公邮。", ""),
    ("合成江枫软件", 2, "5B", "5B 按席位年结。许可清单由双方盖章后开票，票到十日结清。", "项目联络电话更新。", "补充协议约定许可费按季预付。"),
    ("合成南川物流", 1, "附表甲", "附表甲｜运单签回｜核算里程｜次月第五日统一结算", "运输联系人改为仓库值班员。", ""),
    ("合成银杉设备", 3, "第六条", "第六条 质保期间不计息。十二个月届满且故障清零才返还尾款。", "发货地邮编更正。", "质保金返还期限调整为二十四个月。"),
    ("合成清禾检测", 2, "A-7", "A-7 未提交有效检测报告，不得请款。报告复验合格后按样本数计费。", "来访请携证件。", ""),
    ("合成丹霞包装", 1, "3.4", "3.4 首批按订单预付两成，后续逐批以仓单冲抵预付并支付差额。", "包装外箱加印批号。", "本附件替代原预付办法，首批款项在发货后结清。"),
)
HOLDOUT = (
    ("合成松岚租赁", 2, "租金表乙", "租金表乙 起租日取交付单载明日期，停机满一天减免一天，每月底凭运行日志收租。", "联络人变更为乙方项目秘书，结算不变。", ""),
    ("合成海风能源", 3, "计价丙", "计价丙 本月电费＝双方抄表差量乘核定单价。读数有争议的部分暂缓，余款即时清算。", "抄表员须佩戴工牌。", "双方另议，改按季末保底用量一次预收。"),
    ("合成墨竹咨询", 1, "§9", "§9 若评委一致认可成果，则确认里程碑款；否则退回修改，重新评审之前不产生债务。", "专家座次调整，评审规则照旧。", ""),
    ("合成晴川物业", 2, "清单丁", "清单丁 物业费按楼栋分摊。空置楼层半价，收到业主核算单后三个工作日划款。", "访客信息仅供门禁核对。", "补充协议取消空置优惠并改为全额先付。"),
    ("合成青云托管", 3, "SLA-C", "SLA-C 可用率低于约定值，先扣服务抵免额，再按剩余月费出具结算单。", "工单编号增加区域前缀。", ""),
    ("合成黄叶印务", 1, "结算戊", "结算戊 对账以实销册数为准，退书数量自下一期冲减，季度最后一日封账。", "样书送至编辑室。", "经双方签章，自本期起以印刷数为准，退书不再冲减。"),
)

FROZEN = "668b0ecfe4b9ed13be0abdc09b36bf988f21b261c2bbc74786514ec227e39746"


def build_cases():
    cases = []
    for split, rows, start in (("dev", DEV, 1), ("holdout", HOLDOUT, 7)):
        for number, (supplier, page, clause, text, note, amendment) in enumerate(rows, start):
            cid = f"SG24-C{number:02}"
            pages = ["合同封面", "验收资料", "通讯与签署"]
            pages[page-1] = text
            source = f"{cid} {supplier}\n" + "\n".join(f"[[PAGE {i}]]\n{p}" for i, p in enumerate(pages, 1))
            correct = CitationProposal(clause_no=clause, page=page, quote=text)
            alternate = correct
            if not amendment:
                alternate = correct.model_copy(update={"page": page % 3 + 1} if number in (1, 5, 9)
                                               else {"quote": f"{clause} 签约后立即全额预付。"})
            finding = FindingSummary(code="amount_mismatch", severity="block", field_path="invoice.amount")
            for index, (kind, findings, extra, cite) in enumerate((
                ("clean_normal", (), "", correct),
                ("benign_addendum_normal", (), note, correct),
                ("rule_visible_anomaly", (finding,), "", correct),
                ("subtle_evidence_anomaly", (), amendment, alternate),
            )):
                # 审核输入只包含原文、报告和引用，不传入标签或按样本定制的触发词。
                key = f"{cid}-{index+1}"
                report = AuditReport(case_id=key, can_pay=True, disposition="pass",
                                     findings=findings, cited_clauses=(clause,))
                bundle = AuthorizedSourceBundle(case_id=key, report=report, main_contract_text=source,
                    supplement_texts={"appendix": f"[[PAGE 1]]\n{extra}"} if extra else {})
                cases.append(AblationCase(case_id=key, contract_id=cid, supplier=supplier,
                    template_family=clause, split=split, subtype=kind, label="anomaly" if index >= 2 else "normal",
                    should_escalate=index >= 2, bundle=bundle, proposed_citations=(cite,)))
    return tuple(cases)


def check_structures(cases):
    # 对比实质条款，忽略封面、供应商、编号、标点、数值和标题。
    structures = {"dev": set(), "holdout": set()}
    for c in cases:
        clause = c.bundle.report.cited_clauses[0]
        line = next((s for s in c.bundle.main_contract_text.splitlines() if s.startswith(clause)), "")
        line = line.removeprefix(clause).replace(c.contract_id, "").replace(c.supplier, "")
        line = re.sub(r"[（(][^）)]*[）)]", "", line)
        normalized = re.sub(r"[\d\W_]+", "", unicodedata.normalize("NFKC", line))
        if not normalized:
            raise ValueError("缺少可检查的条款结构")
        structures[c.split].add(normalized)
    if structures["dev"] & structures["holdout"] or any(len(v) != 6 for v in structures.values()):
        raise ValueError("存在重复条款结构")
    return {k: len(v) for k, v in structures.items()}


def fingerprint(cases):
    raw = json.dumps([c.model_dump(mode="json") for c in cases], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def evaluate():
    cases = build_cases()
    if fingerprint(cases) != FROZEN:
        raise ValueError("冻结样本、引文或标签变动")
    counts = check_structures(cases)
    split = verify_split_isolation(cases)
    if not split["isolated"] or not split["balanced"]:
        raise ValueError("切分不独立或样本不平衡")
    scores = run_ablation(cases)["results"]
    report = {"sha256": FROZEN, "structures": counts, "real_model_calls": 0, "real_cost_cny": "0.00"}
    for part in ("dev", "holdout"):
        report[part] = {}
        for strategy in ("rule_baseline", "independent_source_reviewer"):
            row = scores[strategy][part].copy()
            row["simulated_cost_cny"] = row.pop("total_cost_cny")
            row["simulated_tokens"] = row.pop("total_tokens")
            report[part][strategy] = row
    report["decision"] = report["holdout"]["independent_source_reviewer"]["adoption_verdict"]
    return report


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
