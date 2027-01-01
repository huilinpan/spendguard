"""F 批（SG-62 至 SG-65）：合成账套、期初预检、试算平衡与凭证/总账回放纯确定性引擎。

硬约束：
1. 全部金额严格使用 Decimal / Money，禁止 float。
2. 仅已确认的期初余额与已过账（status='posted'）的凭证参与试算平衡与总账余额计算；
   草稿（draft）、待过账（reviewed）、已退回（rejected）及未过账反向凭证绝不改变余额。
3. 跨期冲销/更正归入新期间，绝不改变原期间历史已归档余额与试算平衡。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
import hashlib
import json
from typing import Any, Iterable

from ..contracts.accounting import (
    GLAccount,
    GLLedgerEvent,
    GLLedgerState,
    GLOpeningEvent,
    GLOpeningLine,
    GLPeriod,
    GLVoucherEvent,
    GLVoucherLine,
    GLVoucherRecord,
)
from ..contracts.money import Money, q2

D0 = Decimal("0.00")


def replay_ledger_state(events: Iterable[GLLedgerEvent]) -> GLLedgerState | None:
    """确定性重放单个合成账套的全部配置事件。"""
    ev_list = sorted(events, key=lambda e: e.version)
    if not ev_list:
        return None
    first = ev_list[0]
    if first.action != "create_ledger" or not first.name:
        raise ValueError("账套事件流首条必须为 create_ledger")
    name = first.name
    enabled = bool(first.enabled) if first.enabled is not None else False
    accounts: dict[str, GLAccount] = {}
    periods: dict[str, GLPeriod] = {}
    grants = {}
    for ev in ev_list[1:]:
        if ev.action == "set_enabled" and ev.enabled is not None:
            enabled = ev.enabled
        elif ev.action == "upsert_account" and ev.account is not None:
            accounts[ev.account.code] = ev.account
        elif ev.action == "add_period" and ev.period is not None:
            periods[ev.period.period] = ev.period
        elif ev.action == "set_period_status" and ev.period_key and ev.period_status:
            if ev.period_key in periods:
                periods[ev.period_key] = periods[ev.period_key].model_copy(update={"status": ev.period_status})
        elif ev.action == "set_grant" and ev.grant is not None:
            grants[ev.grant.actor] = ev.grant
    return GLLedgerState(
        ledger_id=first.ledger_id,
        name=name,
        base_currency="CNY",
        synthetic_only=True,
        enabled=enabled,
        version=ev_list[-1].version,
        accounts=accounts,
        periods=periods,
        grants=grants,
    )


def detect_account_cycle(accounts: dict[str, GLAccount], code: str, parent_code: str | None) -> bool:
    """检测科目父子层级是否形成环路（含自环）。"""
    if parent_code is None:
        return False
    if parent_code == code:
        return True
    seen = {code}
    cur: str | None = parent_code
    while cur is not None:
        if cur in seen:
            return True
        seen.add(cur)
        node = accounts.get(cur)
        cur = node.parent_code if node is not None else None
    return False


def find_overlapping_period(periods: dict[str, GLPeriod], candidate: GLPeriod) -> GLPeriod | None:
    """检测新会计期间与已有期间是否存在日期交叠。"""
    for existing in periods.values():
        if existing.period == candidate.period:
            return existing
        if candidate.start_date <= existing.end_date and existing.start_date <= candidate.end_date:
            return existing
    return None


def validate_opening_lines(
    ledger: GLLedgerState,
    *,
    period: str,
    as_of: date,
    lines: Iterable[GLOpeningLine],
    has_confirmed_opening: bool = False,
) -> dict[str, Any]:
    """预检合成期初：校验账套启用、期间、科目归属与启停、必选辅助维度、借贷平衡与唯一性。"""
    line_list = list(lines)
    issues: list[str] = []
    if not ledger.enabled:
        issues.append("合成账套尚未启用，禁止导入期初余额")
    if has_confirmed_opening:
        issues.append("该账套已存在已确认的期初版本，禁止重复导入，请通过调整凭证更正")
    per = ledger.periods.get(period)
    if per is None:
        issues.append(f"账套 {ledger.ledger_id} 不存在会计期间 {period}")
    else:
        if per.status != "open":
            issues.append(f"会计期间 {period} 已关闭，禁止录入期初")
        if not (per.start_date <= as_of <= per.end_date):
            issues.append(f"期初日期 {as_of} 不在会计期间 {period}（{per.start_date} 至 {per.end_date}）内")
    if not line_list:
        issues.append("期初明细至少包含两条平衡记录")

    total_debit = D0
    total_credit = D0
    for idx, ln in enumerate(line_list, start=1):
        acc = ledger.accounts.get(ln.account_code)
        if acc is None:
            issues.append(f"第 {idx} 行科目 {ln.account_code} 不属于账套 {ledger.ledger_id}（禁止跨账套引用）")
        elif not acc.active:
            issues.append(f"第 {idx} 行科目 {ln.account_code}（{acc.name}）已停用，禁止新记账")
        else:
            for dim in acc.required_dims:
                if not getattr(ln, dim, None):
                    issues.append(f"第 {idx} 行科目 {ln.account_code}（{acc.name}）缺少必选核算维度 {dim}")
        if ln.side == "debit":
            total_debit = q2(total_debit + ln.amount.amount)
        else:
            total_credit = q2(total_credit + ln.amount.amount)

    diff = q2(total_debit - total_credit)
    balanced = diff == D0 and total_debit > D0
    if diff != D0:
        issues.append(f"期初借贷不平衡：借方 {total_debit:.2f}、贷方 {total_credit:.2f}、差额 {abs(diff):.2f}")

    payload = {
        "ledger_id": ledger.ledger_id,
        "ledger_version": ledger.version,
        "period": period,
        "as_of": as_of.isoformat(),
        "lines": [ln.model_dump(mode="json") for ln in line_list],
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return {
        "ok": len(issues) == 0,
        "balanced": balanced,
        "total_debit": format(total_debit, ".2f"),
        "total_credit": format(total_credit, ".2f"),
        "diff": format(abs(diff), ".2f"),
        "line_count": len(line_list),
        "digest": digest,
        "issues": issues,
    }


def validate_voucher_lines(
    ledger: GLLedgerState,
    *,
    period: str,
    voucher_date: date,
    lines: Iterable[GLVoucherLine],
) -> tuple[list[str], Decimal]:
    """校验凭证分录：账套启用、期间开放与日期边界、科目归属与启停、必选维度、借贷平衡。"""
    line_list = list(lines)
    issues: list[str] = []
    if not ledger.enabled:
        issues.append("合成账套未启用或已关闭过账入口")
    per = ledger.periods.get(period)
    if per is None:
        issues.append(f"账套 {ledger.ledger_id} 不存在会计期间 {period}")
    else:
        if per.status != "open":
            issues.append(f"会计期间 {period} 已关闭，禁止制单或过账")
        if not (per.start_date <= voucher_date <= per.end_date):
            issues.append(f"凭证日期 {voucher_date} 超出会计期间 {period}（{per.start_date} 至 {per.end_date}）边界")
    if len(line_list) < 2:
        issues.append("凭证至少包含 2 条分录")
    if len({ln.line_no for ln in line_list}) != len(line_list):
        issues.append("同一凭证内分录行号必须唯一")

    total_debit = D0
    total_credit = D0
    for ln in line_list:
        acc = ledger.accounts.get(ln.account_code)
        if acc is None:
            issues.append(f"第 {ln.line_no} 行科目 {ln.account_code} 不属于账套 {ledger.ledger_id}")
        elif not acc.active:
            issues.append(f"第 {ln.line_no} 行科目 {ln.account_code}（{acc.name}）已停用，禁止新记账")
        else:
            for dim in acc.required_dims:
                if not getattr(ln, dim, None):
                    issues.append(f"第 {ln.line_no} 行科目 {ln.account_code}（{acc.name}）缺少必选核算维度 {dim}")
        total_debit = q2(total_debit + ln.debit)
        total_credit = q2(total_credit + ln.credit)

    if total_debit != total_credit:
        issues.append(f"凭证借贷不平：借方 {total_debit:.2f}、贷方 {total_credit:.2f}、差额 {abs(total_debit - total_credit):.2f}")
    elif total_debit <= D0:
        issues.append("凭证合计金额须大于 0.00")
    return issues, total_debit


def bind_reversal_lines(
    original: GLVoucherRecord,
    vouchers: dict[str, GLVoucherRecord],
    lines: tuple[GLVoucherLine, ...],
    *,
    full: bool,
) -> tuple[GLVoucherLine, ...]:
    """按原行累计已过账冲销和本次申请。草稿之间不预占，过账时重新计算。"""
    if len({ln.line_no for ln in original.lines}) != len(original.lines):
        raise ValueError("原凭证行号不唯一，无法确认冲销归属")

    def key(ln: GLVoucherLine, *, inverse: bool = False):
        debit = ln.credit > D0 if inverse else ln.debit > D0
        return ln.account_code, debit, ln.currency, ln.counterparty, ln.department, ln.project

    candidates = defaultdict(list)
    remaining = {}
    for ln in original.lines:
        candidates[key(ln)].append(ln.line_no)
        remaining[ln.line_no] = ln.debit + ln.credit

    def consume(batch: tuple[GLVoucherLine, ...], complete: bool) -> tuple[GLVoucherLine, ...]:
        bound = []
        for ln in batch:
            choices = candidates[key(ln, inverse=True)]
            number = ln.original_line_no
            if number is None:
                # 旧版全额冲销由服务端逐行生成，原行号原样保留。
                if complete and ln.line_no in choices:
                    number = ln.line_no
                elif len(choices) == 1:
                    number = choices[0]
                else:
                    raise ValueError(f"冲销第 {ln.line_no} 行无法唯一匹配原分录，请核对维度并指定原行号")
            if number not in choices:
                raise ValueError(f"冲销第 {ln.line_no} 行与原分录 {number} 的科目、方向或核算维度不符")
            amount = ln.debit + ln.credit
            if amount > remaining[number]:
                raise ValueError(f"原分录 {number} 剩余可冲 {remaining[number]:.2f}，本行申请 {amount:.2f}")
            remaining[number] = q2(remaining[number] - amount)
            bound.append(ln.model_copy(update={"original_line_no": number}))
        if complete and any(remaining.values()):
            raise ValueError("全额冲销须覆盖所有原分录")
        return tuple(bound)

    if full and original.reversal_voucher_ids:
        raise ValueError("原凭证已有已过账冲销，禁止再次全额冲销")
    for vid in original.reversal_voucher_ids:
        previous = vouchers[vid]
        consume(previous.lines, previous.correction_kind == "reversal")
    return consume(lines, full)


def replay_openings(events: Iterable[GLOpeningEvent]) -> dict[str, Any]:
    """重放期初事件，分离待双人确认与已确认不可变期初版本。"""
    pending: dict[str, GLOpeningEvent] = {}
    confirmed: GLOpeningEvent | None = None
    for ev in sorted(events, key=lambda e: e.version):
        if ev.action == "submit":
            pending[ev.opening_id] = ev
        elif ev.action == "confirm":
            pending.pop(ev.opening_id, None)
            confirmed = ev
    return {"pending": pending, "confirmed": confirmed}


def replay_vouchers(events: Iterable[GLVoucherEvent]) -> dict[str, GLVoucherRecord]:
    """重放凭证事件流，汇总每张凭证状态与已过账冲销净额（草稿与未过账反向绝不冲减原凭证净额）。"""
    by_vid: dict[str, dict[str, Any]] = {}
    for ev in sorted(events, key=lambda e: e.version):
        if ev.action == "create_draft":
            by_vid[ev.voucher_id] = {
                "voucher_id": ev.voucher_id,
                "voucher_no": None,
                "ledger_id": ev.ledger_id,
                "period": ev.period,
                "voucher_date": ev.voucher_date,
                "status": "draft",
                "coa_version": ev.coa_version,
                "source_event_key": ev.source_event_key,
                "source_version": ev.source_version,
                "correction_kind": ev.correction_kind,
                "reverses_voucher_id": ev.reverses_voucher_id,
                "replaces_voucher_id": ev.replaces_voucher_id,
                "lines": ev.lines,
                "total_amount": ev.total_amount,
                "preparer": ev.actor,
                "reviewer": None,
                "poster": None,
                "last_version": ev.version,
                "reference": ev.reference,
                "note": ev.note,
            }
        elif ev.voucher_id in by_vid:
            cur = by_vid[ev.voucher_id]
            cur["last_version"] = ev.version
            if ev.action == "review_approve":
                cur["status"] = "reviewed"
                cur["reviewer"] = ev.actor
            elif ev.action == "review_reject":
                cur["status"] = "rejected"
                cur["reviewer"] = ev.actor
            elif ev.action == "post":
                cur["status"] = "posted"
                cur["poster"] = ev.actor
                if ev.reverses_voucher_id and ev.lines:
                    # 旧草稿在过账时可能首次写入已核实的原行号。
                    cur["lines"] = ev.lines
                cur["voucher_no"] = ev.voucher_no

    # 仅已过账的反向/部分冲销凭证计入原凭证的 posted_reversed_amount
    rev_totals: dict[str, Decimal] = defaultdict(lambda: D0)
    rev_ids: dict[str, list[str]] = defaultdict(list)
    for rec in by_vid.values():
        if rec["status"] == "posted" and rec["reverses_voucher_id"]:
            orig_id = rec["reverses_voucher_id"]
            rev_totals[orig_id] = q2(rev_totals[orig_id] + rec["total_amount"].amount)
            rev_ids[orig_id].append(rec["voucher_id"])

    out: dict[str, GLVoucherRecord] = {}
    for vid, rec in by_vid.items():
        rev_amt = rev_totals.get(vid, D0)
        net_amt = q2(max(D0, rec["total_amount"].amount - rev_amt))
        out[vid] = GLVoucherRecord(
            **rec,
            posted_reversed_amount=Money.of(rev_amt),
            net_amount=Money.of(net_amt),
            reversal_voucher_ids=tuple(rev_ids.get(vid, ())),
        )
    return out


def build_trial_balance(
    ledger: GLLedgerState,
    opening: GLOpeningEvent | None,
    vouchers: dict[str, GLVoucherRecord],
    *,
    period: str | None = None,
    as_of: date | None = None,
) -> dict[str, Any]:
    """计算科目余额表与试算平衡（仅计入已确认期初与已过账凭证；按期间或截止日精确隔离跨期更正）。"""
    # 排序期间，用于判断 period 之前（形成本期期初）与 period 当期（形成本期发生额）
    ordered_periods = sorted(ledger.periods.values(), key=lambda p: (p.start_date, p.period))
    target_per = ledger.periods.get(period) if period else None

    open_dr: dict[str, Decimal] = defaultdict(lambda: D0)
    open_cr: dict[str, Decimal] = defaultdict(lambda: D0)
    per_dr: dict[str, Decimal] = defaultdict(lambda: D0)
    per_cr: dict[str, Decimal] = defaultdict(lambda: D0)

    def _in_cutoff(v_period: str, v_date: date) -> str:
        """返回 'opening'（早于目标期间）、'current'（目标期间内或无期间限制）或 'excluded'（晚于截止）。"""
        if as_of is not None and v_date > as_of:
            return "excluded"
        if target_per is not None:
            vp = ledger.periods.get(v_period)
            if vp is None:
                return "excluded"
            if vp.start_date > target_per.start_date:
                return "excluded"
            if vp.start_date < target_per.start_date:
                return "opening"
            return "current"
        return "current"

    # 1. 已确认期初余额（草稿/待二次确认期初绝不进入余额）
    ok_opening = opening is not None
    if opening is not None:
        if as_of is not None and opening.as_of > as_of:
            ok_opening = False
        if target_per is not None:
            op_per = ledger.periods.get(opening.period)
            if op_per is None or op_per.start_date > target_per.start_date:
                ok_opening = False
        if ok_opening:
            for ln in opening.lines:
                if ln.side == "debit":
                    open_dr[ln.account_code] = q2(open_dr[ln.account_code] + ln.amount.amount)
                else:
                    open_cr[ln.account_code] = q2(open_cr[ln.account_code] + ln.amount.amount)

    # 2. 仅已过账凭证计入余额
    posted_count = 0
    for v in vouchers.values():
        if v.status != "posted":
            continue
        bucket = _in_cutoff(v.period, v.voucher_date)
        if bucket == "excluded":
            continue
        posted_count += 1
        for ln in v.lines:
            if bucket == "opening":
                open_dr[ln.account_code] = q2(open_dr[ln.account_code] + ln.debit)
                open_cr[ln.account_code] = q2(open_cr[ln.account_code] + ln.credit)
            else:
                per_dr[ln.account_code] = q2(per_dr[ln.account_code] + ln.debit)
                per_cr[ln.account_code] = q2(per_cr[ln.account_code] + ln.credit)

    rows: list[dict[str, Any]] = []
    tot_open_dr = tot_open_cr = tot_per_dr = tot_per_cr = tot_end_dr = tot_end_cr = D0
    for code in sorted(ledger.accounts):
        acc = ledger.accounts[code]
        odr, ocr = open_dr[code], open_cr[code]
        pdr, pcr = per_dr[code], per_cr[code]
        cum_dr = q2(odr + pdr)
        cum_cr = q2(ocr + pcr)
        if cum_dr >= cum_cr:
            edr, ecr = q2(cum_dr - cum_cr), D0
        else:
            edr, ecr = D0, q2(cum_cr - cum_dr)
        net_signed = q2(cum_dr - cum_cr) if acc.normal_side == "debit" else q2(cum_cr - cum_dr)
        tot_open_dr = q2(tot_open_dr + odr)
        tot_open_cr = q2(tot_open_cr + ocr)
        tot_per_dr = q2(tot_per_dr + pdr)
        tot_per_cr = q2(tot_per_cr + pcr)
        tot_end_dr = q2(tot_end_dr + edr)
        tot_end_cr = q2(tot_end_cr + ecr)
        rows.append(
            {
                "account_code": code,
                "account_name": acc.name,
                "category": acc.category,
                "normal_side": acc.normal_side,
                "active": acc.active,
                "opening_debit": format(odr, ".2f"),
                "opening_credit": format(ocr, ".2f"),
                "period_debit": format(pdr, ".2f"),
                "period_credit": format(pcr, ".2f"),
                "ending_debit": format(edr, ".2f"),
                "ending_credit": format(ecr, ".2f"),
                "ending_normal_balance": format(net_signed, ".2f"),
            }
        )

    opening_balanced = tot_open_dr == tot_open_cr
    period_balanced = tot_per_dr == tot_per_cr
    ending_balanced = tot_end_dr == tot_end_cr
    return {
        "ledger_id": ledger.ledger_id,
        "ledger_name": ledger.name,
        "synthetic_only": True,
        "enabled": ledger.enabled,
        "period": period,
        "as_of": as_of.isoformat() if as_of else None,
        "has_confirmed_opening": ok_opening,
        "posted_voucher_count": posted_count,
        "opening_balanced": opening_balanced,
        "period_balanced": period_balanced,
        "ending_balanced": ending_balanced,
        "balanced": opening_balanced and period_balanced and ending_balanced,
        "totals": {
            "opening_debit": format(tot_open_dr, ".2f"),
            "opening_credit": format(tot_open_cr, ".2f"),
            "period_debit": format(tot_per_dr, ".2f"),
            "period_credit": format(tot_per_cr, ".2f"),
            "ending_debit": format(tot_end_dr, ".2f"),
            "ending_credit": format(tot_end_cr, ".2f"),
        },
        "periods_ordered": [p.period for p in ordered_periods],
        "accounts": rows,
    }


def build_ledger_replay(
    ledger: GLLedgerState,
    opening: GLOpeningEvent | None,
    vouchers: dict[str, GLVoucherRecord],
    *,
    period: str | None = None,
    as_of: date | None = None,
    account_code: str | None = None,
    source_event_key: str | None = None,
    voucher_no: str | None = None,
) -> dict[str, Any]:
    """按科目、来源、凭证号及期间回放合成总账明细与试算平衡。"""
    tb = build_trial_balance(ledger, opening, vouchers, period=period, as_of=as_of)
    target_per = ledger.periods.get(period) if period else None

    entries: list[dict[str, Any]] = []
    for v in sorted(vouchers.values(), key=lambda x: (x.period, x.voucher_date, x.voucher_no or "", x.voucher_id)):
        if v.status != "posted":
            continue
        if as_of is not None and v.voucher_date > as_of:
            continue
        if target_per is not None and v.period != target_per.period:
            continue
        if source_event_key and v.source_event_key != source_event_key:
            continue
        if voucher_no and v.voucher_no != voucher_no:
            continue
        for ln in v.lines:
            if account_code and ln.account_code != account_code:
                continue
            entries.append(
                {
                    "voucher_id": v.voucher_id,
                    "voucher_no": v.voucher_no,
                    "period": v.period,
                    "voucher_date": v.voucher_date.isoformat(),
                    "correction_kind": v.correction_kind,
                    "reverses_voucher_id": v.reverses_voucher_id,
                    "replaces_voucher_id": v.replaces_voucher_id,
                    "source_event_key": v.source_event_key,
                    "source_version": v.source_version,
                    "line_no": ln.line_no,
                    "original_line_no": ln.original_line_no,
                    "account_code": ln.account_code,
                    "account_name": ledger.accounts[ln.account_code].name if ln.account_code in ledger.accounts else "",
                    "debit": format(ln.debit, ".2f"),
                    "credit": format(ln.credit, ".2f"),
                    "counterparty": ln.counterparty,
                    "department": ln.department,
                    "project": ln.project,
                    "summary": ln.summary,
                    "voucher_original_amount": format(v.total_amount.amount, ".2f"),
                    "voucher_posted_reversed_amount": format(v.posted_reversed_amount.amount, ".2f"),
                    "voucher_net_amount": format(v.net_amount.amount, ".2f"),
                }
            )

    matched_vouchers = [
        v.model_dump(mode="json")
        for v in sorted(vouchers.values(), key=lambda x: (x.period, x.voucher_date, x.voucher_id))
        if (not period or v.period == period)
        and (as_of is None or v.voucher_date <= as_of)
        and (not source_event_key or v.source_event_key == source_event_key)
        and (not voucher_no or v.voucher_no == voucher_no)
        and (not account_code or any(ln.account_code == account_code for ln in v.lines))
    ]
    return {
        "ledger_id": ledger.ledger_id,
        "synthetic_only": True,
        "filters": {
            "period": period,
            "as_of": as_of.isoformat() if as_of else None,
            "account_code": account_code,
            "source_event_key": source_event_key,
            "voucher_no": voucher_no,
        },
        "trial_balance": tb,
        "detail_entries": entries,
        "vouchers": matched_vouchers,
    }


__all__ = [
    "bind_reversal_lines",
    "build_ledger_replay",
    "build_trial_balance",
    "detect_account_cycle",
    "find_overlapping_period",
    "replay_ledger_state",
    "replay_openings",
    "replay_vouchers",
    "validate_opening_lines",
    "validate_voucher_lines",
]
