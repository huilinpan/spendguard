"""SG-80：版本化离线数据交换（CSV/JSON 合成样本、字段字典、兼容预检、原子导入与授权回读导出）。

硬约束：
1. 仅支持本地离线文件/JSON 报文与测试替身，严禁接入外部 ERP、银行、税务、消息或账本服务。
2. 显式版本化 schema_version：支持 v1（旧格式，默认 CNY）与 v2（新增可选字段 currency/external_source_system/source_ref_ext），未知版本一律 400 拒绝。
3. 逐项拦截：未知版本、混币批次、同来源键/同流水号冲突、危险公式单元格（= + @ \\t \\r）、非法金额与日期；任何行出错整批原子回滚，绝不留半批。
4. 重复提交完全一致批次幂等跳过（duplicate=True）；授权导出（仅 admin/auditor/solo）对公式前缀安全转义，导出回读后金额与来源 100% 吻合。
"""
from __future__ import annotations

import csv
from decimal import Decimal
import re
from datetime import date, datetime, timezone
import unicodedata
from hashlib import sha256
import io
import json
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.money import Currency, Money
from ..contracts.reconciliation import BankEntry, OpenItem
from . import reconciliation as recon_app, scopes, team
from .workspace import WorkspaceError

SUPPORTED_VERSIONS: tuple[str, ...] = ("v1", "v2")
ExchangeDataset = Literal["open_items", "bank_entries"]
ExchangeFormat = Literal["json", "csv"]

DANGEROUS_CELL_PREFIXES: tuple[str, ...] = ("=", "+", "@", "\t", "\r")
DANGEROUS_TEXT_ONLY_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")

FIELD_DICTIONARY: dict[str, Any] = {
    "supported_versions": list(SUPPORTED_VERSIONS),
    "offline_only": True,
    "external_integrations_connected": False,
    "dangerous_cell_policy": "导入文本字段禁止以 = + - @ \\t \\r 开头；导出时对可疑前缀单引号转义防电子表格公式注入。",
    "datasets": {
        "open_items": {
            "v1_fields": ["direction", "source_type", "source_ref", "contract_no", "counterparty", "original_amount", "issued_on", "due_on", "note"],
            "v2_optional_fields": ["currency", "external_source_system", "source_ref_ext"],
            "csv_header_v1": recon_app.OPEN_ITEM_CSV_HEADER,
            "csv_header_v2": recon_app.OPEN_ITEM_CSV_HEADER + ",币种,外部来源系统,外部扩展单号",
            "idempotency_key": "(direction, source_type, source_ref)",
        },
        "bank_entries": {
            "v1_fields": ["account_label", "bank_txn_id", "direction", "booked_on", "amount", "counterparty", "memo"],
            "v2_optional_fields": ["currency", "external_source_system", "source_ref_ext"],
            "csv_header_v1": recon_app.BANK_CSV_HEADER,
            "csv_header_v2": recon_app.BANK_CSV_HEADER + ",币种,外部来源系统,外部扩展单号",
            "idempotency_key": "(account_label, bank_txn_id)",
            "manual_review_key": "(batch_id, content_digest, occurrence)",
        },
    },
}


