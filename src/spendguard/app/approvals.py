"""企业付款审批。以合同和申请为流程键，按版本追加事件，绝不发起付款。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..contracts import History, normalize_party_name, q2
from ..match.engine import default_config
from ..match.split import payment_evidence
from . import obligations, payees, team, scopes
from .workspace import WorkspaceError, _digest

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_payment_rules (
        owner TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(owner,version))""",
    """CREATE TABLE IF NOT EXISTS sg_payment_events (
        owner TEXT NOT NULL, flow TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(owner,flow,version))""",
    """CREATE TABLE IF NOT EXISTS sg_payment_sources (
        owner TEXT NOT NULL, report TEXT NOT NULL, flow TEXT NOT NULL, sid TEXT NOT NULL,
        revision INTEGER NOT NULL, stale INTEGER NOT NULL, PRIMARY KEY(owner,report,sid))""",
    "CREATE INDEX IF NOT EXISTS sg_source_sid ON sg_payment_sources(owner,sid)",
    "CREATE INDEX IF NOT EXISTS sg_source_flow ON sg_payment_sources(owner,flow)",
)


def migrate(q):
    for sql in DDL:
        q(sql)


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: int = Field(ge=0, strict=True)
    threshold: str = Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")
    reviewers: tuple[str, ...] = Field(min_length=1, max_length=5)
    elevate_risk: StrictBool = True


class Submit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    report_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    version: int = Field(default=0, ge=0, strict=True)
    note: str = Field(default="", max_length=240)


class Decision(Submit):
    version: int = Field(ge=1, strict=True)
    action: Literal["approve", "return", "withdraw", "reject"]


def _now():
    return datetime.now(timezone.utc).isoformat()


def _fail(message, status=409):
    raise WorkspaceError(message, status)


def _require(space, role):
    if not space.company or not space.actor or space.role != role:
        _fail("当前岗位不能执行此审批操作", 403)


def _begin(q, space):
    team._lock(q, space.db, space.owner)
    team.current(q, space)


def _policy(q, owner):
    row = q("SELECT body FROM sg_payment_rules WHERE owner=? ORDER BY version DESC LIMIT 1",
            (owner,)).fetchone()
    return json.loads(row[0]) if row else None


def _member(q, owner, actor, role):
    row = q("SELECT version FROM sg_members WHERE owner=? AND actor=? AND role=? AND active=1",
            (owner, actor, role)).fetchone()
    if not row:
        _fail("审批相关人员的岗位已失效，请重新核对流程")
    return row[0]


def configure(space, body):
    _require(space, "admin")
    if Decimal(body.threshold) <= 0 or len(set(body.reviewers)) != len(body.reviewers):
        _fail("审批线必须为正数，各级审批人不可重复", 400)
    with space.db.transaction() as q:
        _begin(q, space)
        prev = _policy(q, space.owner)
        if body.version != (prev["version"] if prev else 0):
            _fail("审批规则已更新，请刷新")
        for actor in body.reviewers:
            _member(q, space.owner, actor, "approver")
        cfg = {**body.model_dump(mode="json"), "version": body.version + 1, "actor": space.actor,
               "created": _now(), "threshold": format(Decimal(body.threshold), ".2f")}
        q("INSERT INTO sg_payment_rules VALUES (?,?,?)", (space.owner, cfg["version"], json.dumps(cfg)))
    return cfg


def route(cfg, amount: Decimal, risk: bool):
    elevated = amount >= Decimal(cfg["threshold"]) or (risk and cfg["elevate_risk"])
    return cfg["reviewers"] if elevated else cfg["reviewers"][:1]


def _identity(report):
    sources = report.get("sources", {})
    def source(kind, field):
        return sources.get(kind, {}).get("fields", {}).get(field, {}).get("normalized", "").strip()
    contract = source("payment_request", "contract_no") or source("contract", "contract_no")
    request = source("payment_request", "request_no")
    if not (contract and request):
        return "", "", ""
    return _digest(json.dumps([contract, request])), contract, request


def bind_sources(q, owner, key, report, sessions):
    """草稿过期后仍有版本依据。新报告、后续确认均不能沿用旧审批。"""
    if report.get("mode") != "uploaded":
        return
    flow, _, _ = _identity(report)
    if not flow:
        return
    if q("SELECT 1 FROM sg_payment_sources WHERE owner=? AND report=?", (owner, key)).fetchone():
        return
    q("UPDATE sg_payment_sources SET stale=1 WHERE owner=? AND flow=? AND stale=0", (owner, flow))
    for kind, sid in sessions.items():
        revision = report["sources"][kind]["revision"]
        row = q("SELECT revision FROM sg_drafts WHERE owner=? AND sid=?", (owner, sid)).fetchone()
        if not row or row[0] != revision:
            _fail("审核期间单据发生变化，请重新审核")
        q("INSERT INTO sg_payment_sources VALUES (?,?,?,?,?,0)", (owner, key, flow, sid, revision))


