"""企业未结项（open_item）与银行流水（bank_entry）幂等导入和存储（SG-08 · V2.1）。

硬约束：
1. 严格按企业 owner 隔离；访客返回 403。
2. 重复导入完全一致的未结项或银行流水无副作用（幂等跳过，不递增冗余记录）。
3. 同来源键（未结项）或同 (账户, 流水号)（银行流水）出现内容冲突时，整批拒绝（409），绝不覆盖原记录。
4. 缺失稳定银行流水号（bank_txn_id 为空）时，转入 pending_identity 人工待核实队列，绝不静默去重或进入自动对账池。
"""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import date
from decimal import Decimal, InvalidOperation
import io
import secrets
from typing import Any

from ..contracts import Money, q2
from ..contracts.reconciliation import (
    Allocation,
    AllocationBook,
    BankEntry,
    BankEntryBook,
    CandidateDecision,
    MatchCandidate,
    OpenItem,
    OpenItemBook,
    ReconciliationDecisionBook,
)
from ..match.reconciliation import build_match_candidates
from ..contracts.money import exact_amount, require_cny
from ..contracts.treasury_v52 import quantize_currency
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_open_items (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
    """CREATE TABLE IF NOT EXISTS sg_bank_entries (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
    """CREATE TABLE IF NOT EXISTS sg_recon_decisions (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
    """CREATE TABLE IF NOT EXISTS sg_allocations (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)

BANK_CSV_HEADER = "账户,银行流水号,方向,交易日,金额,对方户名,附言"
OPEN_ITEM_CSV_HEADER = "方向,来源类型,来源编号,合同号,交易对方,原金额,开单日,到期日,备注"


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("往来未结项与银行流水仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_open_items(q, owner: str) -> OpenItemBook:
    rows = q(
        "SELECT version,body FROM sg_open_items WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    items = tuple(OpenItem.model_validate_json(body) for _, body in rows)
    return OpenItemBook(version=rows[-1][0] if rows else 0, items=items)


def _load_bank_entries(q, owner: str) -> BankEntryBook:
    rows = q(
        "SELECT version,body FROM sg_bank_entries WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    entries = tuple(BankEntry.model_validate_json(body) for _, body in rows)
    return BankEntryBook(version=rows[-1][0] if rows else 0, entries=entries)


def _load_decisions(q, owner: str) -> ReconciliationDecisionBook:
    rows = q(
        "SELECT version,body FROM sg_recon_decisions WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    decisions = tuple(CandidateDecision.model_validate_json(body) for _, body in rows)
    return ReconciliationDecisionBook(version=rows[-1][0] if rows else 0, decisions=decisions)


def _load_allocations(q, owner: str) -> AllocationBook:
    rows = q(
        "SELECT version,body FROM sg_allocations WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    allocations = tuple(Allocation.model_validate_json(body) for _, body in rows)
    from .invoices import credits
    return AllocationBook(version=rows[-1][0] if rows else 0, allocations=allocations, credits=credits(q, owner))


def read_open_items(space) -> OpenItemBook:
    _company(space)
    with space.db.transaction() as q:
        return _load_open_items(q, space.owner)


def read_bank_entries(space) -> BankEntryBook:
    _company(space)
    with space.db.transaction() as q:
        return _load_bank_entries(q, space.owner)


def read_decisions(space) -> ReconciliationDecisionBook:
    _company(space)
    with space.db.transaction() as q:
        return _load_decisions(q, space.owner)


def read_allocations(space) -> AllocationBook:
    _company(space)
    with space.db.transaction() as q:
        return _load_allocations(q, space.owner)


def view_open_items(
    book: OpenItemBook,
    *,
    summary: dict[str, Any] | None = None,
    alloc_book: AllocationBook | None = None,
) -> dict[str, Any]:
    alloc = alloc_book or AllocationBook(version=0)
    rem_payable = Decimal("0.00")
    rem_receivable = Decimal("0.00")
    rendered = []
    for i in book.items:
        require_cny(i.original_amount.currency)
        used = alloc.item_allocated(i.item_id)
        rem = q2(i.original_amount.amount - used - alloc.item_credit(i.item_id))
        if i.direction == "payable":
            rem_payable = q2(rem_payable + rem)
        else:
            rem_receivable = q2(rem_receivable + rem)
        rendered.append({
            "item_id": i.item_id,
            "counterparty": i.counterparty,
            "direction": i.direction,
            "source_type": i.source_type,
            "source_ref": i.source_ref,
            "contract_no": i.contract_no,
            "original_amount": format(i.original_amount.amount, ".2f"),
            "allocated_amount": format(used, ".2f"),
            "credited_amount": format(alloc.item_credit(i.item_id), ".2f"),
            "currency": i.original_amount.currency,
            "remaining_amount": format(rem, ".2f"),
            "settled": rem == Decimal("0.00"),
            "due_on": i.due_on.isoformat(),
            "issued_on": i.issued_on.isoformat(),
            "batch_id": i.batch_id,
            "note": i.note,
        })
    return {
        "version": book.version,
        "allocation_version": alloc.version,
        "payable_total": format(book.total_by_direction("payable"), ".2f"),
        "receivable_total": format(book.total_by_direction("receivable"), ".2f"),
        "payable_remaining": format(rem_payable, ".2f"),
        "receivable_remaining": format(rem_receivable, ".2f"),
        "count": len(book.items),
        "summary": summary,
        "items": rendered,
    }


def view_bank_entries(
    book: BankEntryBook,
    *,
    summary: dict[str, Any] | None = None,
    alloc_book: AllocationBook | None = None,
) -> dict[str, Any]:
    alloc = alloc_book or AllocationBook(version=0)
    matchable = book.matchable_entries()
    for entry in book.entries:
        require_cny(entry.amount.currency)
    manual = book.manual_review_entries()
    outflow = q2(sum((e.amount.amount for e in matchable if e.direction == "outflow"), Decimal("0.00")))
    inflow = q2(sum((e.amount.amount for e in matchable if e.direction == "inflow"), Decimal("0.00")))
    rendered = []
    for e in book.entries:
        used = alloc.bank_allocated(e.entry_id) if e.status == "imported" else Decimal("0.00")
        rem = q2(e.amount.amount - used) if e.status == "imported" else e.amount.amount
        rendered.append({
            "entry_id": e.entry_id,
            "account_label": e.account_label,
            "bank_txn_id": e.bank_txn_id,
            "direction": e.direction,
            "booked_on": e.booked_on.isoformat(),
            "amount": format(e.amount.amount, ".2f"),
            "allocated_amount": format(used, ".2f"),
            "remaining_amount": format(rem, ".2f"),
            "settled": e.status == "imported" and rem == Decimal("0.00"),
            "currency": e.amount.currency,
            "counterparty": e.counterparty,
            "memo": e.memo,
            "batch_id": e.batch_id,
            "status": e.status,
            "review_reason": e.review_reason,
        })
    return {
        "version": book.version,
        "allocation_version": alloc.version,
        "imported_count": len(matchable),
        "manual_review_count": len(manual),
        "outflow_total": format(outflow, ".2f"),
        "inflow_total": format(inflow, ".2f"),
        "summary": summary,
        "entries": rendered,
    }


def get_open_items_view(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        return view_open_items(_load_open_items(q, space.owner), alloc_book=_load_allocations(q, space.owner))


def get_bank_entries_view(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        return view_bank_entries(_load_bank_entries(q, space.owner), alloc_book=_load_allocations(q, space.owner))


def _parse_iso_day(raw: str, label: str) -> date:
    try:
        parsed = date.fromisoformat(raw.strip())
        if parsed.isoformat() == raw.strip():
            return parsed
    except ValueError:
        pass
    raise WorkspaceError(f"{label}请使用 YYYY-MM-DD 格式")


def _parse_pos_money(raw: str, currency: str, label: str) -> Money:
    try:
        val = exact_amount(Decimal(raw.strip()))
    except (InvalidOperation, ValueError) as exc:
        raise WorkspaceError(f"{label}金额须为有效金额且最多两位小数") from exc
    if val <= 0:
        raise WorkspaceError(f"{label}金额须为正数")
    try:
        if quantize_currency(val, currency) != val:
            raise WorkspaceError(f"{label}金额不符合 {currency} 最小记账单位")
    except ValueError as exc:
        raise WorkspaceError(f"{label}币种无效") from exc
    return Money(amount=val, currency=currency)


def parse_bank_csv(csv_text: str, *, batch_id: str, currency: str = "CNY") -> list[BankEntry]:
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff"), newline=""), strict=True)
    header = next(reader, None)
    if header != BANK_CSV_HEADER.split(","):
        raise WorkspaceError(f"银行流水 CSV 表头不匹配，应为：{BANK_CSV_HEADER}")
    dir_map = {"支出": "outflow", "扣款": "outflow", "outflow": "outflow", "收入": "inflow", "回款": "inflow", "inflow": "inflow"}
    entries: list[BankEntry] = []
    for row in reader:
        if not row or not any(cell.strip() for cell in row):
            continue
        cells = [c.strip() for c in row]
        if len(cells) != 7:
            raise WorkspaceError(f"第 {reader.line_num} 行列数不为 7")
        account, txn_id, raw_dir, booked, amt, counterparty, memo = cells
        direction = dir_map.get(raw_dir)
        if not direction:
            raise WorkspaceError(f"第 {reader.line_num} 行方向无效（支持 支出/收入 或 outflow/inflow）")
        clean_txn = txn_id or None
        status = "imported" if clean_txn else "pending_identity"
        reason = "" if clean_txn else "缺少稳定银行流水号（bank_txn_id），已转人工核实，未进入自动对账池"
        try:
            entries.append(
                BankEntry(
                    account_label=account,
                    bank_txn_id=clean_txn,
                    direction=direction,  # type: ignore[arg-type]
                    booked_on=_parse_iso_day(booked, f"第 {reader.line_num} 行交易日"),
                    amount=_parse_pos_money(amt, currency, f"第 {reader.line_num} 行"),
                    counterparty=counterparty,
                    memo=memo,
                    batch_id=batch_id,
                    status=status,  # type: ignore[arg-type]
                    review_reason=reason,
                )
            )
        except ValueError as exc:
            raise WorkspaceError(f"第 {reader.line_num} 行流水数据无效：{exc}") from exc
    return entries


def parse_open_item_csv(csv_text: str, *, batch_id: str, currency: str = "CNY") -> list[OpenItem]:
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff"), newline=""), strict=True)
    header = next(reader, None)
    if header != OPEN_ITEM_CSV_HEADER.split(","):
        raise WorkspaceError(f"未结项 CSV 表头不匹配，应为：{OPEN_ITEM_CSV_HEADER}")
    dir_map = {"应付": "payable", "payable": "payable", "应收": "receivable", "receivable": "receivable"}
    src_map = {
        "付款申请": "payment_request", "payment_request": "payment_request",
        "发票": "invoice", "invoice": "invoice",
        "合同节点": "contract_node", "contract_node": "contract_node",
        "手工": "manual", "manual": "manual",
    }
    items: list[OpenItem] = []
    for row in reader:
        if not row or not any(cell.strip() for cell in row):
            continue
        cells = [c.strip() for c in row]
        if len(cells) != 9:
            raise WorkspaceError(f"第 {reader.line_num} 行列数不为 9")
        raw_dir, raw_src, source_ref, contract_no, counterparty, amt, issued, due, note = cells
        direction = dir_map.get(raw_dir)
        if not direction:
            raise WorkspaceError(f"第 {reader.line_num} 行方向无效（支持 应付/应收 或 payable/receivable）")
        source_type = src_map.get(raw_src)
        if not source_type:
            raise WorkspaceError(f"第 {reader.line_num} 行来源类型无效")
        try:
            items.append(
                OpenItem(
                    counterparty=counterparty,
                    direction=direction,  # type: ignore[arg-type]
                    source_type=source_type,  # type: ignore[arg-type]
                    source_ref=source_ref,
                    contract_no=contract_no or None,
                    original_amount=_parse_pos_money(amt, currency, f"第 {reader.line_num} 行"),
                    issued_on=_parse_iso_day(issued, f"第 {reader.line_num} 行开单日"),
                    due_on=_parse_iso_day(due, f"第 {reader.line_num} 行到期日"),
                    batch_id=batch_id,
                    note=note,
                )
            )
        except ValueError as exc:
            raise WorkspaceError(f"第 {reader.line_num} 行未结项数据无效：{exc}") from exc
    return items


def _legacy_source_row(row):
    """旧版把扩展来源拼入附言。仅用原格式比对，绝不猜测或重写原始字段。"""
    tags = []
    if row.external_source_system:
        tags.append("src=" + row.external_source_system)
    if row.source_ref_ext:
        tags.append("ext=" + row.source_ref_ext)
    if not tags:
        return None
    field = "note" if isinstance(row, OpenItem) else "memo"
    text = (getattr(row, field) + " [" + ";".join(tags) + "]").strip()
    return row.model_copy(update={field: text, "external_source_system": None, "source_ref_ext": None})


def plan_import(q, owner, book, candidates):
    """两种入口共用同一批次校验。只计算待追加记录，不在预检期间写入。"""
    if isinstance(book, OpenItemBook):
        from .invoices import check_import
        check_import(q, owner, candidates, book.items)
        known = book.by_source()
        pending = Counter()
    else:
        from .treasury import check_currencies
        check_currencies(q, owner, [(e.account_label, e.amount.currency) for e in candidates])
        known = book.by_stable_key()
        pending = Counter((e.batch_id, e.content_digest()) for e in book.manual_review_entries())

    additions = []
    manual_count = 0
    for index, row in enumerate(candidates, 1):
        is_item = isinstance(row, OpenItem)
        key = row.source_key if is_item else row.stable_key
        if key is None:
            # 仅消耗该批次过去已登记的次数。当前文件内同额的两条均须保留。
            manual_key = (row.batch_id, row.content_digest())
            if pending[manual_key] > 0:
                pending[manual_key] -= 1
                continue
            legacy = _legacy_source_row(row)
            if legacy and pending[(row.batch_id, legacy.content_digest())] > 0:
                pending[(row.batch_id, legacy.content_digest())] -= 1
                continue
            manual_count += 1
        elif key in known:
            if known[key].semantic_signature() != row.semantic_signature():
                previous = known[key]
                legacy = _legacy_source_row(row)
                if (legacy and legacy.semantic_signature() == previous.semantic_signature()
                        and (not is_item or previous.note == legacy.note)):
                    continue
                label = "未结项来源" if is_item else "银行流水"
                error = WorkspaceError(f"第 {index} 条{label}与批次内或已有记录内容冲突，禁止覆盖", 409)
                error.row_no = index
                error.field = "source_ref" if is_item else "bank_txn_id"
                raise error
            continue
        else:
            known[key] = row
        additions.append(row)
    return additions, len(candidates) - len(additions), manual_count


def import_open_items(space, body, *, preview=False) -> dict[str, Any]:
    """幂等导入应收/应付未结项（支持结构化或 CSV）。同来源内容一致跳过，内容冲突整批拒绝（409）。"""
    _company(space)
    candidates: list[OpenItem] = []
    if getattr(body, "csv_text", None):
        candidates.extend(parse_open_item_csv(body.csv_text, batch_id=body.batch_id, currency=body.currency))
    for idx, item in enumerate(body.items, start=1):
        try:
            candidates.append(
                OpenItem(
                    counterparty=item.counterparty,
                    direction=item.direction,
                    source_type=item.source_type,
                    source_ref=item.source_ref,
                    contract_no=item.contract_no,
                    original_amount=_parse_pos_money(item.original_amount, item.currency, f"第 {idx} 条未结项"),
                    due_on=item.due_on,
                    issued_on=item.issued_on,
                    batch_id=body.batch_id,
                    note=item.note,
                )
            )
        except ValueError as exc:
            raise WorkspaceError(f"第 {idx} 条未结项校验失败：{exc}") from exc

    if not candidates:
        raise WorkspaceError("请提供至少一条未结项记录或有效 CSV 内容")

    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_open_items(q, space.owner)
        if body.version is not None and book.version != body.version:
            raise WorkspaceError("未结项台账版本已更新，请刷新后重试", 409)
        to_insert, dup_count, _ = plan_import(q, space.owner, book, candidates)

        if preview:
            return dict(preview=True, version=book.version, batch_id=body.batch_id,
                        would_import=len(to_insert), duplicate_count=dup_count, manual_review_count=0)
        version = book.version
        for item in to_insert:
            version += 1
            added = q(
                "INSERT INTO sg_open_items(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
                (space.owner, version, item.model_dump_json()),
            )
            if not added.rowcount:
                raise WorkspaceError("未结项台账并发更新冲突，请重试", 409)

        updated = _load_open_items(q, space.owner)
        alloc_book = _load_allocations(q, space.owner)
        summary = {
            "batch_id": body.batch_id,
            "version": updated.version,
            "imported_count": len(to_insert),
            "duplicate_count": dup_count,
            "manual_review_count": 0,
            "total_count": len(updated.items),
        }
        return view_open_items(updated, summary=summary, alloc_book=alloc_book)


def import_bank_entries(space, body, *, preview=False) -> dict[str, Any]:
    """幂等导入银行流水（支持结构化或 CSV）。同流水号冲突拒绝，缺流水号转人工队列。"""
    _company(space)
    candidates: list[BankEntry] = []
    if body.csv_text:
        candidates.extend(parse_bank_csv(body.csv_text, batch_id=body.batch_id, currency=body.currency))
    for idx, row in enumerate(body.entries, start=1):
        clean_id = (row.bank_txn_id or "").strip() or None
        status = "imported" if clean_id else "pending_identity"
        reason = "" if clean_id else "缺少稳定银行流水号（bank_txn_id），已转人工核实，未进入自动对账池"
        try:
            candidates.append(
                BankEntry(
                    account_label=row.account_label,
                    bank_txn_id=clean_id,
                    direction=row.direction,
                    booked_on=row.booked_on,
                    amount=_parse_pos_money(row.amount, row.currency, f"第 {idx} 条银行流水"),
                    counterparty=row.counterparty,
                    memo=row.memo,
                    batch_id=body.batch_id,
                    status=status,  # type: ignore[arg-type]
                    review_reason=reason,
                )
            )
        except ValueError as exc:
            raise WorkspaceError(f"第 {idx} 条银行流水校验失败：{exc}") from exc

    if not candidates:
        raise WorkspaceError("请提供至少一条银行流水或有效 CSV 内容")

    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_bank_entries(q, space.owner)
        if body.version is not None and book.version != body.version:
            raise WorkspaceError("银行流水台账版本已更新，请刷新后重试", 409)
        to_insert, dup_count, manual_count = plan_import(q, space.owner, book, candidates)

        if preview:
            return dict(preview=True, version=book.version, batch_id=body.batch_id,
                        would_import=len(to_insert)-manual_count, duplicate_count=dup_count,
                        manual_review_count=manual_count)
        version = book.version
        for entry in to_insert:
            version += 1
            added = q(
                "INSERT INTO sg_bank_entries(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
                (space.owner, version, entry.model_dump_json()),
            )
            if not added.rowcount:
                raise WorkspaceError("银行流水台账并发更新冲突，请重试", 409)

        updated = _load_bank_entries(q, space.owner)
        alloc_book = _load_allocations(q, space.owner)
        summary = {
            "batch_id": body.batch_id,
            "version": updated.version,
            "imported_count": len(to_insert) - manual_count,
            "duplicate_count": dup_count,
            "manual_review_count": manual_count,
            "total_count": len(updated.entries),
        }
        return view_bank_entries(updated, summary=summary, alloc_book=alloc_book)


def _view_candidates(
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    dec_book: ReconciliationDecisionBook,
    candidates: tuple[MatchCandidate, ...],
    *,
    window_days: int,
    duplicate: bool = False,
    last_decision: CandidateDecision | None = None,
) -> dict[str, Any]:
    banks_by_id = {e.entry_id: e for e in bank_book.entries}
    items_by_id = {i.item_id: i for i in open_book.items}
    by_kind: dict[str, int] = {}
    for c in candidates:
        by_kind[c.kind] = by_kind.get(c.kind, 0) + 1
    out_candidates = []
    for c in candidates:
        out_candidates.append({
            "candidate_id": c.candidate_id,
            "kind": c.kind,
            "direction": c.direction,
            "bank_entry_ids": list(c.bank_entry_ids),
            "open_item_ids": list(c.open_item_ids),
            "legs": [
                {
                    "bank_entry_id": l.bank_entry_id,
                    "open_item_id": l.open_item_id,
                    "suggested_amount": format(l.suggested_amount.amount, ".2f"),
                    "currency": l.suggested_amount.currency,
                }
                for l in c.legs
            ],
            "bank_summaries": [
                {
                    "entry_id": bid,
                    "account_label": banks_by_id[bid].account_label,
                    "bank_txn_id": banks_by_id[bid].bank_txn_id,
                    "booked_on": banks_by_id[bid].booked_on.isoformat(),
                    "counterparty": banks_by_id[bid].counterparty,
                    "amount": format(banks_by_id[bid].amount.amount, ".2f"),
                    "memo": banks_by_id[bid].memo,
                }
                for bid in c.bank_entry_ids
                if bid in banks_by_id
            ],
            "item_summaries": [
                {
                    "item_id": iid,
                    "source_type": items_by_id[iid].source_type,
                    "source_ref": items_by_id[iid].source_ref,
                    "contract_no": items_by_id[iid].contract_no,
                    "counterparty": items_by_id[iid].counterparty,
                    "original_amount": format(items_by_id[iid].original_amount.amount, ".2f"),
                    "due_on": items_by_id[iid].due_on.isoformat(),
                }
                for iid in c.open_item_ids
                if iid in items_by_id
            ],
            "total_bank_amount": format(c.total_bank_amount.amount, ".2f"),
            "total_item_amount": format(c.total_item_amount.amount, ".2f"),
            "currency": c.total_bank_amount.currency,
            "score": c.score,
            "confidence": c.confidence,
            "auto_post_allowed": c.auto_post_allowed,
            "ambiguity_flag": c.ambiguity_flag,
            "ambiguity_reason": c.ambiguity_reason,
            "reasons": list(c.reasons),
            "status": c.status,
            "decision_by": c.decision_by,
            "decision_ref": c.decision_ref,
            "decision_note": c.decision_note,
            "decided_on": c.decided_on.isoformat() if c.decided_on else None,
        })
    return {
        "decision_version": dec_book.version,
        "open_item_version": open_book.version,
        "bank_entry_version": bank_book.version,
        "window_days": window_days,
        "total_candidates": len(candidates),
        "pending_count": sum(1 for c in candidates if c.status == "pending"),
        "confirmed_count": sum(1 for c in candidates if c.status == "confirmed"),
        "rejected_count": sum(1 for c in candidates if c.status == "rejected"),
        "ambiguous_count": sum(1 for c in candidates if c.ambiguity_flag),
        "pending_identity_bank_count": len(bank_book.manual_review_entries()),
        "by_kind": by_kind,
        "duplicate": duplicate,
        "last_decision": last_decision.model_dump(mode="json") if last_decision else None,
        "candidates": out_candidates,
        "decisions": [d.model_dump(mode="json") for d in dec_book.decisions],
    }


def list_candidates(space, *, window_days: int = 30, remaining_only: bool = False) -> dict[str, Any]:
    """生成并返回当前企业的确定性对账候选（绝不自动入账）。"""
    _company(space)
    if not 1 <= window_days <= 365:
        raise WorkspaceError("匹配日期窗口须在 1 至 365 天之间", 400)
    with space.db.transaction() as q:
        open_book = _load_open_items(q, space.owner)
        bank_book = _load_bank_entries(q, space.owner)
        dec_book = _load_decisions(q, space.owner)
        alloc_book = _load_allocations(q, space.owner)
        from .treasury import _load_transfers
        bank_book = _load_transfers(q, space.owner).external_entries(bank_book)
    bank_rem = alloc_book.bank_remaining_map(bank_book) if remaining_only else None
    item_rem = alloc_book.item_remaining_map(open_book) if remaining_only else None
    candidates = build_match_candidates(
        open_book, bank_book, decisions=dec_book,
        bank_remaining=bank_rem, item_remaining=item_rem, window_days=window_days,
    )
    return _view_candidates(open_book, bank_book, dec_book, candidates, window_days=window_days)


def _compatible_dir(bank_dir: str, item_dir: str) -> bool:
    return (bank_dir == "outflow" and item_dir == "payable") or (
        bank_dir == "inflow" and item_dir == "receivable"
    )


def _insert_allocations_in_tx(
    q,
    owner: str,
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    alloc_book: AllocationBook,
    legs: list[tuple[str, str, Money]],
    *,
    reviewer: str,
    reference: str,
    decided_on: date,
    evidence_note: str,
    candidate_id: str | None = None,
    idempotency_key: str | None = None,
) -> list[Allocation]:
    """在同一数据库事务内验证两端剩余余额并原子追加 Allocation 记录。"""
    from .treasury import _load_transfers
    transfers = _load_transfers(q, owner)
    unavailable = transfers.active_bank_entry_ids() | transfers.through(decided_on).active_bank_entry_ids()
    for tr in transfers.events:
        if tr.kind == "reverse" and tr.transfer_date > decided_on:
            unavailable.update([tr.outflow_bank_entry_id, tr.inflow_bank_entry_id])
    if any(bid in unavailable for bid, _, _ in legs):
        raise WorkspaceError("该流水已用于内部调拨，不能同时核销往来", 409)
    banks_by_id = {e.entry_id: e for e in bank_book.entries}
    items_by_id = {i.item_id: i for i in open_book.items}
    need_bank: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    need_item: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    for bid, iid, money in legs:
        bank = banks_by_id.get(bid)
        if bank is None:
            raise WorkspaceError(f"未找到银行流水 {bid}", 404)
        if bank.status != "imported" or bank.stable_key is None:
            raise WorkspaceError(f"银行流水 {bid} 缺少稳定标识处于待人工核实状态，禁止核销", 409)
        item = items_by_id.get(iid)
        if item is None:
            raise WorkspaceError(f"未找到未结项 {iid}", 404)
        if not _compatible_dir(bank.direction, item.direction):
            raise WorkspaceError(f"银行流水 {bid} 方向（{bank.direction}）与未结项 {iid} 方向（{item.direction}）不兼容", 400)
        if bank.amount.currency != item.original_amount.currency or money.currency != bank.amount.currency:
            raise WorkspaceError("核销币种必须与银行流水及未结项一致", 400)
        need_bank[bid] = q2(need_bank[bid] + money.amount)
        need_item[iid] = q2(need_item[iid] + money.amount)

    for bid in sorted(need_bank):
        avail = banks_by_id[bid].amount.amount - alloc_book.peak_usage(decided_on, bank_id=bid)
        if need_bank[bid] > avail:
            raise WorkspaceError(
                f"银行流水 {bid} 剩余可核销金额不足（剩余 ¥{avail:.2f}，本次申请 ¥{need_bank[bid]:.2f}），禁止超额核销",
                409,
            )
    for iid in sorted(need_item):
        avail = items_by_id[iid].original_amount.amount - alloc_book.peak_usage(decided_on, item_id=iid)
        if need_item[iid] > avail:
            raise WorkspaceError(
                f"未结项 {iid} 剩余未结金额不足（剩余 ¥{avail:.2f}，本次申请 ¥{need_item[iid]:.2f}），禁止超额核销",
                409,
            )

    planned = [reference] if len(legs) == 1 else [f"{reference}#{n}" for n in range(1, len(legs) + 1)]
    if any(len(ref) > 64 for ref in planned) or (idempotency_key and len(idempotency_key) > 128):
        raise WorkspaceError("生成的核销凭据号或幂等键过长，请缩短后重试")
    if alloc_book.used_references().intersection(planned):
        raise WorkspaceError("核销凭据号已存在，请填写唯一凭据号", 409)
    if idempotency_key and idempotency_key in alloc_book.by_idempotency_key():
        raise WorkspaceError("核销幂等键已绑定其他操作", 409)
    batch_id = "ALB-" + secrets.token_hex(6)
    version = alloc_book.version
    created: list[Allocation] = []
    for idx, (bid, iid, money) in enumerate(legs, start=1):
        rec_ref = reference if len(legs) == 1 else f"{reference}#{idx}"
        alloc = Allocation(
            kind="allocate",
            bank_entry_id=bid,
            open_item_id=iid,
            amount=money,
            candidate_id=candidate_id,
            batch_id=batch_id,
            reviewer=reviewer,
            reference=rec_ref,
            decided_on=decided_on,
            evidence_note=evidence_note,
            idempotency_key=idempotency_key,
        )
        version += 1
        added = q(
            "INSERT INTO sg_allocations(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (owner, version, alloc.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("核销台账并发更新冲突，请刷新后重试", 409)
        created.append(alloc)
    return created


def decide_candidate(space, body, *, window_days: int = 30) -> dict[str, Any]:
    """人工确认或拒绝一条对账候选；确认时在同一事务原子写入核销分配并校验两端剩余额度。"""
    _company(space)
    if not 1 <= window_days <= 365:
        raise WorkspaceError("匹配日期窗口须在 1 至 365 天之间", 400)
    decided_on = body.decided_on or date.today()
    with space.db.transaction() as q:
        _lock(q, space)
        open_book = _load_open_items(q, space.owner)
        bank_book = _load_bank_entries(q, space.owner)
        dec_book = _load_decisions(q, space.owner)
        alloc_book = _load_allocations(q, space.owner)
        from .treasury import _load_transfers
        bank_book = _load_transfers(q, space.owner).external_entries(bank_book)

        if body.idempotency_key:
            prev = dec_book.by_idempotency_key().get(body.idempotency_key)
            if prev is not None:
                if prev.candidate_id == body.candidate_id and prev.action == body.action:
                    cands = build_match_candidates(open_book, bank_book, decisions=dec_book, window_days=window_days)
                    return _view_candidates(
                        open_book, bank_book, dec_book, cands,
                        window_days=window_days, duplicate=True, last_decision=prev,
                    )
                raise WorkspaceError("幂等键已绑定其他对账候选或动作，禁止复用", 409)

        if dec_book.version != body.version:
            raise WorkspaceError("对账决定版本已更新，请刷新候选后再操作", 409)

        if body.reference in dec_book.used_references():
            raise WorkspaceError("复核凭据号已存在，请填写唯一凭据号", 409)

        cands = build_match_candidates(open_book, bank_book, decisions=dec_book, window_days=window_days)
        target = next((c for c in cands if c.candidate_id == body.candidate_id), None)
        bank_remaining = alloc_book.bank_remaining_map(bank_book)
        item_remaining = alloc_book.item_remaining_map(open_book)
        if target is None:
            # remaining_only 查询的候选由剩余额度派生，必须在锁内按相同口径复算。
            residual = build_match_candidates(
                open_book, bank_book, decisions=dec_book, window_days=window_days,
                bank_remaining=bank_remaining, item_remaining=item_remaining,
            )
            target = next((c for c in residual if c.candidate_id == body.candidate_id), None)
        if target is None:
            raise WorkspaceError("未找到指定对账候选，请刷新后重试", 404)
        if target.status != "pending":
            raise WorkspaceError("该对账候选已作出决定，不可重复提交", 409)

        if body.action == "confirm":
            used_banks = dec_book.confirmed_bank_ids()
            used_items = dec_book.confirmed_item_ids()
            if any(bid in used_banks and bank_remaining[bid] <= 0 for bid in target.bank_entry_ids):
                raise WorkspaceError("该候选涉及的银行流水已被其他确认记录占用，请刷新候选项", 409)
            if any(iid in used_items and item_remaining[iid] <= 0 for iid in target.open_item_ids):
                raise WorkspaceError("该候选涉及的未结项已被其他确认记录占用，请刷新候选项", 409)
            # 在同一事务原子追加核销记录并校验两端剩余余额，防超额
            _insert_allocations_in_tx(
                q,
                space.owner,
                open_book,
                bank_book,
                alloc_book,
                [(leg.bank_entry_id, leg.open_item_id, leg.suggested_amount) for leg in target.legs],
                reviewer=body.reviewer,
                reference=f"CD-{body.reference}",
                decided_on=decided_on,
                evidence_note=body.note or f"确认候选 {target.candidate_id}",
                candidate_id=target.candidate_id,
                idempotency_key=f"cand:{body.idempotency_key}" if body.idempotency_key else None,
            )

        record = CandidateDecision(
            candidate_id=target.candidate_id,
            action=body.action,
            kind=target.kind,
            bank_entry_ids=target.bank_entry_ids,
            open_item_ids=target.open_item_ids,
            legs=target.legs,
            reviewer=body.reviewer,
            reference=body.reference,
            decided_on=decided_on,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        next_ver = dec_book.version + 1
        added = q(
            "INSERT INTO sg_recon_decisions(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, record.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("对账决定并发冲突，请刷新后重试", 409)

        updated_dec = _load_decisions(q, space.owner)
        updated_cands = build_match_candidates(open_book, bank_book, decisions=updated_dec, window_days=window_days)
        return _view_candidates(
            open_book, bank_book, updated_dec, updated_cands,
            window_days=window_days, duplicate=False, last_decision=record,
        )


def view_allocations(
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    alloc_book: AllocationBook,
    *,
    duplicate: bool = False,
    last_created: list[Allocation] | None = None,
) -> dict[str, Any]:
    reversed_set = alloc_book.reversed_ids()
    bank_rem = alloc_book.bank_remaining_map(bank_book)
    item_rem = alloc_book.item_remaining_map(open_book)
    return {
        "version": alloc_book.version,
        "count": len(alloc_book.allocations),
        "active_count": sum(1 for a in alloc_book.allocations if a.kind == "allocate" and a.allocation_id not in reversed_set),
        "reversal_count": sum(1 for a in alloc_book.allocations if a.kind == "reverse"),
        "duplicate": duplicate,
        "last_created": [a.model_dump(mode="json") for a in (last_created or [])],
        "allocations": [
            {
                **a.model_dump(mode="json"),
                "amount": format(a.amount.amount, ".2f"),
                "currency": a.amount.currency,
                "is_reversed": a.allocation_id in reversed_set,
            }
            for a in alloc_book.allocations
        ],
        "bank_balances": [
            {
                "entry_id": e.entry_id,
                "bank_txn_id": e.bank_txn_id,
                "direction": e.direction,
                "counterparty": e.counterparty,
                "original_amount": format(e.amount.amount, ".2f"),
                "allocated_amount": format(alloc_book.bank_allocated(e.entry_id), ".2f"),
                "remaining_amount": format(bank_rem.get(e.entry_id, Decimal("0.00")), ".2f"),
                "settled": bank_rem.get(e.entry_id, Decimal("0.00")) == Decimal("0.00"),
            }
            for e in bank_book.matchable_entries()
        ],
        "item_balances": [
            {
                "item_id": i.item_id,
                "direction": i.direction,
                "source_ref": i.source_ref,
                "counterparty": i.counterparty,
                "original_amount": format(i.original_amount.amount, ".2f"),
                "allocated_amount": format(alloc_book.item_allocated(i.item_id), ".2f"),
                "credited_amount": format(alloc_book.item_credit(i.item_id), ".2f"),
                "remaining_amount": format(item_rem.get(i.item_id, Decimal("0.00")), ".2f"),
                "settled": item_rem.get(i.item_id, Decimal("0.00")) == Decimal("0.00"),
            }
            for i in open_book.items
        ],
    }


def get_allocations_view(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        return view_allocations(
            _load_open_items(q, space.owner),
            _load_bank_entries(q, space.owner),
            _load_allocations(q, space.owner),
        )


def allocate(space, body) -> dict[str, Any]:
    """执行部分核销、拆分或合并核销；单事务锁定企业行、检查幂等与版本、严格保证两端不超额。"""
    _company(space)
    if not body.legs:
        raise WorkspaceError("请提供至少一条核销分配明细", 400)
    parsed_legs: list[tuple[str, str, Money]] = []
    for idx, leg in enumerate(body.legs, start=1):
        parsed_legs.append((
            leg.bank_entry_id,
            leg.open_item_id,
            _parse_pos_money(leg.amount, leg.currency, f"第 {idx} 条核销明细"),
        ))
    req_sig = sorted((b, i, format(m.amount, ".2f"), m.currency) for b, i, m in parsed_legs)
    decided_on = body.decided_on or date.today()

    with space.db.transaction() as q:
        _lock(q, space)
        open_book = _load_open_items(q, space.owner)
        bank_book = _load_bank_entries(q, space.owner)
        alloc_book = _load_allocations(q, space.owner)

        if body.idempotency_key:
            prev_group = alloc_book.by_idempotency_key().get(body.idempotency_key)
            if prev_group is not None:
                prev_sig = sorted((a.bank_entry_id, a.open_item_id, format(a.amount.amount, ".2f"), a.amount.currency) for a in prev_group if a.kind == "allocate")
                if prev_sig == req_sig and len(prev_sig) == len(prev_group):
                    return view_allocations(open_book, bank_book, alloc_book, duplicate=True, last_created=list(prev_group))
                raise WorkspaceError("幂等键已绑定其他核销或冲销操作，禁止复用", 409)

        if alloc_book.version != body.version:
            raise WorkspaceError("核销台账版本已更新，请刷新后重试", 409)

        used_refs = alloc_book.used_references()
        planned_refs = [body.reference] if len(parsed_legs) == 1 else [f"{body.reference}#{idx}" for idx in range(1, len(parsed_legs) + 1)]
        if any(r in used_refs for r in planned_refs):
            raise WorkspaceError("核销凭据号已存在，请填写唯一凭据号", 409)

        created = _insert_allocations_in_tx(
            q,
            space.owner,
            open_book,
            bank_book,
            alloc_book,
            parsed_legs,
            reviewer=body.reviewer,
            reference=body.reference,
            decided_on=decided_on,
            evidence_note=body.evidence_note,
            candidate_id=body.candidate_id,
            idempotency_key=body.idempotency_key,
        )
        updated = _load_allocations(q, space.owner)
        return view_allocations(open_book, bank_book, updated, duplicate=False, last_created=created)


def reverse_allocation(space, body) -> dict[str, Any]:
    """追加不可变反向冲销记录：保留原流水、原未结项与原核销记录，精确恢复两端剩余额度。"""
    _company(space)
    decided_on = body.decided_on or date.today()
    with space.db.transaction() as q:
        _lock(q, space)
        open_book = _load_open_items(q, space.owner)
        bank_book = _load_bank_entries(q, space.owner)
        alloc_book = _load_allocations(q, space.owner)

        if body.idempotency_key:
            prev_group = alloc_book.by_idempotency_key().get(body.idempotency_key)
            if prev_group is not None:
                if (
                    len(prev_group) == 1
                    and prev_group[0].kind == "reverse"
                    and prev_group[0].reverses_allocation_id == body.allocation_id
                ):
                    return view_allocations(open_book, bank_book, alloc_book, duplicate=True, last_created=list(prev_group))
                raise WorkspaceError("幂等键已绑定其他核销或冲销操作，禁止复用", 409)

        if alloc_book.version != body.version:
            raise WorkspaceError("核销台账版本已更新，请刷新后重试", 409)

        if body.reference in alloc_book.used_references():
            raise WorkspaceError("冲销凭据号已存在，请填写唯一凭据号", 409)

        orig = alloc_book.by_id().get(body.allocation_id)
        if orig is None:
            raise WorkspaceError("未找到要冲销的原核销记录", 404)
        if orig.kind != "allocate":
            raise WorkspaceError("不能对反向冲销记录再次发起冲销", 400)
        if orig.allocation_id in alloc_book.reversed_ids():
            raise WorkspaceError("该核销记录已冲销，禁止重复冲销", 409)

        rev = Allocation(
            kind="reverse",
            bank_entry_id=orig.bank_entry_id,
            open_item_id=orig.open_item_id,
            amount=orig.amount,
            reverses_allocation_id=orig.allocation_id,
            candidate_id=orig.candidate_id,
            reviewer=body.reviewer,
            reference=body.reference,
            decided_on=decided_on,
            evidence_note=body.evidence_note,
            idempotency_key=body.idempotency_key,
        )
        next_ver = alloc_book.version + 1
        added = q(
            "INSERT INTO sg_allocations(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, rev.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("核销台账并发更新冲突，请刷新后重试", 409)

        updated = _load_allocations(q, space.owner)
        return view_allocations(open_book, bank_book, updated, duplicate=False, last_created=[rev])


__all__ = [
    "BANK_CSV_HEADER",
    "DDL",
    "OPEN_ITEM_CSV_HEADER",
    "allocate",
    "decide_candidate",
    "get_allocations_view",
    "get_bank_entries_view",
    "get_open_items_view",
    "import_bank_entries",
    "import_open_items",
    "list_candidates",
    "parse_bank_csv",
    "parse_open_item_csv",
    "read_allocations",
    "read_bank_entries",
    "read_decisions",
    "read_open_items",
    "reverse_allocation",
    "view_allocations",
    "view_bank_entries",
    "view_open_items",
]
