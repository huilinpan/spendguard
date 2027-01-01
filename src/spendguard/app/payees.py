"""按企业与供应商追加不可变的备案申请和外部审批记录。"""
from datetime import date

from ..contracts.payees import AccountRef, PayeeBook, PayeeRegistration, supplier_key
from .workspace import WorkspaceError

DDL = """CREATE TABLE IF NOT EXISTS sg_payees (
    owner TEXT NOT NULL REFERENCES sg_accounts(id), supplier TEXT NOT NULL,
    version INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(owner, supplier, version))"""


def _company(space):
    if not space.company:
        raise WorkspaceError("供应商账户备案仅限已登录企业", 403)


def _key(supplier):
    key = supplier_key(supplier)
    if not key or len(key) > 200 or not key.isprintable():
        raise WorkspaceError("请提供完整供应商名称")
    return key


def _load(q, owner, key):
    rows = q("SELECT version,body FROM sg_payees WHERE owner=? AND supplier=? ORDER BY version",
             (owner, key)).fetchall()
    latest = {}
    for _, body in rows:
        entry = PayeeRegistration.model_validate_json(body)
        latest[entry.version] = entry
    return PayeeBook(supplier=key, version=rows[-1][0] if rows else 0, records=tuple(latest.values()))


def read(space, supplier):
    _company(space)
    with space.db.transaction() as q:
        return _load(q, space.owner, _key(supplier))


def view(book, day):
    active = book.effective(day)
    return dict(supplier=book.supplier, version=book.version, as_of=day.isoformat(),
                effective_version=active.version if active else None,
                records=[{**r.model_dump(mode="json", exclude={"account"}), "masked": r.account.masked,
                          "decision_source": "external" if r.status != "pending" else None}
                         for r in book.records])


def _lock(q, space):
    # 与在途登记共用企业行锁。内存测试库由 Database.transaction 串行化。
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def check_reservation(q, space, supplier, version, effective_version=None):
    _lock(q, space)
    key = _key(supplier)
    current = q("SELECT MAX(version) FROM sg_payees WHERE owner=? AND supplier=?",
                (space.owner, key)).fetchone()[0] or 0
    if current != version:
        raise WorkspaceError("供应商账户备案已更新，请重新审核", 409)
    if effective_version is not None:
        book = _load(q, space.owner, key)
        active = book.effective(date.today())
        if not active or active.version != effective_version or (book.records and book.records[-1].status == "pending"):
            raise WorkspaceError("供应商有效收款账户已变更或待确认，请重新审核", 409)


def _proposal(book, body, today):
    if book.records and book.records[-1].status == "pending":
        raise WorkspaceError("请先处理待审批备案", 409)
    previous = book.effective(max(today, body.effective_from))
    if body.contract_no and not previous:
        raise WorkspaceError("授权变更须有有效的原账户备案")
    if any(r.status == "approved" and r.effective_from > body.effective_from for r in book.records):
        raise WorkspaceError("生效日早于已审批的新版本")
    if body.effective_to and body.effective_to < today:
        raise WorkspaceError("备案期限已经结束")
    return PayeeRegistration(version=book.version + 1, account=AccountRef.of(body.account),
                             submitted_on=today, effective_from=body.effective_from, effective_to=body.effective_to,
                             contract_no=body.contract_no, replaces=previous.version if body.contract_no else None)


def _decision(book, body, today):
    if not book.records or book.records[-1].status != "pending":
        raise WorkspaceError("没有可处理的待审批备案", 409)
    pending = book.records[-1]
    if pending.proposal_id != body.proposal_id:
        raise WorkspaceError("备案申请已变化，请重新查询待审批版本", 409)
    if body.status == "approved":
        if pending.effective_to and pending.effective_to < today:
            raise WorkspaceError("备案期限已过，请驳回后重新申请")
        if pending.replaces:
            previous = book.effective(max(today, pending.effective_from))
            if not previous or previous.version != pending.replaces:
                raise WorkspaceError("变更依据已失效，请重新核实原账户")
    if any(r.reference == body.reference for r in book.records):
        raise WorkspaceError("该供应商的审批凭据号已使用", 409)
    return PayeeRegistration(**{**pending.model_dump(), "status": body.status, "decided_on": today,
                                "reviewer": body.reviewer, "reference": body.reference})


def append(space, body, *, decision=False):
    _company(space)
    key = _key(body.supplier)
    today = date.today()
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load(q, space.owner, key)
        if book.version != body.version:
            raise WorkspaceError("备案版本已更新，请刷新后核对", 409)
        try:
            entry = (_decision if decision else _proposal)(book, body, today)
        except ValueError as exc:
            raise WorkspaceError("请核对账户资料、生效期限及审批依据") from exc
        added = q("INSERT INTO sg_payees(owner,supplier,version,body) VALUES (?,?,?,?) "
                  "ON CONFLICT(owner,supplier,version) DO NOTHING",
                  (space.owner, key, book.version + 1, entry.model_dump_json()))
        if not added.rowcount:
            raise WorkspaceError("备案版本已更新，请刷新后核对", 409)
        return view(_load(q, space.owner, key), today)