def _report(q, owner, key):
    row = q("SELECT body FROM sg_reports WHERE account=? AND id=?", (owner, key)).fetchone()
    if not row:
        _fail("未找到本企业报告", 404)
    report = json.loads(row[0])
    flow, contract, request = _identity(report)
    if not flow or report["mode"] != "uploaded":
        _fail("仅可提交本企业已核验的上传五单")
    return report, flow, contract, request


def _validate(q, space, key, report):
    owner = space.owner
    if not report.get("can_pay") or any(f["severity"] == "block" for f in report.get("findings", ())):
        _fail("报告存在风控阻断，审批不得放行")
    info = report.get("ledger", {})
    day = date.today().isoformat()
    ledger = q("SELECT version,as_of FROM sg_ledgers WHERE owner=? ORDER BY version DESC LIMIT 1",
               (owner,)).fetchone()
    if (not info.get("available") or not info.get("enough") or info.get("demo")
            or ledger != (info.get("version"), day) or report["as_of"] != day or info["as_of"] != day):
        _fail("需要基于今日有效账本重新审核")
    if q("SELECT COUNT(*) FROM sg_payment_sources WHERE owner=? AND report=? AND stale=0",
         (owner, key)).fetchone()[0] != 5:
        _fail("单据已变化或缺少原始版本，请重新审核五单")
    account = report.get("payee_review", {})
    ob = report.get("obligation_review", {})
    budget = report.get("budget_review", {})
    amount = Decimal(info["requested"])
    if not account.get("effective_version") or account.get("status") != "checked":
        _fail("须先完成有效收款账户核验")
    if (not ob.get("applies") or not ob.get("confirmed_versions") or ob.get("pending_versions")
            or ob.get("term_status") != "checked" or amount <= 0 or Decimal(ob["remaining_due"]) < amount):
        _fail("须核对已确认的合同付款义务及当期额度")
    if not budget.get("passed") or not budget.get("items"):
        _fail("须核对适用的预算额度")
    supplier = report["sources"]["contract"]["fields"]["supplier_name"]["normalized"].strip()
    current = payees._load(q, owner, payees._key(supplier))
    active = current.effective(date.today())
    if (current.version != account["version"] or not active or active.version != account["effective_version"]
            or current.records[-1].status == "pending"):
        _fail("供应商备案已变化或待确认，请重新审核")
    contract, _ = obligations._load(q, owner, info["contract"])
    schedule = contract.resolve(date.today())
    if contract.version != ob["version"] or not schedule.has_confirmed_baseline or schedule.conflicts:
        _fail("合同版本或付款义务已更新，请重新审核")
    budget_version = q("SELECT MAX(version) FROM sg_budgets WHERE owner=?", (owner,)).fetchone()[0]
    if budget_version != budget["version"]:
        _fail("预算版本已变化，请重新审核")
    from .invoices import guard_report
    guard_report(q, owner, report)
    return amount


def _latest(q, owner, flow):
    row = q("SELECT body FROM sg_payment_events WHERE owner=? AND flow=? ORDER BY version DESC LIMIT 1",
            (owner, flow)).fetchone()
    return json.loads(row[0]) if row else None


def _append(q, space, item, action, status, note=""):
    event = dict(item, version=item["version"]+1, actor=space.actor, action=action,
                 status=status, created=_now(), note=note)
    if not q("INSERT INTO sg_payment_events VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
             (space.owner, item["flow"], event["version"], json.dumps(event))).rowcount:
        _fail("审批版本冲突，请刷新")
    return event


def _fresh(q, space, item, cfg):
    if not cfg or cfg["version"] != item["policy_version"]:
        _fail("审批规则已变化，请重新提交")
    policy, _ = scopes.current(q,space,"approval_queue")
    for actor, version in item["members"].items():
        if not scopes.access(policy,actor,version).enterprise:
            _fail("审批链授权已变化，请重新提交")
        role = "operator" if actor == item["submitter"] else "approver"
        if _member(q, space.owner, actor, role) != version:
            _fail("参与成员已变更，请重新提交")
    key = item["report_id"]
    report, *_ = _report(q, space.owner, key)
    _validate(q, space, key, report)