class ExchangeImportRequest(BaseModel):
    """版本化离线数据交换预检或原子导入请求（支持 CSV 与 JSON）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    schema_version: str = Field(min_length=1, max_length=16)
    dataset: ExchangeDataset
    format: ExchangeFormat
    batch_id: str = Field(min_length=1, max_length=64)
    expected_currency: str | None = Field(default=None, min_length=3, max_length=8)
    csv_text: str | None = Field(default=None, max_length=500_000)
    records: list[dict[str, Any]] | None = None
    # Keep pasted JSON intact through the browser, including integers above 2**53.
    records_text: str | None = Field(default=None, max_length=500_000)


def decode_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate key")
        return obj

    def invalid(_):
        raise ValueError("non-finite")

    try:
        return json.loads(raw, object_pairs_hook=unique, parse_float=Decimal, parse_constant=invalid)
    except (ValueError, RecursionError) as exc:
        raise WorkspaceError("JSON 格式错误、字段重复或含非有限数字", 400) from exc


def _company(space, label: str = "离线数据交换") -> None:
    if not space.company:
        raise WorkspaceError(f"{label}仅限已登录企业使用", 403)


def _is_dangerous_text(val: str) -> bool:
    if not val:
        return False
    normalized = unicodedata.normalize("NFKC", val)
    for ch in normalized:
        if ch in "\t\r\n":
            return True
        if ch.isspace() or unicodedata.category(ch) == "Cf":
            continue
        return ch in DANGEROUS_TEXT_ONLY_PREFIXES
    return False


def _safe_csv_cell(val: str) -> str:
    if _is_dangerous_text(val):
        return "'" + val
    return val


def _parse_date_strict(raw: Any, label: str) -> date:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if not isinstance(raw, str) or len(raw.strip()) != 10:
        raise ValueError(f"{label} 须为 YYYY-MM-DD")
    return date.fromisoformat(raw.strip())


def _parse_pos_money(raw: Any, cur: str) -> Money:
    if type(raw) not in (str, int) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(raw).strip()):
        raise ValueError("金额须为十进制字符串或整数")
    try:
        return recon_app._parse_pos_money(str(raw), cur, "交换")
    except WorkspaceError as exc:
        raise ValueError(str(exc)) from exc


_DIR_OPEN_MAP = {"应收": "receivable", "应付": "payable", "receivable": "receivable", "payable": "payable"}
_SRC_OPEN_MAP = {
    "付款申请": "payment_request", "发票": "invoice", "合同节点": "contract_node", "手工": "manual",
    "payment_request": "payment_request", "invoice": "invoice", "contract_node": "contract_node", "manual": "manual",
}
_DIR_BANK_MAP = {"收入": "inflow", "支出": "outflow", "inflow": "inflow", "outflow": "outflow"}


def _decode_rows(body: ExchangeImportRequest) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    if body.schema_version not in SUPPORTED_VERSIONS:
        errors.append({
            "row_no": 0, "field": "schema_version", "code": "unknown_schema_version",
            "message": f"不支持的交换协议版本 {body.schema_version}（仅支持 {', '.join(SUPPORTED_VERSIONS)}）",
        })
        return [], errors

    supplied = [body.csv_text is not None, body.records is not None, body.records_text is not None]
    if sum(supplied) > 1 or (any(supplied) and supplied[0] != (body.format == "csv")):
        return [], [{"row_no": 0, "field": "format", "code": "ambiguous_payload",
                     "message": "请只提交一种与格式一致的数据"}]
    if body.format == "json":
        try:
            records = decode_json(body.records_text) if body.records_text is not None else body.records
        except WorkspaceError as exc:
            return [], [{"row_no": 0, "field": "records", "code": "invalid_record", "message": str(exc)}]
        if not isinstance(records, list) or not records or not all(isinstance(r, dict) for r in records):
            errors.append({"row_no": 0, "field": "records", "code": "empty_payload", "message": "JSON 格式必须提供非空 records 数组"})
            return [], errors
        return records, errors

    if not body.csv_text or not body.csv_text.strip():
        errors.append({"row_no": 0, "field": "csv_text", "code": "empty_payload", "message": "CSV 格式必须提供非空 csv_text"})
        return [], errors

    reader = csv.DictReader(io.StringIO(body.csv_text.lstrip("\ufeff"), newline=""), strict=True)
    if not reader.fieldnames:
        errors.append({"row_no": 0, "field": "csv_text", "code": "missing_header", "message": "CSV 缺少表头"})
        return [], errors

    dictionary = FIELD_DICTIONARY["datasets"][body.dataset]
    aliases = dict(zip(dictionary["csv_header_v2"].split(","),
                       dictionary["v1_fields"] + dictionary["v2_optional_fields"], strict=True))
    names = [aliases.get(name, name) for name in reader.fieldnames]
    if len(names) != len(set(names)) or set(names) - set(aliases.values()):
        return [], [{"row_no": 0, "field": "csv_text", "code": "invalid_header",
                     "message": "CSV 表头含重复或未知字段"}]

    rows: list[dict[str, Any]] = []
    for raw_row in reader:
        if None in raw_row or None in raw_row.values():
            errors.append({"row_no": reader.line_num, "field": "csv_text", "code": "invalid_record",
                           "message": "CSV 数据列数与表头不一致"})
            continue
        # 不先 strip 文本，保留原始控制字符供 JSON/CSV 共用的安全检查。
        rows.append({aliases.get(name, name): value for name, value in raw_row.items()})
    if not rows:
        errors.append({"row_no": 0, "field": "csv_text", "code": "empty_payload", "message": "CSV 仅有表头无数据行"})
    return rows, errors


def _validate_and_build(q, owner: str, body: ExchangeImportRequest) -> dict[str, Any]:
    try:
        raw_rows, errors = _decode_rows(body)
    except csv.Error:
        raw_rows, errors = [], [{"row_no": 0, "field": "csv_text", "code": "invalid_record",
                                 "message": "CSV 引号或列格式无效"}]
    if errors:
        return {"ok": False, "errors": errors, "to_insert": [], "duplicates": 0, "currencies": []}

    parsed_models: list[Any] = []
    currencies_seen: set[str] = set()
    v2_optional_keys = {"currency", "external_source_system", "source_ref_ext"}

    allowed = set(FIELD_DICTIONARY["datasets"][body.dataset]["v1_fields"]) | v2_optional_keys
    for idx, row in enumerate(raw_rows, start=1):
        if set(row) - allowed or any(v is not None and not isinstance(v, str)
                                     for k, v in row.items() if k not in ("original_amount", "amount")):
            errors.append({"row_no": idx, "field": "row", "code": "invalid_record",
                           "message": "包含未定义字段或非法文本类型"})
            continue
        # 1. v1 格式不允许出现未声明的 v2 专属非空可选字段以外的未知字段
        if body.schema_version == "v1":
            unknown_v1 = [k for k, v in row.items() if k in v2_optional_keys and v not in (None, "")]
            if unknown_v1:
                errors.append({
                    "row_no": idx, "field": unknown_v1[0], "code": "v2_field_in_v1_schema",
                    "message": f"v1 旧协议不支持字段 {unknown_v1}，请升级至 schema_version='v2'",
                })
                continue

        # 2. 危险公式单元格拦截（覆盖全部文本列）
        text_fields = (
            ("source_ref", "contract_no", "counterparty", "note", "external_source_system", "source_ref_ext")
            if body.dataset == "open_items"
            else ("account_label", "bank_txn_id", "counterparty", "memo", "external_source_system", "source_ref_ext")
        )
        danger_hit = False
        for tf in text_fields:
            val = row.get(tf)
            if isinstance(val, str) and _is_dangerous_text(val):
                errors.append({
                    "row_no": idx, "field": tf, "code": "dangerous_cell",
                    "message": f"第 {idx} 行字段 {tf} 包含危险公式/控制字符前缀，禁止导入",
                })
                danger_hit = True
        if danger_hit:
            continue

        cur = str(row.get("currency") or "CNY").strip().upper()
        currencies_seen.add(cur)

        source = {key: (row.get(key) or "").strip() or None
                  for key in ("external_source_system", "source_ref_ext")}

        try:
            if body.dataset == "open_items":
                d_val = _DIR_OPEN_MAP.get(str(row.get("direction", "")).strip())
                st_val = _SRC_OPEN_MAP.get(str(row.get("source_type", "")).strip())
                if not d_val or not st_val:
                    raise ValueError("方向或来源类型无效")
                money = _parse_pos_money(row.get("original_amount"), cur)
                issued = _parse_date_strict(row.get("issued_on"), "开单日")
                due = _parse_date_strict(row.get("due_on"), "到期日")
                item = OpenItem(
                    counterparty=str(row.get("counterparty") or "").strip(),
                    direction=d_val,  # type: ignore[arg-type]
                    source_type=st_val,  # type: ignore[arg-type]
                    source_ref=str(row.get("source_ref") or "").strip(),
                    contract_no=(str(row.get("contract_no")).strip() if row.get("contract_no") else None),
                    original_amount=money,
                    issued_on=issued,
                    due_on=due,
                    batch_id=body.batch_id,
                    note=(row.get("note") or "").strip(), **source,
                )
                parsed_models.append(item)
            else:
                d_val = _DIR_BANK_MAP.get(str(row.get("direction", "")).strip())
                if not d_val:
                    raise ValueError("银行流水方向无效")
                money = _parse_pos_money(row.get("amount"), cur)
                booked = _parse_date_strict(row.get("booked_on"), "交易日")
                txn_id = (str(row.get("bank_txn_id")).strip() if row.get("bank_txn_id") else None) or None
                entry = BankEntry(
                    account_label=str(row.get("account_label") or "").strip(),
                    bank_txn_id=txn_id,
                    direction=d_val,  # type: ignore[arg-type]
                    booked_on=booked,
                    amount=money,
                    counterparty=str(row.get("counterparty") or "").strip(),
                    memo=(row.get("memo") or "").strip(), **source,
                    batch_id=body.batch_id,
                    status="imported" if txn_id else "pending_identity",
                    review_reason="" if txn_id else "缺少稳定银行流水号，转入待核实队列",
                )
                parsed_models.append(entry)
        except ValueError:
            errors.append({"row_no": idx, "field": "row", "code": "invalid_record",
                           "message": f"第 {idx} 行字段、日期或币种金额精度无效"})

    # 3. 混币检查：单批内禁止混币；若指定 expected_currency 亦须一致
    if len(currencies_seen) > 1:
        errors.append({
            "row_no": 0, "field": "currency", "code": "mixed_currency_in_batch",
            "message": f"同一交换批次禁止混币（检测到 {', '.join(sorted(currencies_seen))}）",
        })
    elif body.expected_currency and currencies_seen and next(iter(currencies_seen)) != body.expected_currency.upper():
        errors.append({
            "row_no": 0, "field": "currency", "code": "currency_mismatch",
            "message": f"批次币种 {next(iter(currencies_seen))} 与预期币种 {body.expected_currency.upper()} 不符",
        })

    if errors:
        return {"ok": False, "errors": errors, "to_insert": [], "duplicates": 0, "currencies": sorted(currencies_seen)}

    # 4. 批内及与既有台账的幂等重复 / 同号内容冲突校验
    items = body.dataset == "open_items"
    book = recon_app._load_open_items(q, owner) if items else recon_app._load_bank_entries(q, owner)
    try:
        to_insert, duplicates, manual = recon_app.plan_import(q, owner, book, parsed_models)
    except WorkspaceError as exc:
        errors.append({"row_no": getattr(exc, "row_no", 0),
                       "field": "source_ref" if items else getattr(exc, "field", "account_label"),
                       "code": "conflicting_source_key" if exc.status == 409 else "invalid_record",
                       "message": str(exc)})
        return {"ok": False, "errors": errors, "to_insert": [], "duplicates": 0,
                "currencies": sorted(currencies_seen)}
    return {
        "ok": True,
        "errors": [],
        "to_insert": to_insert,
        "duplicates": duplicates,
        "base_ver": book.version,
        "manual": manual,
        "currencies": sorted(currencies_seen),
    }


def get_exchange_schema() -> dict[str, Any]:
    return FIELD_DICTIONARY


def preflight_exchange(space, body: ExchangeImportRequest) -> dict[str, Any]:
    """导入前只读预检：不写入任何记录，返回逐行错误回执与幂等跳过数。"""
    _company(space)
    with space.db.transaction() as q:
        if space.actor:
            team.current(q, space)
            scopes.current(q, space, "post_exchange_preflight")
        chk = _validate_and_build(q, space.owner, body)
    return {
        "company": space.company,
        "batch_id": body.batch_id,
        "schema_version": body.schema_version,
        "dataset": body.dataset,
        "format": body.format,
        "preflight_only": True,
        "manual_review_count": chk.get("manual", 0),
        "ok": chk["ok"],
        "would_insert": len(chk["to_insert"]),
        "duplicate_skipped": chk["duplicates"],
        "currencies": chk["currencies"],
        "errors": chk["errors"],
        "atomic_committed": False,
    }


def import_exchange(space, body: ExchangeImportRequest) -> dict[str, Any]:
    """原子导入：任一行校验/冲突失败整批回滚（绝不留半批），重复批次幂等跳过。"""
    _company(space)
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳岗可执行离线数据交换入账导入", 403)
    with space.db.transaction() as q:
        if space.db.url:
            q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()
        if space.actor:
            team.current(q, space)
            scopes.current(q, space, "post_exchange_import")
        chk = _validate_and_build(q, space.owner, body)
        if not chk["ok"]:
            codes = {e["code"] for e in chk["errors"]}
            status = 409 if "conflicting_source_key" in codes else 400
            first_msg = chk["errors"][0]["message"]
            raise WorkspaceError(f"离线交换导入失败（整批回滚，零半批落账）：{first_msg}", status)

        ver = chk["base_ver"]
        table = "sg_open_items" if body.dataset == "open_items" else "sg_bank_entries"
        for rec in chk["to_insert"]:
            ver += 1
            added = q(
                f"INSERT INTO {table}(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
                (space.owner, ver, rec.model_dump_json()),
            )
            if not added.rowcount:
                raise WorkspaceError("离线交换导入并发冲突，已整批回滚", 409)

    return {
        "company": space.company,
        "batch_id": body.batch_id,
        "schema_version": body.schema_version,
        "dataset": body.dataset,
        "format": body.format,
        "ok": True,
        "inserted_count": len(chk["to_insert"]),
        "manual_review_count": chk["manual"],
        "duplicate_skipped": chk["duplicates"],
        "duplicate_batch": len(chk["to_insert"]) == 0 and chk["duplicates"] > 0,
        "new_version": ver,
        "currencies": chk["currencies"],
        "atomic_committed": True,
        "errors": [],
    }


def export_exchange(space, *, dataset: ExchangeDataset, fmt: ExchangeFormat = "json",
                    currency: str | None = None) -> dict[str, Any]:
    """授权导出（仅 admin/auditor/solo）：输出带版本与校验和的 JSON 或防注入 CSV，支持精确回读复核。"""
    _company(space, "授权数据导出")
    if space.role not in ("admin", "auditor", "solo"):
        raise WorkspaceError("仅管理员或审计岗可导出离线交换数据", 403)
    if dataset not in ("open_items", "bank_entries"):
        raise WorkspaceError(f"不支持导出数据集：{dataset}", 400)
    if currency is not None and currency not in get_args(Currency):
        raise WorkspaceError("请选择支持的导出币种", 400)
    if fmt not in ("json", "csv"):
        raise WorkspaceError(f"不支持导出格式：{fmt}", 400)

    with space.db.transaction() as q:
        if space.actor:
            team.current(q, space)
            scopes.current(q, space, "get_exchange_export")
        if dataset == "open_items":
            book = recon_app._load_open_items(q, space.owner)
            rows = [
                {
                    "direction": it.direction,
                    "source_type": it.source_type,
                    "source_ref": it.source_ref,
                    "contract_no": it.contract_no or "",
                    "counterparty": it.counterparty,
                    "original_amount": format(it.original_amount.amount, ".2f"),
                    "currency": it.original_amount.currency,
                    "issued_on": it.issued_on.isoformat(),
                    "due_on": it.due_on.isoformat(),
                    "note": it.note,
                    "external_source_system": it.external_source_system or "",
                    "source_ref_ext": it.source_ref_ext or "",
                }
                for it in book.items if currency is None or it.original_amount.currency == currency
            ]
            ver = book.version
        else:
            book_b = recon_app._load_bank_entries(q, space.owner)
            rows = [
                {
                    "account_label": e.account_label,
                    "bank_txn_id": e.bank_txn_id or "",
                    "direction": e.direction,
                    "booked_on": e.booked_on.isoformat(),
                    "amount": format(e.amount.amount, ".2f"),
                    "currency": e.amount.currency,
                    "counterparty": e.counterparty,
                    "memo": e.memo,
                    "external_source_system": e.external_source_system or "",
                    "source_ref_ext": e.source_ref_ext or "",
                }
                for e in book_b.entries if currency is None or e.amount.currency == currency
            ]
            ver = book_b.version

    digest = sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    out: dict[str, Any] = {
        "company": space.company,
        "schema_version": "v2",
        "dataset": dataset,
        "format": fmt,
        "source_version": ver,
        "record_count": len(rows),
        "content_sha256": digest,
        "exported_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "offline_only": True,
    }
    if currency is not None:
        out["currency"] = currency
    if fmt == "json":
        out["records"] = rows
    else:
        buf = io.StringIO()
        dictionary = FIELD_DICTIONARY["datasets"][dataset]
        fields = dictionary["v1_fields"] + dictionary["v2_optional_fields"]
        writer = csv.writer(buf)
        writer.writerow(dictionary["csv_header_v2"].split(","))
        for row in rows:
            writer.writerow([_safe_csv_cell(row[key]) for key in fields])
        out["csv_text"] = buf.getvalue()
    return out


__all__ = [
    "DANGEROUS_CELL_PREFIXES",
    "ExchangeImportRequest",
    "FIELD_DICTIONARY",
    "SUPPORTED_VERSIONS",
    "export_exchange",
    "get_exchange_schema",
    "import_exchange",
    "preflight_exchange",
]
