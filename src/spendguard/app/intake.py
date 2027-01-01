"""Offline page and CSV intake. Receipts keep hashes, source text expires with drafts."""
from __future__ import annotations

import csv
import io
import json
import re
import secrets
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from ..contracts.page_split import PageInput
from ..ingest.page_split import split_and_group
from ..ingest.providers import FIELD_SCHEMA
from ..ingest.session import DraftSession, SessionNotFound
from ..ingest.types import DocType, Extraction, FieldCandidate, PageText
from ..ingest.values import ComposeError, _parse_amount
from ..ingest.verify import verify_against_source
from ..sensitive import private_fields
from . import ingest_api, scopes, team
from .transactions import enterprise_write
from .workspace import WorkspaceError, _digest

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_intake_batches (
        owner TEXT NOT NULL REFERENCES sg_accounts(id), batch_key TEXT NOT NULL, group_id TEXT NOT NULL,
        source_digest TEXT NOT NULL, review_digest TEXT NOT NULL, actor TEXT NOT NULL,
        receipt TEXT NOT NULL, PRIMARY KEY(owner,batch_key,group_id))""",
    "CREATE INDEX IF NOT EXISTS sg_intake_source ON sg_intake_batches(owner,source_digest)",
)

PageNo = Annotated[StrictInt, Field(ge=1, le=100000)]
FIELDS = set().union(*FIELD_SCHEMA.values())
AMOUNTS = {"total_amount", "requested_amount", "amount"}


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Page(Model):
    page_no: PageNo
    text: str = Field(max_length=30000)


class Source(Model):
    batch_key: str = Field(pattern=r"^[\w.-]{1,48}$")
    pages: tuple[Page, ...] = Field(default=(), max_length=100)
    csv_text: str = Field(default="", max_length=3000000)
    mapping: dict[str, str] = Field(default_factory=dict, max_length=60)

    @model_validator(mode="after")
    def one_source(self):
        if bool(self.pages) == bool(self.csv_text) or self.pages and self.mapping:
            raise ValueError("请选择一种来源")
        return self


class Review(Model):
    source: Source
    preview: str = Field(pattern=r"^[a-f0-9]{64}$")
    group_id: str = Field(pattern=r"^GRP-\d{2,3}$")
    selection: dict[DocType, tuple[PageNo, ...]]
    verified: StrictBool
    note: str = Field(min_length=1, max_length=200)


def _fingerprint(value):
    return _digest(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def _parse(body):
    errors, pages, fields, positions = [], {}, {}, {}

    def error(row, field, reason):
        if len(errors) < 50:
            errors.append(dict(row=row, field=field, reason=reason))

    def add(row, number, text, values):
        if number in pages:
            return error(row, "page_no", "页码重复")
        if len(text) > 30000:
            return error(row, "text", "单页最多三万字")
        for name in values.keys() & AMOUNTS:
            raw = values[name]
            try:
                if not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,2})?", raw):
                    raise ValueError
                _parse_amount(raw, name)
            except (ComposeError, ValueError):
                error(row, name, "请输入正金额，最多两位小数")
        pages[number] = PageInput(page_no=number, text=text, filename="intake.txt")
        fields[number] = values
        positions[number] = row

    if body.pages:
        for i, page in enumerate(body.pages, 1):
            add(i, page.page_no, page.text, {})
    else:
        reader = csv.reader(io.StringIO(body.csv_text.lstrip("\ufeff"), newline=""), strict=True)
        mapping = body.mapping or {"page_no":"page_no", "text":"text"}
        try:
            header = next(reader, [])
            if not {"page_no","text"} <= mapping.keys() or not set(mapping) <= FIELDS | {"page_no","text"}:
                error(1, "mapping", "缺少页码、原文或包含不支持的字段")
            if (len(header) != len(set(header)) or len(set(mapping.values())) != len(mapping)
                    or not set(mapping.values()) <= set(header) or "" in header):
                error(1, "mapping", "表头缺失、为空或重复映射")
            if not errors:
                for i, row in enumerate(reader, 2):
                    if i > 101:
                        error(i, "rows", "最多一百页")
                        break
                    if len(row) != len(header):
                        error(i, "columns", "列数与表头不一致")
                        continue
                    raw = dict(zip(header, row))
                    values = {k:raw[v].strip() for k,v in mapping.items()}
                    number, text = values.pop("page_no"), values.pop("text")
                    if not re.fullmatch(r"[1-9][0-9]{0,5}", number) or int(number)>100000:
                        error(i, "page_no", "页码须为 1 至 100000 的整数")
                        continue
                    add(i, int(number), text, {k:v for k,v in values.items() if v})
        except csv.Error:
            error(reader.line_num, "csv", "请检查引号、换行及字段长度")
    if not pages and not errors:
        error(1, "rows", "缺少原始页")
    return pages, fields, positions, errors


def _prepare(space, body):
    if private_fields(body.model_dump()):
        raise WorkspaceError("请先脱敏再导入", 400)
    pages, fields, positions, errors = _parse(body)
    if errors:
        return {"errors":errors, "auto_approved":False}, None
    split = split_and_group(list(pages.values()))
    for item in split.page_classifications:
        if item.predicted_type in FIELD_SCHEMA:
            for name in sorted(fields[item.page_no].keys() - FIELD_SCHEMA[item.predicted_type].keys()):
                errors.append(dict(row=positions[item.page_no], field=name, reason="字段与单据类型不符"))
    if errors:
        return {"errors":errors[:50], "auto_approved":False}, None
    source = _fingerprint([(n, pages[n].text, fields[n]) for n in sorted(pages)])
    preview = _fingerprint([space.owner, space.actor, space.member_version, scopes.context_id(space),
                            body.batch_key, source])
    result = split.model_dump(mode="json") | dict(preview=preview, errors=[], existing=[])
    return result, (source, pages, fields, split)


def _read(q, space, op):
    if not space.company or not space.actor or not team.allowed(space.role, op, "GET" if op=="intake_page" else "POST"):
        raise WorkspaceError("当前岗位无此操作权限", 403)
    team.current(q, space)
    scopes.current(q, space, op)


def _existing(q, space, key, source):
    result = {}
    rows = q("SELECT batch_key,group_id,source_digest,review_digest,receipt FROM sg_intake_batches "
             "WHERE owner=? AND (batch_key=? OR source_digest=?)", (space.owner,key,source)).fetchall()
    for batch, group, saved, review, receipt in rows:
        if key != batch or saved != source:
            raise WorkspaceError("批次号与原页清单不一致，请核对已有批次", 409)
        result[group] = (review, json.loads(receipt))
    return result


def preview(space, body):
    with space.db.transaction() as q:
        _read(q, space, "intake_preview")
        result, parsed = _prepare(space, body)
        if parsed:
            result["existing"] = sorted(_existing(q, space, body.batch_key, parsed[0]))
        return result


def _verify_selection(body, pages, split):
    group = next((g for g in split.groups if g.group_id==body.group_id), None)
    if not group or set(body.selection) != set(DocType):
        raise WorkspaceError("请补齐同一采购的五类单据", 409)
    numbers = [n for nums in body.selection.values() for n in nums]
    excluded = set(split.blank_or_noise_pages + split.duplicate_pages + split.ambiguous_pages)
    if (len(numbers) != len(set(numbers)) or set(numbers) & excluded
            or not set(numbers) <= set(group.all_pages)):
        raise WorkspaceError("归组存在重复页、歧义页或其他采购的页面", 409)
    checked = split_and_group([pages[n] for n in sorted(numbers)])
    if len(checked.groups)!=1 or not checked.groups[0].complete_five_docs:
        raise WorkspaceError("采购关联不完整，请人工复核", 409)
    classes = {c.page_no:c for c in split.page_classifications}
    for kind, selected in body.selection.items():
        allowed = set(group.pages_by_type.get(kind.value, ())) - excluded
        if (not selected or tuple(sorted(selected)) != selected or not set(selected) <= allowed
                or checked.groups[0].pages_by_type.get(kind.value) != selected
                or sum(not classes[n].is_continuation for n in selected) != 1
                or any(classes[n].is_continuation for n in allowed-set(selected))):
            raise WorkspaceError("每类单据须选择一张首页并保留全部续页", 409)
    for field in ("extracted_contract_no","extracted_po_no","extracted_invoice_no","extracted_request_no"):
        if len({getattr(classes[n],field) for n in numbers} - {None}) > 1:
            raise WorkspaceError("单据编号冲突，请重新核对", 409)
    return classes


def _draft(kind, numbers, pages, fields, classes, review, source):
    originals = [PageText(pages[n].text,n) for n in numbers]
    candidates = {}
    for n in numbers:
        c = classes[n]
        labels = {"contract_no":c.extracted_contract_no, "po_no":c.extracted_po_no,
                  "invoice_no":c.extracted_invoice_no, "request_no":c.extracted_request_no}
        schema = FIELD_SCHEMA[kind]
        if not fields[n].keys() <= schema.keys():
            raise WorkspaceError(f"第 {n} 页映射字段与单据类型不符", 400)
        values = {k:v for k,v in labels.items() if v and k in schema}
        for name, value in fields[n].items():
            if name in values and value != values[name]:
                raise WorkspaceError(f"第 {n} 页编号与原文不符", 409)
            values[name] = value
        for name,value in values.items():
            if name in candidates and candidates[name].value != value:
                raise WorkspaceError(f"第 {n} 页字段与前页冲突", 409)
            candidates[name] = FieldCandidate(value, 0, page=n)
    extraction = Extraction(kind, candidates, "intake", page_count=len(numbers))
    checked, _ = verify_against_source(extraction, originals)
    raw = {str(p.page_no):p.text for p in originals}
    meta = dict(batch_key=review.source.batch_key, group_id=review.group_id,
                source_digest=source, pages=list(numbers), note=review.note,
                page_hashes={n:_digest(text) for n,text in raw.items()})
    return DraftSession(secrets.token_urlsafe(16), kind, f"{kind.value}-{numbers[0]}.txt",
                        _fingerprint(raw), checked,
                        source_preview="\n".join(f"第 {p.page_no} 页\n{p.text}" for p in originals)[:4000],
                        intake={"metadata":meta,"raw":raw})


def stage(space, body):
    if not body.verified or not body.note.strip() or private_fields(body.note):
        raise WorkspaceError("须人工核实归组并填写脱敏说明", 400)
    result, parsed = _prepare(space, body.source)
    if not parsed or not secrets.compare_digest(result["preview"], body.preview):
        raise WorkspaceError("预检已变化，请重新预览", 409)
    source, pages, fields, split = parsed
    classes = _verify_selection(body, pages, split)
    key = body.source.batch_key
    signature = _fingerprint([body.selection, body.note, space.actor, space.member_version])
    with enterprise_write(space, "intake_stage") as (bound, q):
        prior = _existing(q, space, key, source).get(body.group_id)
        if prior:
            if prior[0] != signature:
                raise WorkspaceError("此分组已建单，请核对原审批前草稿", 409)
            ids = prior[1]
        else:
            drafts = [_draft(k, body.selection[k], pages, fields, classes, body, source) for k in DocType]
            bound.save_drafts(drafts)
            ids = {d.doc_type.value:d.sid for d in drafts}
            q("INSERT INTO sg_intake_batches VALUES (?,?,?,?,?,?,?)",
              (space.owner, key, body.group_id, source, signature, space.actor, json.dumps(ids)))
        try:
            docs = {kind:ingest_api.draft_view(bound.get(sid)) for kind,sid in ids.items()}
        except SessionNotFound as exc:
            raise WorkspaceError("原始页已过期，不可恢复或替换", 410) from exc
        return dict(batch_key=key, group_id=body.group_id, duplicate=bool(prior), documents=docs)


def source_page(space, session_id, page_no):
    with space.db.transaction() as q:
        _read(q, space, "intake_page")
    try:
        draft = space.get(session_id)
    except SessionNotFound as exc:
        raise WorkspaceError("未找到有效原页", 404) from exc
    intake = draft.intake
    if not intake or str(page_no) not in intake["raw"] or _fingerprint(intake["raw"]) != draft.source_hash:
        raise WorkspaceError("未找到有效原页", 404)
    text = intake["raw"][str(page_no)]
    return dict(page_no=page_no, text=text, sha256=_digest(text), batch=intake["metadata"])