def _split_exposure_summary(q, owner, supplier, contract, request, amount: Decimal, today: date):
    cfg = default_config()
    line = cfg.split_approval_line
    cutoff = today - timedelta(days=cfg.split_window_days)
    row = q("SELECT body FROM sg_ledgers WHERE owner=? ORDER BY version DESC LIMIT 1", (owner,)).fetchone()
    records = History.model_validate_json(row[0]).records if row else ()
    sup_norm = normalize_party_name(supplier)
    groups = defaultdict(list)
    for rec in records:
        if rec.paid_on > today or not rec.request_no.strip():
            continue
        if normalize_party_name(rec.supplier or "") != sup_norm:
            continue
        groups[(rec.contract_no or contract, rec.request_no)].append(rec)
    paid = Decimal("0.00")
    in_flight = Decimal("0.00")
    evidence = []
    for (cno, rno), snaps in groups.items():
        if (cno, rno) == (contract, request):
            continue
        latest = max(snaps, key=lambda r: (r.status == "paid", r.paid_on))
        if latest.paid_on < cutoff or latest.amount.amount <= 0 or latest.amount.amount >= line:
            continue
        if latest.status == "paid":
            paid += latest.amount.amount
        else:
            in_flight += latest.amount.amount
        evidence.append(payment_evidence(latest, contract))
    window_total = q2(paid + in_flight + amount) if amount < line else q2(paid + in_flight)
    return dict(
        window_days=cfg.split_window_days,
        approval_line=format(line, ".2f"),
        paid_in_window=format(q2(paid), ".2f"),
        in_flight_in_window=format(q2(in_flight), ".2f"),
        current_amount=format(q2(amount), ".2f"),
        window_total=format(window_total, ".2f"),
        approaching_line=bool(amount < line and window_total >= line),
        records=evidence[:10],
    )


def _prepayment_evidence(q, space, report, contract, request, amount: Decimal):
    """汇总换号、近期拆单限额、关联申请、合同变更与供应商风险线索（仅脱敏展示，绝不记录完整银行账号）。"""
    owner = space.owner
    today = date.today()
    supplier = report["sources"]["contract"]["fields"]["supplier_name"]["normalized"].strip()
    sup_key = payees._key(supplier)
    book = payees._load(q, owner, sup_key)
    active = book.effective(today)
    approved_recs = [r for r in book.records if r.status == "approved"]
    prev_masked = None
    if active and active.replaces:
        prev_rec = next((r for r in book.records if r.version == active.replaces), None)
        prev_masked = prev_rec.account.masked if prev_rec else None
    elif len(approved_recs) > 1:
        prev_masked = approved_recs[-2].account.masked
    payee_info = dict(
        supplier=supplier,
        version=book.version,
        effective_version=active.version if active else None,
        masked=active.account.masked if active else "",
        account_changed=bool((active and active.replaces) or len(approved_recs) > 1),
        previous_masked=prev_masked,
        pending_change=bool(book.records and book.records[-1].status == "pending"),
    )

    ob_book, _ = obligations._load(q, owner, contract)
    schedule = ob_book.resolve(today)
    contract_changes = dict(
        contract_version=ob_book.version,
        confirmed_versions=list(schedule.confirmed_versions),
        effective_total=format(schedule.effective_total_amount.amount, ".2f") if schedule.effective_total_amount else None,
        diff_count=len(schedule.diffs),
        pending_versions=list(schedule.pending_versions),
        diffs=[dict(node_id=d.node_id, change_type=d.change_type, to_version=d.to_version,
                    field_changes=list(d.field_changes)) for d in schedule.diffs[:10]],
    )

    related = []
    event_rows = q(
        "SELECT flow,body FROM sg_payment_events e WHERE owner=? AND version=("
        "SELECT MAX(version) FROM sg_payment_events WHERE owner=e.owner AND flow=e.flow)",
        (owner,),
    ).fetchall()
    for fl, raw in event_rows:
        ev = json.loads(raw)
        if ev.get("contract_no") == contract or (
            ev.get("prepayment_evidence", {}).get("payee", {}).get("supplier") == supplier
        ):
            if ev.get("request_no") != request or ev.get("contract_no") != contract:
                related.append(dict(
                    flow=fl,
                    contract_no=ev.get("contract_no"),
                    request_no=ev.get("request_no"),
                    amount=ev.get("amount"),
                    status=ev.get("status"),
                    payee_version=ev.get("payee_version"),
                    contract_version=ev.get("contract_version"),
                ))

    from . import supplier_risk
    cases_map, _ = supplier_risk._cases(q, space, sup_key)
    open_cases = [c for c in cases_map.values() if c["status"] != "closed"]
    risk_clues = dict(
        advisory_only=True,
        auto_blocks_payment=False,
        open_count=len(open_cases),
        cases=[dict(case_id=c["case_id"], kind=c["kind"], status=c["status"], explanation=c["explanation"])
               for c in open_cases[:10]],
    )
    return dict(
        captured_on=today.isoformat(),
        payee=payee_info,
        split_exposure=_split_exposure_summary(q, owner, supplier, contract, request, amount, today),
        related_requests=related[:10],
        contract_changes=contract_changes,
        risk_clues=risk_clues,
    )


