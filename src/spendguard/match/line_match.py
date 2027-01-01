"""SG-54：五单逐行匹配与部分履约确定性核对引擎。

原则：
- 纯函数、全 Decimal 计算。
- 绝不把行号（line_no）相同当作唯一凭据；优先使用稳定行标识（line_id / po_line_id）与唯一物料编码（sku），同时校验单位一致性。
- 支持分批验收、退货、拒收与历史消耗追踪，禁止同一收货行被重复消耗。
- 保持原有单行/缺开票行场景与冻结评测集 100% 兼容。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
import unicodedata
from typing import TYPE_CHECKING

from ..contracts import Disposition, DocumentSet, Finding, LineItem, ReceiptLine, Severity, q2
from .anomaly import AnomalyCode, spec

if TYPE_CHECKING:
    from .engine import MatchConfig


def _norm_key(value: str | None) -> str:
    if not value:
        return ""
    return unicodedata.normalize("NFKC", value).strip().upper()


def _norm_unit(value: str | None) -> str:
    if not value:
        return ""
    return unicodedata.normalize("NFKC", value).strip().lower()


def _norm_desc(value: str | None) -> str:
    if not value:
        return ""
    return "".join(unicodedata.normalize("NFKC", value).split()).lower()


@dataclass(frozen=True)
class LineMatchSummary:
    findings: tuple[Finding, ...]
    expected_partial_amount: Decimal | None
    mapping_status: str  # "checked" | "partial" | "manual"
    mapping_reason: str


def _mk_qty(
    *,
    field_path: str,
    message: str,
    expected: str | None = None,
    actual: str | None = None,
    delta: str | None = None,
    disposition: Disposition | None = None,
    evidence: tuple[str, ...] = (),
) -> Finding:
    s = spec(AnomalyCode.QTY_MISMATCH)
    return Finding(
        code=AnomalyCode.QTY_MISMATCH.value,
        severity=Severity.BLOCK,
        disposition=disposition or s.disposition,
        field_path=field_path,
        expected=expected,
        actual=actual,
        delta=delta,
        evidence=evidence,
        message=message,
    )


def _legacy_single_line_without_keys(ds: DocumentSet) -> bool:
    """兼容旧版 demo 单行无 sku/line_id 场景（不把多行无键场景误放过）。"""
    receipts = ds.all_goods_receipts()
    if len(ds.purchase_order.line_items) != 1 or len(receipts) != 1:
        return False
    gr_lines = receipts[0].lines
    inv_lines = ds.invoice.line_items
    if len(gr_lines) != 1 or len(inv_lines) > 1:
        return False
    po_ln = ds.purchase_order.line_items[0]
    gr_ln = gr_lines[0]
    inv_ln = inv_lines[0] if inv_lines else None
    has_any_id_or_sku_or_unit = any(
        [
            po_ln.line_id, po_ln.sku, po_ln.unit,
            gr_ln.line_id, gr_ln.po_line_id, gr_ln.sku, gr_ln.unit,
            inv_ln.line_id if inv_ln else None,
            inv_ln.po_line_id if inv_ln else None,
            inv_ln.sku if inv_ln else None,
            inv_ln.unit if inv_ln else None,
        ]
    )
    if has_any_id_or_sku_or_unit:
        return False
    po_desc = _norm_desc(po_ln.description)
    inv_desc = _norm_desc(inv_ln.description) if inv_ln else ""
    gr_desc = _norm_desc(gr_ln.description)
    if po_desc and inv_desc and po_desc != inv_desc:
        return False
    if po_desc and gr_desc and po_desc != gr_desc:
        return False
    return True


def analyze_lines(ds: DocumentSet, cfg: MatchConfig) -> LineMatchSummary:
    receipts = ds.all_goods_receipts()
    if not receipts:
        if ds.allow_partial_fulfillment:
            reason = "已启用分批履约但缺少本批收货明细，不能确定本次可付数量，须人工复核"
            finding = _mk_qty(
                field_path="goods_receipt.lines", message=reason, expected="本批可核验收货行",
                actual="无", disposition=Disposition.MANUAL, evidence=(ds.purchase_order.po_no,),
            )
            return LineMatchSummary((finding,), None, "manual", reason)
        return LineMatchSummary((), None, "checked", "")

    po_lines = ds.purchase_order.line_items
    inv_lines = ds.invoice.line_items
    tol = cfg.qty_tolerance

    po_total = sum((li.quantity for li in po_lines), Decimal("0"))
    gr_total = sum((gr.total_accepted for gr in receipts), Decimal("0"))
    inv_total = sum((li.quantity for li in inv_lines), Decimal("0"))

    # Legacy single-line demo compatibility when no stable identifiers exist on any doc
    if _legacy_single_line_without_keys(ds) and not ds.prior_fulfillments and not ds.allow_partial_fulfillment:
        findings: list[Finding] = []
        if abs(gr_total - po_total) > tol:
            findings.append(_mk_qty(
                field_path="goods_receipt.lines[].qty_accepted",
                expected=str(po_total),
                actual=str(gr_total),
                delta=str(gr_total - po_total),
                message=f"数量不一致：实收 {gr_total}，订单 {po_total}",
            ))
        if inv_lines and abs(inv_total - po_total) > tol:
            findings.append(_mk_qty(
                field_path="invoice.line_items[].quantity",
                expected=str(po_total),
                actual=str(inv_total),
                delta=str(inv_total - po_total),
                message=f"数量不一致：开票 {inv_total}，订单 {po_total}",
            ))
        return LineMatchSummary(tuple(findings), None, "checked", "")

    gr_issues: list[str] = []
    inv_issues: list[str] = []
    gr_manual = False
    inv_manual = False
    gr_evidence: list[str] = []
    inv_evidence: list[str] = []
    if ds.allow_partial_fulfillment and not inv_lines:
        inv_manual = True
        inv_issues.append("分批履约缺少发票明细，无法按未消耗收货行确认本次开票金额，须人工复核")
        inv_evidence.append(ds.invoice.invoice_no)

    # 1. Duplicate checks within PO, GRs, and Invoice
    po_nos = [li.line_no for li in po_lines]
    if len(set(po_nos)) != len(po_nos):
        gr_issues.append("订单存在重复行号")
        gr_manual = True

    seen_po_ids: set[str] = set()
    po_by_id: dict[str, LineItem] = {}
    po_by_sku_list: dict[str, list[LineItem]] = defaultdict(list)
    po_key_by_idx: dict[int, str] = {}
    po_line_by_key: dict[str, LineItem] = {}
    po_mapping_issues: list[str] = []

    for idx, li in enumerate(po_lines):
        lid = _norm_key(li.line_id)
        sku = _norm_key(li.sku)
        if lid:
            if lid in seen_po_ids:
                po_mapping_issues.append(f"订单行标识 {li.line_id} 重复")
            seen_po_ids.add(lid)
            po_by_id[lid] = li
        if sku:
            po_by_sku_list[sku].append(li)
        if lid:
            key = f"ID:{lid}"
        elif sku:
            key = f"SKU:{sku}"
        else:
            key = f"UNMAPPED:PO#{li.line_no}"
            po_mapping_issues.append(f"订单第 {li.line_no} 行缺少稳定行标识或物料编码，不能仅按行号匹配")
        po_key_by_idx[idx] = key
        po_line_by_key[key] = li

    # Unique SKU lookup (only unambiguous when a SKU appears on exactly one PO line)
    po_by_unique_sku: dict[str, str] = {}
    for sku, items in po_by_sku_list.items():
        if len(items) == 1:
            idx = po_lines.index(items[0])
            po_by_unique_sku[sku] = po_key_by_idx[idx]
        else:
            # Multiple PO lines share same SKU: every one MUST have a distinct line_id
            for item in items:
                if not _norm_key(item.line_id):
                    po_mapping_issues.append(f"订单物料 {sku} 存在多行但缺少唯一 line_id")
                    break

    if po_mapping_issues:
        gr_issues.extend(po_mapping_issues)
        gr_manual = True

    # Check duplicate GR numbers and duplicate receipt line_ids / line_nos
    seen_gr_nos: set[str] = set()
    seen_gr_line_ids: set[str] = set()
    for gr in receipts:
        gno = _norm_key(gr.gr_no)
        if gno in seen_gr_nos:
            gr_issues.append(f"收货单 {gr.gr_no} 重复出现，同一收货行不能重复消耗")
            gr_manual = True
            gr_evidence.append(gr.gr_no)
        seen_gr_nos.add(gno)
        lnos = [ln.line_no for ln in gr.lines]
        if len(set(lnos)) != len(lnos):
            gr_issues.append(f"收货单 {gr.gr_no} 存在重复行号")
            gr_manual = True
        for ln in gr.lines:
            if ln.line_id:
                rlid = _norm_key(ln.line_id)
                if rlid in seen_gr_line_ids:
                    gr_issues.append(f"收货行标识 {ln.line_id} 重复出现，禁止重复消耗")
                    gr_manual = True
                    gr_evidence.append(f"{gr.gr_no}:{ln.line_id}")
                seen_gr_line_ids.add(rlid)

    inv_nos = [li.line_no for li in inv_lines]
    if len(set(inv_nos)) != len(inv_nos):
        inv_issues.append("发票存在重复行号")
        inv_manual = True

    def resolve_po_key(
        *,
        doc_label: str,
        line_no: int,
        po_line_id: str | None,
        line_id: str | None,
        sku: str | None,
        unit: str | None,
        desc: str,
    ) -> tuple[str | None, str | None]:
        """Resolve a GR or Invoice line to a unique PO line key without trusting line_no alone."""
        ref_id = _norm_key(po_line_id)
        if not ref_id and line_id and _norm_key(line_id) in po_by_id:
            ref_id = _norm_key(line_id)
        nsku = _norm_key(sku)
        po_key: str | None = None

        if ref_id:
            if ref_id not in po_by_id:
                return None, f"{doc_label}第 {line_no} 行引用了未知订单行 {po_line_id or line_id}"
            target = po_by_id[ref_id]
            po_key = f"ID:{ref_id}"
            target_sku = _norm_key(target.sku)
            if nsku and target_sku and nsku != target_sku:
                return None, f"{doc_label}第 {line_no} 行标识 {ref_id} 对应物料 {target.sku}，但单据物料为 {sku}"
        elif nsku:
            if nsku in po_by_unique_sku:
                po_key = po_by_unique_sku[nsku]
            elif nsku in po_by_sku_list:
                return None, f"{doc_label}第 {line_no} 行物料 {sku} 对应多条订单行，缺少 po_line_id 无法唯一定位"
            else:
                return None, f"{doc_label}第 {line_no} 行物料 {sku} 不在订单明细中"
        else:
            return None, f"{doc_label}第 {line_no} 行缺少稳定行标识与物料编码（不能仅以行号匹配），须人工确认"

        target = po_line_by_key[po_key]
        p_unit = _norm_unit(target.unit)
        d_unit = _norm_unit(unit)
        if p_unit and d_unit and p_unit != d_unit:
            return po_key, f"{doc_label}行 {target.line_id or target.sku} 单位不一致：订单 {target.unit}，{doc_label} {unit}"
        if (p_unit and not d_unit) or (not p_unit and d_unit):
            return po_key, f"{doc_label}行 {target.line_id or target.sku} 缺少对等计量单位（订单 {target.unit or '无'} / {doc_label} {unit or '无'}），须人工确认"
        # Description conflict check on single-key lines if no SKU was provided
        if not nsku and _norm_desc(target.description) and _norm_desc(desc) and _norm_desc(target.description) != _norm_desc(desc):
            return po_key, f"{doc_label}行 {target.line_id or target.sku} 名称不一致：订单 {target.description}，{doc_label} {desc}"
        return po_key, None

    # 2. Index prior fulfillments by receipt line key
    prior_by_rkey: dict[str, Decimal] = defaultdict(Decimal)
    prior_matched_rkeys: dict[str, str] = {}
    for pf in ds.prior_fulfillments:
        if pf.request_no and pf.request_no == ds.payment_request.request_no:
            continue
        prior_by_rkey[_norm_key(pf.receipt_line_key)] += pf.quantity

    # 3. Map every receipt line and compute available unconsumed qty per PO line
    gr_accepted_by_po: dict[str, Decimal] = defaultdict(Decimal)
    gr_available_by_po: dict[str, Decimal] = defaultdict(Decimal)
    consumed_attached_by_po: dict[str, Decimal] = defaultdict(Decimal)

    for gr in receipts:
        for ln in gr.lines:
            po_key, err = resolve_po_key(
                doc_label=f"收货单 {gr.gr_no} ",
                line_no=ln.line_no,
                po_line_id=ln.po_line_id,
                line_id=None,  # Receipt line_id identifies the receipt line itself, never implicitly PO line_id
                sku=ln.sku,
                unit=ln.unit,
                desc=ln.description,
            )
            if err:
                gr_issues.append(err)
                gr_manual = True
                gr_evidence.append(f"{gr.gr_no}#L{ln.line_no}")
            if po_key is None:
                continue

            # Identify receipt line consumption keys
            candidates = [f"{gr.gr_no}#L{ln.line_no}"]
            if ln.line_id:
                candidates.extend([f"{gr.gr_no}:{ln.line_id}", ln.line_id])
            consumed = Decimal("0")
            matched_keys: list[str] = []
            for cand in candidates:
                nk = _norm_key(cand)
                if nk in prior_by_rkey and nk not in matched_keys:
                    consumed += prior_by_rkey[nk]
                    matched_keys.append(nk)
                    if nk in prior_matched_rkeys:
                        gr_manual = True
                        gr_issues.append(f"历史收货行 {cand} 匹配多行，须人工复核")
                    prior_matched_rkeys[nk] = po_key

            accepted = ln.qty_accepted
            if consumed > accepted + tol:
                gr_issues.append(
                    f"收货行 {gr.gr_no}:{ln.line_id or f'L{ln.line_no}'} 已被历史消耗 {consumed}，超过净合格数 {accepted}"
                )
                gr_manual = True
                gr_evidence.append(f"{gr.gr_no}:{ln.line_id or f'L{ln.line_no}'}")
            avail = max(Decimal("0"), accepted - consumed)
            gr_accepted_by_po[po_key] += accepted
            gr_available_by_po[po_key] += avail
            consumed_attached_by_po[po_key] += consumed

    # Account for external prior fulfillments (whose receipts are not re-attached in this batch)
    consumed_external_by_po: dict[str, Decimal] = defaultdict(Decimal)
    for pf in ds.prior_fulfillments:
        if pf.request_no and pf.request_no == ds.payment_request.request_no:
            continue
        attached = prior_matched_rkeys.get(_norm_key(pf.receipt_line_key))
        if attached and not pf.po_line_key:
            continue
        nk = _norm_key(pf.po_line_key)
        candidates = {k for k in (f"ID:{nk}", po_by_unique_sku.get(nk), nk)
                      if k and k in po_line_by_key and not k.startswith("UNMAPPED:")}
        if len(candidates) != 1 or (attached and attached not in candidates):
            gr_issues.append(f"历史收货行 {pf.receipt_line_key} 与订单行 {pf.po_line_key or '缺失'} "
                             "无法唯一对应，须人工复核")
            gr_manual = True
            gr_evidence.append(pf.receipt_line_key)
        elif not attached:
            consumed_external_by_po[candidates.pop()] += pf.quantity

    # 4. Map every invoice line
    inv_qty_by_po: dict[str, Decimal] = defaultdict(Decimal)
    for li in inv_lines:
        po_key, err = resolve_po_key(
            doc_label="发票",
            line_no=li.line_no,
            po_line_id=li.po_line_id,
            line_id=li.line_id,
            sku=li.sku,
            unit=li.unit,
            desc=li.description,
        )
        if err:
            inv_issues.append(err)
            inv_manual = True
            inv_evidence.append(f"INV#L{li.line_no}")
        if po_key is None:
            continue
        inv_qty_by_po[po_key] += li.quantity

    # 5. Per-line comparison against PO and available unconsumed receipts
    line_gr_diffs: list[str] = []
    line_inv_diffs: list[str] = []
    expected_partial_amt = Decimal("0.00")

    for idx, po_ln in enumerate(po_lines):
        po_key = po_key_by_idx[idx]
        if po_key.startswith("UNMAPPED:"):
            continue
        label = po_ln.line_id or po_ln.sku or f"L{po_ln.line_no}"
        po_q = po_ln.quantity
        batch_acc = gr_accepted_by_po.get(po_key, Decimal("0"))
        batch_avail = gr_available_by_po.get(po_key, Decimal("0"))
        prior_att = consumed_attached_by_po.get(po_key, Decimal("0"))
        prior_ext = consumed_external_by_po.get(po_key, Decimal("0"))
        cum_received = batch_acc + prior_ext
        inv_q = inv_qty_by_po.get(po_key, Decimal("0"))
        cum_billed = prior_att + prior_ext + inv_q

        if ds.allow_partial_fulfillment:
            if cum_received - po_q > tol:
                line_gr_diffs.append(f"{label} 累计净合格 {cum_received} 超过订单 {po_q}")
                gr_evidence.append(label)
            if inv_lines:
                if inv_q - batch_avail > tol:
                    if prior_att > 0:
                        line_inv_diffs.append(
                            f"{label} 开票 {inv_q} 超过未消耗实收 {batch_avail}（历史已消耗 {prior_att}，同一收货行不能重复消耗）"
                        )
                        inv_manual = True
                    else:
                        line_inv_diffs.append(f"{label} 开票 {inv_q} 超过本批净合格实收 {batch_avail}")
                    inv_evidence.append(label)
                elif cum_billed - po_q > tol:
                    line_inv_diffs.append(f"{label} 累计开票 {cum_billed} 超过订单 {po_q}")
                    inv_evidence.append(label)
                # 18 digits of unit price × 12 of quantity plus headroom for the batch.
                # Keep all fractional digits until the single q2 below.
                with localcontext() as ctx:
                    ctx.prec = max(ctx.prec, 40)
                    expected_partial_amt = po_ln.unit_price.amount.fma(inv_q, expected_partial_amt)
        else:
            if abs(cum_received - po_q) > tol:
                line_gr_diffs.append(f"{label} 实收净合格 {cum_received} ≠ 订单 {po_q}")
                gr_evidence.append(label)
            if inv_lines:
                if abs(inv_q - po_q) > tol:
                    line_inv_diffs.append(f"{label} 开票 {inv_q} ≠ 订单 {po_q}")
                    inv_evidence.append(label)
                elif prior_att > 0 and inv_q - batch_avail > tol:
                    line_inv_diffs.append(
                        f"{label} 开票 {inv_q} 超过未消耗实收 {batch_avail}（历史已消耗 {prior_att}，同一收货行不能重复消耗）"
                    )
                    inv_manual = True
                    inv_evidence.append(label)

    # 6. Build deterministic Findings preserving legacy field paths & wording
    findings: list[Finding] = []
    all_gr_notes = [*gr_issues, *line_gr_diffs]
    gr_agg_mismatch = (not ds.allow_partial_fulfillment) and (abs(gr_total - po_total) > tol)
    if gr_agg_mismatch or all_gr_notes:
        detail = "；".join(all_gr_notes)
        if gr_agg_mismatch:
            msg = f"数量不一致：实收 {gr_total}，订单 {po_total}"
            if detail:
                msg += f"（{detail}）"
            findings.append(_mk_qty(
                field_path="goods_receipt.lines[].qty_accepted",
                expected=str(po_total),
                actual=str(gr_total),
                delta=str(gr_total - po_total),
                disposition=Disposition.MANUAL if gr_manual else None,
                evidence=tuple(dict.fromkeys(gr_evidence)),
                message=msg,
            ))
        else:
            findings.append(_mk_qty(
                field_path="goods_receipt.lines[].qty_accepted",
                expected=str(po_total),
                actual=str(gr_total),
                delta=str(gr_total - po_total),
                disposition=Disposition.MANUAL if gr_manual else None,
                evidence=tuple(dict.fromkeys(gr_evidence)),
                message=f"逐行数量或收货映射异常：{detail}",
            ))

    all_inv_notes = [*inv_issues, *line_inv_diffs]
    inv_agg_mismatch = bool(inv_lines) and (not ds.allow_partial_fulfillment) and (abs(inv_total - po_total) > tol)
    if inv_agg_mismatch or all_inv_notes:
        detail = "；".join(all_inv_notes)
        if inv_agg_mismatch:
            msg = f"数量不一致：开票 {inv_total}，订单 {po_total}"
            if detail:
                msg += f"（{detail}）"
            findings.append(_mk_qty(
                field_path="invoice.line_items[].quantity",
                expected=str(po_total),
                actual=str(inv_total),
                delta=str(inv_total - po_total),
                disposition=Disposition.MANUAL if inv_manual else None,
                evidence=tuple(dict.fromkeys(inv_evidence)),
                message=msg,
            ))
        else:
            findings.append(_mk_qty(
                field_path="invoice.line_items[].quantity",
                expected=str(po_total),
                actual=str(inv_total),
                delta=str(inv_total - po_total),
                disposition=Disposition.MANUAL if (inv_manual or (inv_total == po_total and bool(line_inv_diffs))) else None,
                evidence=tuple(dict.fromkeys(inv_evidence)),
                message=f"逐行开票数量或映射异常：{detail}",
            ))

    partial_amt = (
        q2(expected_partial_amt)
        if ds.allow_partial_fulfillment and inv_lines and not po_mapping_issues and not inv_issues
        else None
    )
    mapping_status = "manual" if (po_mapping_issues or gr_manual or inv_manual) else "checked"
    mapping_reason = "；".join(po_mapping_issues or gr_issues or inv_issues)
    return LineMatchSummary(tuple(findings), partial_amt, mapping_status, mapping_reason)
