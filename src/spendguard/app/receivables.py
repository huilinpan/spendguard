"""企业应收账龄、争议工单、回款承诺与本地催收草稿服务（SG-11 · V2.2）。

硬约束：
1. 严格企业隔离，访客 403。
2. 仅追加不可变版本记录（表 sg_receivables），支持乐观锁与幂等键。
3. 回款承诺绝不冲减真实应收余额；催收草稿绝不发信（sent 恒为 False）。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.documents import normalize_party_name
from ..contracts.money import Money, exact_amount, q2
from ..contracts.reconciliation import OpenItem
from ..contracts.receivables import (
    CollectionDraft,
    DisputeTicket,
    PaymentPromise,
    ReceivablesBook,
    SalesSourceRecord,
)
from ..match.receivables import (
    build_customer_statements,
    build_receivables_aging,
    compose_local_collection_draft,
)
from . import payables, reconciliation as recon_app
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_receivables (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        kind TEXT NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("应收账龄、争议与回款承诺仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _parse_pos_money(raw: str, currency: str, label: str) -> Money:
    try:
        val = exact_amount(Decimal(raw.strip()))
    except (InvalidOperation, ValueError) as exc:
        raise WorkspaceError(f"{label}金额须为有效金额且最多两位小数") from exc
    if val <= 0:
        raise WorkspaceError(f"{label}金额须为正数")
    return Money(amount=val, currency=currency)


def _load_book(q, owner: str) -> ReceivablesBook:
    rows = q(
        "SELECT version,kind,body FROM sg_receivables WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    sales_sources: list[SalesSourceRecord] = []
    promises: list[PaymentPromise] = []
    disputes: list[DisputeTicket] = []
    drafts: list[CollectionDraft] = []
    for _, kind, body in rows:
        if kind == "sales_source":
            sales_sources.append(SalesSourceRecord.model_validate_json(body))
        elif kind == "promise":
            promises.append(PaymentPromise.model_validate_json(body))
        elif kind == "dispute":
            disputes.append(DisputeTicket.model_validate_json(body))
        elif kind == "draft":
            drafts.append(CollectionDraft.model_validate_json(body))
    return ReceivablesBook(
        version=rows[-1][0] if rows else 0,
        sales_sources=tuple(sales_sources),
        promises=tuple(promises),
        disputes=tuple(disputes),
        drafts=tuple(drafts),
    )


def read_book(space) -> ReceivablesBook:
    _company(space)
    with space.db.transaction() as q:
        return _load_book(q, space.owner)


def _view(
    space_owner_books: tuple,
    *,
    as_of: date,
    duplicate: bool = False,
    last_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    open_book, alloc_book, ar_book = space_owner_books
    ar_book = ar_book.through(as_of)
    snap = build_receivables_aging(open_book, alloc_book, ar_book, as_of=as_of)
    return {
        **snap.model_dump(mode="json"),
        "duplicate": duplicate,
        "last_record": last_record,
        "sales_sources": [s.model_dump(mode="json") for s in ar_book.sales_sources],
        "promises": [p.model_dump(mode="json") for p in ar_book.promises],
        "active_promises": [p.model_dump(mode="json") for p in ar_book.active_promises()],
        "disputes": [d.model_dump(mode="json") for d in ar_book.disputes],
        "open_disputes": [d.model_dump(mode="json") for d in ar_book.open_disputes()],
        "drafts": [dr.model_dump(mode="json") for dr in ar_book.drafts],
    }


class SalesSourceRequest(BaseModel):
    """SG-59：最小合成销售来源链登记（销售合同 + 开票 → 同步建立应收未结项）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    sales_contract_no: Annotated[str, Field(min_length=1, max_length=64)]
    invoice_no: Annotated[str, Field(min_length=1, max_length=64)]
    counterparty: Annotated[str, Field(min_length=1, max_length=200)]
    billed_amount: Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]
    currency: str = "CNY"
    issued_on: date
    due_on: date
    recorded_on: date | None = None
    operator: Annotated[str, Field(min_length=1, max_length=64)] = "operator"
    reference: Annotated[str, Field(min_length=1, max_length=64)]
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def record_sales_source(space, body: SalesSourceRequest, *, as_of: date | None = None) -> dict[str, Any]:
    """登记合成销售合同与开票来源，并在同一事务建立对应应收未结项。"""
    _company(space)
    if space.role not in ("operator", "solo"):
        raise WorkspaceError("仅经办可执行销售开票与应收来源登记", 403)
    day = as_of or body.recorded_on or date.today()
    amount = _parse_pos_money(body.billed_amount, body.currency, "销售开票")
    if body.currency != "CNY":
        raise WorkspaceError("最小销售应收链仅支持人民币 CNY", 400)
    if body.due_on < body.issued_on:
        raise WorkspaceError("应收款到期日不能早于开票日", 400)
    with space.db.transaction() as q:
        _lock(q, space)
        open_book = recon_app._load_open_items(q, space.owner)
        alloc_book = recon_app._load_allocations(q, space.owner)
        ar_book = _load_book(q, space.owner)

        if body.idempotency_key:
            prev = ar_book.sales_source_by_idempotency_key().get(body.idempotency_key)
            if prev is not None:
                if (
                    prev.sales_contract_no == body.sales_contract_no
                    and prev.invoice_no == body.invoice_no
                    and prev.billed_amount == amount
                    and normalize_party_name(prev.counterparty) == normalize_party_name(body.counterparty)
                ):
                    return _view(
                        (open_book, alloc_book, ar_book),
                        as_of=day,
                        duplicate=True,
                        last_record=prev.model_dump(mode="json"),
                    )
                raise WorkspaceError("幂等键已绑定其他销售应收来源，禁止复用", 409)

        if ar_book.version != body.version:
            raise WorkspaceError("应收跟踪台账版本已更新，请刷新后重试", 409)
        if body.reference in ar_book.used_references():
            raise WorkspaceError("凭据号已存在，请填写唯一凭据号", 409)
        if any(
            s.sales_contract_no == body.sales_contract_no and s.invoice_no == body.invoice_no
            for s in ar_book.sales_sources
        ):
            raise WorkspaceError("该销售合同与发票号已登记应收来源", 409)

        item = OpenItem(
            direction="receivable",
            source_type="invoice",
            counterparty=body.counterparty,
            source_ref=body.invoice_no,
            contract_no=body.sales_contract_no,
            original_amount=amount,
            issued_on=body.issued_on,
            due_on=body.due_on,
            batch_id="sales-source",
            note=body.note or f"销售合同 {body.sales_contract_no}",
        )
        item_id = payables.add_item(q, space.owner, item, allow_existing=True)
        record = SalesSourceRecord(
            sales_contract_no=body.sales_contract_no,
            invoice_no=body.invoice_no,
            counterparty=body.counterparty,
            open_item_id=item_id,
            billed_amount=amount,
            issued_on=body.issued_on,
            due_on=body.due_on,
            recorded_on=body.recorded_on or day,
            operator=space.actor or body.operator,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_receivables(owner,version,kind,body) VALUES (?,?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, ar_book.version + 1, "sales_source", record.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("应收台账并发更新冲突，请刷新后重试", 409)
        updated_open = recon_app._load_open_items(q, space.owner)
        updated_ar = _load_book(q, space.owner)
        return _view(
            (updated_open, alloc_book, updated_ar),
            as_of=day,
            duplicate=False,
            last_record=record.model_dump(mode="json"),
        )


def customer_statement(
    space,
    *,
    start: date,
    as_of: date,
    counterparty: str | None = None,
) -> dict[str, Any]:
    """按区间与截止日返回客户对账单、争议余额、销售来源链与回款承诺时间线。"""
    _company(space)
    if start > as_of:
        raise WorkspaceError("起始日不得晚于截止日", 400)
    with space.db.transaction() as q:
        open_book = recon_app._load_open_items(q, space.owner)
        alloc_book = recon_app._load_allocations(q, space.owner)
        bank_book = recon_app._load_bank_entries(q, space.owner)
        ar_book = _load_book(q, space.owner)
    return build_customer_statements(
        open_book,
        alloc_book,
        ar_book,
        bank_book,
        start=start,
        as_of=as_of,
        counterparty=counterparty,
    )


def get_aging_view(space, *, as_of: date | None = None) -> dict[str, Any]:
    _company(space)
    day = as_of or date.today()
    with space.db.transaction() as q:
        books = (
            recon_app._load_open_items(q, space.owner),
            recon_app._load_allocations(q, space.owner),
            _load_book(q, space.owner),
        )
    return _view(books, as_of=day)


def record_promise(space, body, *, as_of: date | None = None) -> dict[str, Any]:
    """登记或更新客户回款承诺（绝不冲减真实应收余额）。"""
    _company(space)
    day = as_of or body.recorded_on or date.today()
    amount = _parse_pos_money(body.promised_amount, body.currency, "承诺回款")
    with space.db.transaction() as q:
        _lock(q, space)
        open_book = recon_app._load_open_items(q, space.owner)
        alloc_book = recon_app._load_allocations(q, space.owner)
        ar_book = _load_book(q, space.owner)

        if body.idempotency_key:
            prev = ar_book.promise_by_idempotency_key().get(body.idempotency_key)
            if prev is not None:
                if (
                    prev.open_item_ids == tuple(body.open_item_ids)
                    and prev.promised_amount == amount
                    and prev.expected_on == body.expected_on
                ):
                    return _view((open_book, alloc_book, ar_book), as_of=day, duplicate=True, last_record=prev.model_dump(mode="json"))
                raise WorkspaceError("幂等键已绑定其他回款承诺，禁止复用", 409)

        if ar_book.version != body.version:
            raise WorkspaceError("应收跟踪台账版本已更新，请刷新后重试", 409)
        if body.reference in ar_book.used_references():
            raise WorkspaceError("凭据号已存在，请填写唯一凭据号", 409)

        items_by_id = {i.item_id: i for i in open_book.items}
        norm_cp = normalize_party_name(body.counterparty)
        for iid in body.open_item_ids:
            item = items_by_id.get(iid)
            if item is None:
                raise WorkspaceError(f"未找到应收未结项 {iid}", 404)
            if item.direction != "receivable":
                raise WorkspaceError(f"未结项 {iid} 不是应收单据，不能登记客户回款承诺", 400)
            if item.original_amount.currency != amount.currency:
                raise WorkspaceError("承诺币种与应收不一致")
            if normalize_party_name(item.counterparty) != norm_cp:
                raise WorkspaceError(f"未结项 {iid} 客户与承诺客户不一致", 400)

        if body.supersedes_promise_id:
            orig = next((p for p in ar_book.active_promises() if p.promise_id == body.supersedes_promise_id), None)
            if orig is None:
                raise WorkspaceError("要更新的原回款承诺不存在或已被替代", 404)
            if (normalize_party_name(orig.counterparty) != norm_cp
                    or (body.recorded_on or day) < orig.recorded_on):
                raise WorkspaceError("回款承诺不能跨客户或早于原记录", 409)

        record = PaymentPromise(
            counterparty=body.counterparty,
            open_item_ids=tuple(body.open_item_ids),
            promised_amount=amount,
            expected_on=body.expected_on,
            recorded_on=body.recorded_on or day,
            owner_person=body.owner_person,
            status=body.status,
            supersedes_promise_id=body.supersedes_promise_id,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        next_ver = ar_book.version + 1
        added = q(
            "INSERT INTO sg_receivables(owner,version,kind,body) VALUES (?,?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, "promise", record.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("应收台账并发更新冲突，请刷新后重试", 409)
        updated = _load_book(q, space.owner)
        return _view((open_book, alloc_book, updated), as_of=day, duplicate=False, last_record=record.model_dump(mode="json"))


def record_dispute(space, body, *, as_of: date | None = None) -> dict[str, Any]:
    """登记或解决客户争议工单（保留原记录，绝不静默核销应收）。"""
    _company(space)
    day = as_of or body.recorded_on or date.today()
    amount = _parse_pos_money(body.disputed_amount, body.currency, "争议")
    with space.db.transaction() as q:
        _lock(q, space)
        open_book = recon_app._load_open_items(q, space.owner)
        alloc_book = recon_app._load_allocations(q, space.owner)
        ar_book = _load_book(q, space.owner)

        if body.idempotency_key:
            prev = ar_book.dispute_by_idempotency_key().get(body.idempotency_key)
            if prev is not None:
                if prev.open_item_id == body.open_item_id and prev.status == body.status and prev.disputed_amount == amount:
                    return _view((open_book, alloc_book, ar_book), as_of=day, duplicate=True, last_record=prev.model_dump(mode="json"))
                raise WorkspaceError("幂等键已绑定其他争议工单操作，禁止复用", 409)

        if ar_book.version != body.version:
            raise WorkspaceError("应收跟踪台账版本已更新，请刷新后重试", 409)
        if body.reference in ar_book.used_references():
            raise WorkspaceError("凭据号已存在，请填写唯一凭据号", 409)

        item = next((i for i in open_book.items if i.item_id == body.open_item_id), None)
        if item is None:
            raise WorkspaceError(f"未找到应收未结项 {body.open_item_id}", 404)
        if item.direction != "receivable":
            raise WorkspaceError("仅应收未结项支持登记客户争议工单", 400)
        if amount.currency != item.original_amount.currency:
            raise WorkspaceError("争议币种与应收不一致")
        if body.status == "open" and body.supersedes_dispute_id:
            raise WorkspaceError("新建争议不能覆盖其他工单")
        rem = q2(item.original_amount.amount - alloc_book.through(day).item_allocated(item.item_id))
        if body.status == "open" and amount.amount > rem:
            raise WorkspaceError(f"争议金额（¥{amount.amount:.2f}）不能超过当前剩余应收（¥{rem:.2f}）", 400)

        if body.status == "resolved":
            if not body.supersedes_dispute_id:
                raise WorkspaceError("解决争议必须指定原争议工单号 supersedes_dispute_id", 400)
            orig = next((d for d in ar_book.open_disputes() if d.dispute_id == body.supersedes_dispute_id), None)
            if orig is None:
                raise WorkspaceError("未找到处于未决状态的原争议工单", 404)
            if (orig.open_item_id != item.item_id or orig.disputed_amount != amount
                    or (body.resolved_on or day) < orig.recorded_on):
                raise WorkspaceError("解决争议须对应原单据、金额及有效日期", 409)
            if not body.resolution_note:
                raise WorkspaceError("解决争议必须填写处置说明 resolution_note", 400)

        record = DisputeTicket(
            open_item_id=item.item_id,
            counterparty=item.counterparty,
            disputed_amount=amount,
            reason=body.reason,
            evidence_ref=body.evidence_ref,
            owner_person=body.owner_person,
            deadline_on=body.deadline_on,
            recorded_on=body.recorded_on or day,
            status=body.status,
            resolution_note=body.resolution_note,
            resolved_on=(body.resolved_on or day) if body.status == "resolved" else None,
            supersedes_dispute_id=body.supersedes_dispute_id,
            reference=body.reference,
            idempotency_key=body.idempotency_key,
        )
        next_ver = ar_book.version + 1
        added = q(
            "INSERT INTO sg_receivables(owner,version,kind,body) VALUES (?,?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, "dispute", record.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("应收台账并发更新冲突，请刷新后重试", 409)
        updated = _load_book(q, space.owner)
        return _view((open_book, alloc_book, updated), as_of=day, duplicate=False, last_record=record.model_dump(mode="json"))


def create_local_draft(space, body, *, as_of: date | None = None) -> dict[str, Any]:
    """生成并保存本地催收跟进草稿（delivery_mode="local_draft_only", sent=False，绝不发信）。"""
    _company(space)
    day = as_of or body.as_of or date.today()
    with space.db.transaction() as q:
        _lock(q, space)
        open_book = recon_app._load_open_items(q, space.owner)
        alloc_book = recon_app._load_allocations(q, space.owner)
        ar_book = _load_book(q, space.owner)
        if body.version is not None and ar_book.version != body.version:
            raise WorkspaceError("应收跟踪台账版本已更新，请刷新后重试", 409)
        snap = build_receivables_aging(open_book, alloc_book, ar_book, as_of=day)
        try:
            draft = compose_local_collection_draft(
                snap,
                body.counterparty,
                author=body.author,
                custom_body=body.custom_body,
                note=body.note,
            )
        except ValueError as exc:
            raise WorkspaceError(str(exc), 400) from exc
        next_ver = ar_book.version + 1
        added = q(
            "INSERT INTO sg_receivables(owner,version,kind,body) VALUES (?,?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, "draft", draft.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("应收台账并发更新冲突，请刷新后重试", 409)
        updated = _load_book(q, space.owner)
        return _view((open_book, alloc_book, updated), as_of=day, duplicate=False, last_record=draft.model_dump(mode="json"))


__all__ = ["DDL", "create_local_draft", "get_aging_view", "read_book", "record_dispute", "record_promise"]