def _detect_prepayment_changes(q, space, item):
    """登记前实时检测关键版本变化（换号、合同、预算、账本），仅输出脱敏摘要。"""
    changes = []
    owner = space.owner
    today = date.today()
    pe = item.get("prepayment_evidence") or {}
    supplier = (pe.get("payee") or {}).get("supplier", "")
    if supplier:
        book = payees._load(q, owner, payees._key(supplier))
        active = book.effective(today)
        bound_ver = item.get("payee_version")
        bound_eff = item.get("payee_effective_version", (pe.get("payee") or {}).get("effective_version"))
        if book.version != bound_ver or (active and active.version != bound_eff) or not active:
            masked = active.account.masked if active else "无有效备案"
            changes.append(f"供应商收款账户备案已由 v{bound_ver} 变更为 v{book.version}（当前 {masked}），须重新审核")
        elif book.records and book.records[-1].status == "pending":
            changes.append("供应商存在待确认换号申请，登记前须先完成复核")
    contract_no = item.get("contract_no")
    if contract_no:
        ob_book, _ = obligations._load(q, owner, contract_no)
        if ob_book.version != item.get("contract_version"):
            changes.append(f"合同付款义务版本已由 v{item.get('contract_version')} 变更为 v{ob_book.version}")
    bver = q("SELECT MAX(version) FROM sg_budgets WHERE owner=?", (owner,)).fetchone()[0]
    if bver != item.get("budget_version"):
        changes.append(f"企业预算版本已由 v{item.get('budget_version')} 变更为 v{bver}")
    lrow = q("SELECT version,as_of FROM sg_ledgers WHERE owner=? ORDER BY version DESC LIMIT 1", (owner,)).fetchone()
    if lrow != (item.get("ledger_version"), today.isoformat()):
        changes.append("企业账本版本或截止日已变化")
    return changes


def submit(space, body):
    _require(space, "operator")
    with space.db.transaction() as q:
        _begin(q, space)
        policy, _ = scopes.current(q,space,"submit_payment")
        cfg = _policy(q, space.owner)
        if not cfg:
            _fail("请管理员先配置审批规则")
        report, flow, contract, request = _report(q, space.owner, body.report_id)
        amount = _validate(q, space, body.report_id, report)
        prev = _latest(q, space.owner, flow)
        if (prev["version"] if prev else 0) != body.version:
            _fail("审批历史已变化，请刷新")
        if prev:
            if prev["status"] == "registered":
                _fail("申请已登记")
            if prev["status"] in ("pending", "approved"):
                try:
                    _fresh(q, space, prev, cfg)
                except WorkspaceError:
                    pass  # 失效的链可重新提交，旧事件原样保留
                else:
                    _fail("已有有效审批，请勿重复提交")
            if prev["status"] in ("returned", "rejected") and (prev["report_id"] == body.report_id or not body.note):
                _fail("请补件后重新审核，填写说明并使用新报告")
        risk = bool(report["actual"] or report["budget_review"].get("warnings")
                    or report["obligation_review"].get("warnings")
                    or any(src.get("read_warning") for src in report["sources"].values())
                    or any(f.get("severity") in ("warn", "warning") for f in report["findings"]))
        chain = route(cfg, amount, risk)
        if space.actor in chain:
            _fail("不允许本人审批", 403)
        members = {a: _member(q, space.owner, a, "approver") for a in chain}
        if any(not scopes.access(policy,a,v).enterprise for a,v in members.items()):
            _fail("审批人未获全企业授权",403)
        members[space.actor] = space.member_version
        prepayment_evidence = _prepayment_evidence(q, space, report, contract, request, amount)
        item = dict(flow=flow, version=body.version, report_id=body.report_id, submitter=space.actor,
                    contract_no=contract, request_no=request, amount=format(amount, ".2f"), step=0,
                    risk=risk, reviewers=chain, members=members, policy_version=cfg["version"],
                    source_versions={k:v["revision"] for k,v in report["sources"].items()},
                    ledger_version=report["ledger"]["version"], budget_version=report["budget_review"]["version"],
                    payee_version=report["payee_review"]["version"],
                    payee_effective_version=report["payee_review"].get("effective_version"),
                    contract_version=report["obligation_review"]["version"],
                    prepayment_evidence=prepayment_evidence)
        return _append(q, space, item, "submit", "pending", body.note)


