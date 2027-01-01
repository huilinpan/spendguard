"""混合多页扫描件确定性拆页分类、跨采购归组与错归率评测引擎（SG-18 · V4.1）。

设计原则（遵循 03-架构与实验约束.md）：
1. 纯确定性规则 + Decimal 指标，绝不调用外部 LLM。
2. 拆页识别与审批完全独立（auto_approved=False），只生成分组建议供人工核对确认。
3. 支持续页延续、跨采购事务图归组（合同号 ↔ 订单号 ↔ 发票号 ↔ 申请号）、空白/分隔页过滤、
   完全重复页提示，以及双单混扫/跨合同冲突页显式退避（ambiguous=True），避免静默错归。
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import hashlib
import re
from typing import Iterable, Sequence

from ..contracts.page_split import (
    DocumentGroup,
    FIVE_DOC_TYPES,
    MisroutingEvalMetrics,
    PageClassification,
    PageDocType,
    PageGoldLabel,
    PageInput,
    PageSplitResult,
)

D0 = Decimal("0.0000")
D1 = Decimal("1.0000")

_PAGE_SPLIT_RE = re.compile(r"\[\[\s*PAGE\s+(\d+)\s*\]\]", re.IGNORECASE)

# 强标题与结构特征词表：(关键词/正则, 权重)
_DOC_SIGNALS: dict[str, tuple[tuple[str, int], ...]] = {
    "contract": (
        ("采购合同", 6), ("买卖合同", 6), ("购销合同", 6), ("服务合同", 6), ("补充协议", 6),
        ("合同总金额", 3), ("甲方", 2), ("乙方", 2), ("付款条件", 2), ("合同生效", 2),
        ("违约责任", 2), ("签字盖章", 1),
    ),
    "purchase_order": (
        ("采购订单", 6), ("订货单", 6), ("PURCHASE ORDER", 6),
        ("订单总额", 3), ("下单日期", 2), ("交货日期", 2), ("订购数量", 2), ("订单编号", 3),
    ),
    "goods_receipt": (
        ("收货单", 6), ("入库单", 6), ("收货验收单", 6), ("到货验收单", 6), ("GOODS RECEIPT", 6),
        ("实收数量", 3), ("验收合格", 3), ("收货日期", 2), ("仓库签收", 2), ("质检结论", 2),
    ),
    "invoice": (
        ("增值税专用发票", 6), ("增值税普通发票", 6), ("电子发票", 6), ("INVOICE", 6),
        ("发票代码", 3), ("发票号码", 3), ("价税合计", 3), ("税率", 2), ("不含税金额", 2), ("销方名称", 2),
    ),
    "payment_request": (
        ("付款申请单", 6), ("付款审批单", 6), ("资金支付申请", 6), ("PAYMENT REQUEST", 6),
        ("本次申请金额", 3), ("申请付款金额", 3), ("收款账号", 2), ("开户银行", 2), ("申请人", 2), ("申请单号", 3),
    ),
}

_CONTINUATION_CUES: tuple[str, ...] = (
    "续上页", "承上页", "接上页", "合同续页", "第二页", "第三页", "第2页", "第3页",
    "签字盖章页", "附件一", "附件二",
)
_CLAUSE_RE = re.compile(r"第[一二三四五六七八九十百\d]+条")
_NOISE_CUES: tuple[str, ...] = ("空白页", "分隔页", "封面页", "扫描件封面", "THIS PAGE INTENTIONALLY LEFT BLANK")

_ID_TOK = r"(?=[A-Za-z0-9_-]*\d)([A-Za-z0-9][A-Za-z0-9_-]{2,35})"
_CONTRACT_NO_RE = re.compile(rf"(?:合同编号|合同号|主合同号|Contract\s*No\.?)\s*[：:=]?\s*{_ID_TOK}", re.IGNORECASE)
_PO_NO_RE = re.compile(rf"(?:订单编号|采购订单号|订单号|PO\s*No\.?)\s*[：:=]?\s*{_ID_TOK}", re.IGNORECASE)
_INV_NO_RE = re.compile(rf"(?:发票号码|发票号|Invoice\s*No\.?)\s*[：:=]?\s*{_ID_TOK}", re.IGNORECASE)
_REQ_NO_RE = re.compile(rf"(?:申请单号|付款申请号|申请号|Request\s*No\.?)\s*[：:=]?\s*{_ID_TOK}", re.IGNORECASE)
_SUPPLIER_RE = re.compile(r"(?:供应商|乙方|销方名称|收款单位|收款方)\s*[：:=]\s*([^\n\r，,;；。.]{2,60})")


def parse_bundled_pages(raw_text: str, filename: str = "mixed_scan.pdf") -> list[PageInput]:
    """将含 `[[PAGE N]]` 分隔符的文本拆分为按页编号的 PageInput 列表。"""
    matches = list(_PAGE_SPLIT_RE.finditer(raw_text))
    if not matches:
        return [PageInput(page_no=1, text=raw_text.strip(), filename=filename)]
    pages: list[PageInput] = []
    for idx, m in enumerate(matches):
        pno = int(m.group(1))
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
        pages.append(PageInput(page_no=pno, text=raw_text[start:end].strip(), filename=filename))
    return pages


def _norm_text_hash(text: str) -> str:
    compact = re.sub(r"\s+", "", text).lower()
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()


def _extract_unique(pattern: re.Pattern[str], text: str) -> list[str]:
    found: list[str] = []
    for m in pattern.finditer(text):
        val = m.group(1).strip().rstrip(".,;。；）)")
        if val and val not in found:
            found.append(val)
    return found


def _score_page(text: str) -> tuple[dict[str, int], dict[str, list[str]], dict[str, bool]]:
    upper = text.upper()
    scores: dict[str, int] = {}
    matched: dict[str, list[str]] = {}
    has_strong_header: dict[str, bool] = {}
    for dtype, rules in _DOC_SIGNALS.items():
        s = 0
        hits: list[str] = []
        strong = False
        for kw, weight in rules:
            present = (kw in upper) if kw.isascii() else (kw in text)
            if present:
                s += weight
                hits.append(kw)
                if weight >= 6:
                    strong = True
        scores[dtype] = s
        matched[dtype] = hits
        has_strong_header[dtype] = strong
    return scores, matched, has_strong_header


def split_and_group(
    pages: Sequence[PageInput],
    *,
    source_filename: str | None = None,
) -> PageSplitResult:
    """对混合扫描件逐页分类并按采购单据标识关联图自动归组，绝不自动确认或放行付款。"""
    ordered = sorted(pages, key=lambda p: p.page_no)
    fname = source_filename or (ordered[0].filename if ordered else "mixed_scan.pdf")
    seen_hashes: dict[str, int] = {}
    classifications: list[PageClassification] = []
    prev_cls: PageClassification | None = None

    for page in ordered:
        raw = page.text.strip()
        compact_len = len(re.sub(r"\s+", "", raw))

        # 1. 空白/分隔噪声页识别
        if compact_len < 8 or (compact_len < 40 and any(cue in raw.upper() if cue.isascii() else cue in raw for cue in _NOISE_CUES)):
            cls = PageClassification(
                page_no=page.page_no,
                predicted_type="blank_or_noise",
                confidence=Decimal("0.9800"),
                reason="空白页或扫描分隔/封面页，不纳入业务单据归组",
            )
            classifications.append(cls)
            prev_cls = None
            continue

        # 2. 重复页检测（同哈希文本）
        h = _norm_text_hash(raw)
        dup_of = seen_hashes.get(h)
        if dup_of is None:
            seen_hashes[h] = page.page_no

        # 3. 提取单据关联编号
        c_nos = _extract_unique(_CONTRACT_NO_RE, raw)
        p_nos = _extract_unique(_PO_NO_RE, raw)
        i_nos = _extract_unique(_INV_NO_RE, raw)
        r_nos = _extract_unique(_REQ_NO_RE, raw)
        sup_m = _SUPPLIER_RE.search(raw)
        supplier = sup_m.group(1).strip() if sup_m else None

        scores, matched, has_strong = _score_page(raw)
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        top_type, top_score = ranked[0]
        second_type, second_score = ranked[1]
        strong_types = [t for t, ok in has_strong.items() if ok]

        # 4. 跨合同多号冲突（单页同时出现 2+ 不同合同号 → 强制退避人工）
        if len(c_nos) > 1:
            cls = PageClassification(
                page_no=page.page_no,
                predicted_type="unknown",
                confidence=Decimal("0.2000"),
                extracted_contract_no=None,
                extracted_po_no=p_nos[0] if len(p_nos) == 1 else None,
                extracted_invoice_no=i_nos[0] if len(i_nos) == 1 else None,
                extracted_request_no=r_nos[0] if len(r_nos) == 1 else None,
                extracted_supplier=supplier,
                matched_signals=tuple(matched.get(top_type, ())),
                ambiguous=True,
                needs_manual_review=True,
                duplicate_of_page=dup_of,
                reason=f"单页同时出现多个不同合同编号（{', '.join(c_nos)}），禁止跨采购静默归组，须人工拆分",
            )
            classifications.append(cls)
            prev_cls = None
            continue

        # 5. 双单混扫冲突（单页同时出现 2 个及以上不同单据强标题，或最高分与次高分极近）
        if len(strong_types) >= 2 or (top_score >= 5 and second_score >= 5 and (top_score - second_score) <= 2):
            cls = PageClassification(
                page_no=page.page_no,
                predicted_type="unknown",
                confidence=Decimal("0.3000"),
                extracted_contract_no=c_nos[0] if c_nos else None,
                extracted_po_no=p_nos[0] if p_nos else None,
                extracted_invoice_no=i_nos[0] if i_nos else None,
                extracted_request_no=r_nos[0] if r_nos else None,
                extracted_supplier=supplier,
                matched_signals=tuple(f"{t}:{','.join(matched[t])}" for t in (top_type, second_type) if matched[t]),
                ambiguous=True,
                needs_manual_review=True,
                duplicate_of_page=dup_of,
                reason=f"疑似多单混扫或标题冲突（{top_type}={top_score} vs {second_type}={second_score}），退避至人工复核",
            )
            classifications.append(cls)
            prev_cls = None
            continue

        # 6. 多页续页判断（无新单据强标题且紧跟上一已分类单据，含续页/条款信号或共享合同号）
        has_cont_cue = any(cue in raw for cue in _CONTINUATION_CUES) or bool(_CLAUSE_RE.search(raw))
        same_contract_or_none = (not c_nos) or (prev_cls is not None and c_nos[0] == prev_cls.extracted_contract_no)
        if (
            not strong_types
            and prev_cls is not None
            and prev_cls.predicted_type in FIVE_DOC_TYPES
            and not prev_cls.ambiguous
            and same_contract_or_none
            and (has_cont_cue or (top_score < 6 and top_score >= 2 and top_type == prev_cls.predicted_type))
        ):
            cls = PageClassification(
                page_no=page.page_no,
                predicted_type=prev_cls.predicted_type,
                confidence=Decimal("0.8500"),
                is_continuation=True,
                extracted_contract_no=c_nos[0] if c_nos else prev_cls.extracted_contract_no,
                extracted_po_no=p_nos[0] if p_nos else prev_cls.extracted_po_no,
                extracted_invoice_no=i_nos[0] if i_nos else prev_cls.extracted_invoice_no,
                extracted_request_no=r_nos[0] if r_nos else prev_cls.extracted_request_no,
                extracted_supplier=supplier or prev_cls.extracted_supplier,
                matched_signals=tuple(matched.get(prev_cls.predicted_type, ())) or ("续页延续",),
                ambiguous=False,
                needs_manual_review=bool(dup_of),
                duplicate_of_page=dup_of,
                reason=f"识别为第 {prev_cls.page_no} 页（{prev_cls.predicted_type}）的续页",
            )
            classifications.append(cls)
            prev_cls = cls
            continue

        # 7. 正常单页分类（需达到置信阈值 >= 5）
        if top_score >= 5:
            conf = min(Decimal("0.9900"), Decimal("0.6000") + Decimal(top_score) * Decimal("0.0400"))
            cls = PageClassification(
                page_no=page.page_no,
                predicted_type=top_type,  # type: ignore[arg-type]
                confidence=conf,
                is_continuation=False,
                extracted_contract_no=c_nos[0] if c_nos else None,
                extracted_po_no=p_nos[0] if p_nos else None,
                extracted_invoice_no=i_nos[0] if i_nos else None,
                extracted_request_no=r_nos[0] if r_nos else None,
                extracted_supplier=supplier,
                matched_signals=tuple(matched[top_type]),
                ambiguous=False,
                needs_manual_review=bool(dup_of),
                duplicate_of_page=dup_of,
                reason=f"命中 {top_type} 特征（分值 {top_score}）" + (f"；与第 {dup_of} 页重复" if dup_of else ""),
            )
            classifications.append(cls)
            prev_cls = cls
            continue

        # 8. 弱信号/乱码无法分类 → 退避人工
        cls = PageClassification(
            page_no=page.page_no,
            predicted_type="unknown",
            confidence=Decimal("0.1500"),
            extracted_contract_no=c_nos[0] if c_nos else None,
            extracted_po_no=p_nos[0] if p_nos else None,
            extracted_invoice_no=i_nos[0] if i_nos else None,
            extracted_request_no=r_nos[0] if r_nos else None,
            extracted_supplier=supplier,
            matched_signals=tuple(matched.get(top_type, ())),
            ambiguous=True,
            needs_manual_review=True,
            duplicate_of_page=dup_of,
            reason=f"页面有效单据特征不足（最高分值 {top_score}），退避至人工分类",
        )
        classifications.append(cls)
        prev_cls = None

    # =========================================================================
    # 跨采购归组：基于 (contract_no, po_no, invoice_no, request_no) 传递闭包（Union-Find）
    # =========================================================================
    business_pages = [
        c for c in classifications
        if c.predicted_type in FIVE_DOC_TYPES and not c.ambiguous
    ]
    parent: dict[int, int] = {c.page_no: c.page_no for c in business_pages}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    token_owner: dict[str, int] = {}
    unassigned: list[int] = []
    keyed_pages: list[PageClassification] = []

    for c in business_pages:
        tokens: list[str] = []
        if c.extracted_contract_no:
            tokens.append("C:" + c.extracted_contract_no.upper())
        if c.extracted_po_no:
            tokens.append("P:" + c.extracted_po_no.upper())
        if c.extracted_invoice_no:
            tokens.append("I:" + c.extracted_invoice_no.upper())
        if c.extracted_request_no:
            tokens.append("R:" + c.extracted_request_no.upper())
        if not tokens:
            # 缺少任何可追溯业务编号 → 不猜测跨采购归属，划入未归组待人工核对
            unassigned.append(c.page_no)
            continue
        keyed_pages.append(c)
        for tok in tokens:
            if tok in token_owner:
                union(token_owner[tok], c.page_no)
            else:
                token_owner[tok] = c.page_no

    buckets: dict[int, list[PageClassification]] = defaultdict(list)
    for c in keyed_pages:
        buckets[find(c.page_no)].append(c)

    groups: list[DocumentGroup] = []
    for idx, root_page in enumerate(sorted(buckets), start=1):
        members = sorted(buckets[root_page], key=lambda x: x.page_no)
        c_set = sorted({m.extracted_contract_no for m in members if m.extracted_contract_no})
        p_set = sorted({m.extracted_po_no for m in members if m.extracted_po_no})
        s_set = sorted({m.extracted_supplier for m in members if m.extracted_supplier})
        pages_by_type: dict[str, tuple[int, ...]] = {}
        for dtype in FIVE_DOC_TYPES:
            p_list = tuple(m.page_no for m in members if m.predicted_type == dtype)
            if p_list:
                pages_by_type[dtype] = p_list
        missing = tuple(dt for dt in FIVE_DOC_TYPES if dt not in pages_by_type)
        conflicts: list[str] = []
        if len(c_set) > 1:
            conflicts.append(f"同组内出现多个合同编号：{', '.join(c_set)}")
        if len(s_set) > 1:
            conflicts.append(f"同组内出现多个供应商主体：{', '.join(s_set)}")
        dups_in_group = [m.page_no for m in members if m.duplicate_of_page is not None]
        if dups_in_group:
            conflicts.append(f"组内包含重复扫描页：{dups_in_group}")
        proc_key = c_set[0] if c_set else (p_set[0] if p_set else f"GROUP-{idx}")
        groups.append(
            DocumentGroup(
                group_id=f"GRP-{idx:02d}",
                procurement_key=proc_key,
                contract_no=c_set[0] if len(c_set) == 1 else (c_set[0] if c_set else None),
                po_no=p_set[0] if p_set else None,
                supplier=s_set[0] if s_set else None,
                pages_by_type=pages_by_type,
                all_pages=tuple(m.page_no for m in members),
                complete_five_docs=(len(missing) == 0 and not conflicts),
                missing_doc_types=missing,
                conflict_flags=tuple(conflicts),
                needs_manual_review=bool(conflicts or missing),
            )
        )

    ambiguous_pages = tuple(c.page_no for c in classifications if c.ambiguous)
    blank_pages = tuple(c.page_no for c in classifications if c.predicted_type == "blank_or_noise")
    dup_pages = tuple(c.page_no for c in classifications if c.duplicate_of_page is not None)
    unassigned_all = tuple(sorted(set(unassigned) | set(ambiguous_pages)))

    return PageSplitResult(
        source_filename=fname,
        total_pages=len(ordered),
        page_classifications=tuple(classifications),
        groups=tuple(groups),
        unassigned_pages=unassigned_all,
        ambiguous_pages=ambiguous_pages,
        blank_or_noise_pages=blank_pages,
        duplicate_pages=dup_pages,
        auto_approved=False,
    )


def evaluate_misrouting(
    result: PageSplitResult,
    gold: Sequence[PageGoldLabel],
    *,
    max_allowed_misroute_rate: Decimal = Decimal("0.0500"),
) -> MisroutingEvalMetrics:
    """定量评测混合扫描件拆页分类的错归率、歧义退避率与跨采购串组数（严格 Decimal）。"""
    pred_by_page = {c.page_no: c for c in result.page_classifications}
    page_to_group: dict[int, str] = {}
    for g in result.groups:
        for pno in g.all_pages:
            page_to_group[pno] = g.group_id

    expected_amb = 0
    abstained_amb = 0
    evaluable = 0
    classified_ok = 0
    misrouted = 0

    # 检查每个真实业务组被映射到的预测组集合，及每个预测组是否混入多个真实业务组（跨采购污染）
    gold_group_pages: dict[str, set[int]] = defaultdict(set)
    pred_group_gold_keys: dict[str, set[str]] = defaultdict(set)

    for g_label in gold:
        pred = pred_by_page.get(g_label.page_no)
        if g_label.expect_ambiguous:
            expected_amb += 1
            if pred is not None and pred.ambiguous and pred.needs_manual_review:
                abstained_amb += 1
            else:
                misrouted += 1
            continue

        evaluable += 1
        type_ok = pred is not None and pred.predicted_type == g_label.expected_type and not pred.ambiguous
        if type_ok:
            classified_ok += 1
        else:
            misrouted += 1

        if g_label.expected_group_key is not None:
            gold_group_pages[g_label.expected_group_key].add(g_label.page_no)
            pg = page_to_group.get(g_label.page_no)
            if pg is None:
                if type_ok:
                    misrouted += 1
            else:
                pred_group_gold_keys[pg].add(g_label.expected_group_key)

    contamination = sum(1 for keys in pred_group_gold_keys.values() if len(keys) > 1)
    # 统计完全精确匹配的真实采购组
    pred_group_pages = {g.group_id: set(g.all_pages) for g in result.groups}
    exact_groups = 0
    for _, expected_pages in gold_group_pages.items():
        if any(p_pages == expected_pages for p_pages in pred_group_pages.values()):
            exact_groups += 1

    total_pages = len(gold)
    denom = Decimal(total_pages) if total_pages > 0 else Decimal(1)
    rate = (Decimal(misrouted) / denom).quantize(Decimal("0.0001"))
    meets = (rate <= max_allowed_misroute_rate) and (contamination == 0)

    return MisroutingEvalMetrics(
        total_pages=total_pages,
        evaluable_non_ambiguous_pages=evaluable,
        classified_correct=classified_ok,
        misrouted_pages=misrouted,
        misroute_rate=rate,
        abstained_ambiguous_pages=abstained_amb,
        expected_ambiguous_pages=expected_amb,
        cross_procurement_contamination_count=contamination,
        groups_exact_match=exact_groups,
        total_expected_groups=len(gold_group_pages),
        max_allowed_misroute_rate=max_allowed_misroute_rate,
        meets_threshold=meets,
    )


__all__ = ["evaluate_misrouting", "parse_bundled_pages", "split_and_group"]