def decide(space, body):
    _require(space, "operator" if body.action == "withdraw" else "approver")
    with space.db.transaction() as q:
        _begin(q, space)
        scopes.current(q,space,"decide_payment")
        _, flow, *_ = _report(q, space.owner, body.report_id)
        item = _latest(q, space.owner, flow)
        if (not item or item["report_id"] != body.report_id or item["status"] != "pending"
                or item["version"] != body.version):
            _fail("审批状态已变化，请刷新")
        if body.action == "withdraw":
            if space.actor != item["submitter"]:
                _fail("仅提交人可撤回", 403)
            return _append(q, space, item, body.action, "withdrawn", body.note)
        if space.actor == item["submitter"] or space.actor != item["reviewers"][item["step"]]:
            _fail("仅限当前环节指定的审批人", 403)
        _fresh(q, space, item, _policy(q, space.owner))
        if body.action == "approve":
            item["step"] += 1
            status = "approved" if item["step"] == len(item["reviewers"]) else "pending"
        else:
            if not body.note:
                _fail("退回或驳回须填写原因", 400)
            status = "returned" if body.action == "return" else "rejected"
        return _append(q, space, item, body.action, status, body.note)


def authorize_registration(q, space, key):
    scopes.current(q,space,"reserve_ledger")
    cfg = _policy(q, space.owner)
    if not cfg:
        return
    _require(space, "cashier")
    team.current(q, space)
    _, flow, *_ = _report(q, space.owner, key)
    item = _latest(q, space.owner, flow)
    if not item or item["status"] != "approved" or item["report_id"] != key:
        _fail("申请尚未通过完整审批或报告已变更")
    if space.actor in item["members"]:
        _fail("登记人员必须独立于经办和审批人",403)
    _fresh(q, space, item, cfg)
    _append(q, space, item, "register", "registered")


def dashboard(space):
    if not space.company:
        _fail("请登录企业账号", 403)
    with space.db.transaction() as q:
        scopes.current(q,space,"approval_queue")
        cfg = _policy(q, space.owner)
        history = defaultdict(list)
        rows = q("SELECT flow,body FROM sg_payment_events WHERE owner=? ORDER BY version",
                 (space.owner,)).fetchall()
        for flow, body in rows:
            history[flow].append(json.loads(body))
        requests, tasks = [], []
        for events in history.values():
            item = dict(events[-1], events=events, stale_reason="", prepayment_changes=[])
            status = item["status"]
            if status in ("pending", "approved"):
                item["prepayment_changes"] = _detect_prepayment_changes(q, space, item)
                try:
                    _fresh(q, space, item, cfg)
                except WorkspaceError as exc:
                    item["stale_reason"] = str(exc)
            mine = space.actor == item["submitter"]
            if item["stale_reason"]:
                todo = mine and space.role == "operator"
            else:
                todo = ((status == "pending" and space.actor == item["reviewers"][item["step"]])
                        or (status == "approved" and space.role == "cashier")
                        or (status in ("returned", "rejected") and mine))
            if todo:
                tasks.append(item["flow"])
            requests.append(item)
        recent = q("SELECT id,body FROM sg_reports WHERE account=? AND mode='uploaded' ORDER BY created DESC LIMIT 20",
                   (space.owner,)).fetchall() if space.role == "operator" and cfg else []
        choices = []
        for key, raw in recent:
            report = json.loads(raw)
            flow, contract, request = _identity(report)
            if not flow or not report.get("can_pay"):
                continue
            try:
                amount = _validate(q, space, key, report)
            except WorkspaceError:
                continue
            choices.append(dict(report_id=key, contract_no=contract, request_no=request,
                                amount=format(amount, ".2f"), version=len(history[flow])))
    return dict(policy=cfg, requests=sorted(requests, key=lambda x:x["created"], reverse=True),
                tasks=tasks, choices=choices)
