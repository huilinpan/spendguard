"""SG-80：版本化离线数据交换与兼容测试（旧格式 v1、新增可选字段 v2、未知版本、混币、同号冲突、重复批次、危险单元格、失败零半批与导出回读一致）。"""
from __future__ import annotations

from datetime import date
import json
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from payment_story import story
from spendguard.app import exchange_v54, reconciliation
from spendguard.app.workspace import Database, WorkspaceError

D01 = date(2026, 6, 1)
D15 = date(2026, 6, 15)


@pytest.fixture
def env():
    db = Database()
    try:
        users = story(db)
        yield db, users
    finally:
        db.close()


def test_versioned_exchange_v1_v2_unknown_mixed_currency_conflict_duplicate_dangerous_cell_and_roundtrip(env) -> None:
    """验收：逐项验证 v1/v2/未知版本/混币/同号冲突/重复批次/危险单元格；失败零半批；导出回读金额与来源完全相符。"""
    _, users = env
    op, cash, auditor = users[1], users[4], users[5]

    schema_doc = exchange_v54.get_exchange_schema()
    assert schema_doc["offline_only"] is True
    assert schema_doc["external_integrations_connected"] is False
    assert schema_doc["supported_versions"] == ["v1", "v2"]

    # 1. 旧格式 v1 CSV 兼容导入（默认 CNY）
    v1_csv = "\n".join([
        reconciliation.OPEN_ITEM_CSV_HEADER,
        "应付,发票,EX-V1-01,CT-80,合成供应商甲,1200.50,2026-06-01,2026-06-15,旧版导入",
    ])
    pf1 = exchange_v54.preflight_exchange(
        auditor,
        exchange_v54.ExchangeImportRequest(schema_version="v1", dataset="open_items", format="csv", batch_id="B-V1", csv_text=v1_csv),
    )
    assert pf1["ok"] is True and pf1["would_insert"] == 1 and pf1["atomic_committed"] is False
    imp1 = exchange_v54.import_exchange(
        cash,
        exchange_v54.ExchangeImportRequest(schema_version="v1", dataset="open_items", format="csv", batch_id="B-V1", csv_text=v1_csv),
    )
    assert imp1["ok"] is True and imp1["inserted_count"] == 1 and imp1["atomic_committed"] is True

    # 2. 重复批次幂等（重复导入完全相同内容 -> duplicate_batch=True, inserted_count=0）
    dup1 = exchange_v54.import_exchange(
        cash,
        exchange_v54.ExchangeImportRequest(schema_version="v1", dataset="open_items", format="csv", batch_id="B-V1-DUP", csv_text=v1_csv),
    )
    assert dup1["duplicate_batch"] is True and dup1["inserted_count"] == 0 and dup1["duplicate_skipped"] == 1

    # 3. 新版 v2 JSON 带可选字段（currency / external_source_system / source_ref_ext）
    v2_records = [
        {
            "direction": "payable", "source_type": "invoice", "source_ref": "EX-V2-01",
            "contract_no": "CT-80", "counterparty": "合成供应商乙", "original_amount": "850.25",
            "issued_on": "2026-06-01", "due_on": "2026-06-15", "note": "v2扩展",
            "currency": "CNY", "external_source_system": "LOCAL-STUB-ERP", "source_ref_ext": "EXT-9001",
        }
    ]
    imp2 = exchange_v54.import_exchange(
        cash,
        exchange_v54.ExchangeImportRequest(schema_version="v2", dataset="open_items", format="json", batch_id="B-V2", records=v2_records),
    )
    assert imp2["inserted_count"] == 1
    ver_before_faults = imp2["new_version"]

    # 4. 未知版本 v99 -> 预检返回 unknown_schema_version，导入拒绝 400
    pf_unk = exchange_v54.preflight_exchange(
        auditor,
        exchange_v54.ExchangeImportRequest(schema_version="v99", dataset="open_items", format="json", batch_id="B-UNK", records=v2_records),
    )
    assert pf_unk["ok"] is False and pf_unk["errors"][0]["code"] == "unknown_schema_version"
    with pytest.raises(WorkspaceError) as e_unk:
        exchange_v54.import_exchange(
            cash,
            exchange_v54.ExchangeImportRequest(schema_version="v99", dataset="open_items", format="json", batch_id="B-UNK", records=v2_records),
        )
    assert e_unk.value.status == 400

    # 5. 混币批次（第 1 行 CNY + 第 2 行 USD）-> 整批拒绝 400 且零半批落账！
    mixed_records = [
        {
            "direction": "payable", "source_type": "invoice", "source_ref": "EX-MIX-1",
            "counterparty": "甲", "original_amount": "100.00", "issued_on": "2026-06-01", "due_on": "2026-06-15", "currency": "CNY",
        },
        {
            "direction": "payable", "source_type": "invoice", "source_ref": "EX-MIX-2",
            "counterparty": "乙", "original_amount": "200.00", "issued_on": "2026-06-01", "due_on": "2026-06-15", "currency": "USD",
        },
    ]
    pf_mix = exchange_v54.preflight_exchange(
        auditor,
        exchange_v54.ExchangeImportRequest(schema_version="v2", dataset="open_items", format="json", batch_id="B-MIX", records=mixed_records),
    )
    assert pf_mix["ok"] is False and any(e["code"] == "mixed_currency_in_batch" for e in pf_mix["errors"])
    with pytest.raises(WorkspaceError) as e_mix:
        exchange_v54.import_exchange(
            cash,
            exchange_v54.ExchangeImportRequest(schema_version="v2", dataset="open_items", format="json", batch_id="B-MIX", records=mixed_records),
        )
    assert e_mix.value.status == 400

    # 6. 同号内容冲突（第 1 行正常新单 + 第 2 行复用 EX-V1-01 但金额改为 9999.99）-> 整批拒绝 409，第 1 行绝不残留半批！
    conflict_records = [
        {
            "direction": "payable", "source_type": "invoice", "source_ref": "EX-HALF-CHECK",
            "counterparty": "丙", "original_amount": "300.00", "issued_on": "2026-06-01", "due_on": "2026-06-15",
        },
        {
            "direction": "payable", "source_type": "invoice", "source_ref": "EX-V1-01",
            "contract_no": "CT-80", "counterparty": "合成供应商甲", "original_amount": "9999.99",
            "issued_on": "2026-06-01", "due_on": "2026-06-15",
        },
    ]
    with pytest.raises(WorkspaceError) as e_conf:
        exchange_v54.import_exchange(
            cash,
            exchange_v54.ExchangeImportRequest(schema_version="v2", dataset="open_items", format="json", batch_id="B-CONF", records=conflict_records),
        )
    assert e_conf.value.status == 409

    # 7. 危险公式单元格（第 1 行正常 + 第 2 行含 =CMD|... 注入）-> 整批拒绝 400，零半批！
    danger_records = [
        {
            "direction": "payable", "source_type": "invoice", "source_ref": "EX-HALF-CHECK-2",
            "counterparty": "丁", "original_amount": "400.00", "issued_on": "2026-06-01", "due_on": "2026-06-15",
        },
        {
            "direction": "payable", "source_type": "invoice", "source_ref": "EX-DANGER",
            "counterparty": "=HYPERLINK(\"http://bad\",\"click\")", "original_amount": "50.00",
            "issued_on": "2026-06-01", "due_on": "2026-06-15",
        },
    ]
    pf_dg = exchange_v54.preflight_exchange(
        auditor,
        exchange_v54.ExchangeImportRequest(schema_version="v2", dataset="open_items", format="json", batch_id="B-DG", records=danger_records),
    )
    assert pf_dg["ok"] is False and any(e["code"] == "dangerous_cell" for e in pf_dg["errors"])
    with pytest.raises(WorkspaceError) as e_dg:
        exchange_v54.import_exchange(
            cash,
            exchange_v54.ExchangeImportRequest(schema_version="v2", dataset="open_items", format="json", batch_id="B-DG", records=danger_records),
        )
    assert e_dg.value.status == 400

    # 验证上述 4 次失败后版本完全不变，零半批落账！
    cur_book = reconciliation.read_open_items(auditor)
    assert cur_book.version == ver_before_faults
    assert not any(it.source_ref.startswith("EX-HALF-") for it in cur_book.items)

    # 8. 授权导出（经办/出纳不可导出 403，审计导出 JSON 与 CSV）并回读复核金额与来源完全一致！
    with pytest.raises(WorkspaceError) as e_exp_role:
        exchange_v54.export_exchange(op, dataset="open_items", fmt="json")
    assert e_exp_role.value.status == 403

    exp_json = exchange_v54.export_exchange(auditor, dataset="open_items", fmt="json")
    exp_csv = exchange_v54.export_exchange(auditor, dataset="open_items", fmt="csv")
    assert exp_json["record_count"] == 2
    assert {r["source_ref"]: r["original_amount"] for r in exp_json["records"]} == {
        "EX-V1-01": "1200.50",
        "EX-V2-01": "850.25",
    }

    # 用导出的 CSV 与 JSON 重新预检导入到同一企业 -> 100% 识别为完全一致的重复项（0 冲突、0 误差）
    re_json = exchange_v54.preflight_exchange(
        auditor,
        exchange_v54.ExchangeImportRequest(schema_version="v2", dataset="open_items", format="json", batch_id="RT-J", records=exp_json["records"]),
    )
    re_csv = exchange_v54.preflight_exchange(
        auditor,
        exchange_v54.ExchangeImportRequest(schema_version="v2", dataset="open_items", format="csv", batch_id="RT-C", csv_text=exp_csv["csv_text"]),
    )
    assert re_json["ok"] is True and re_json["would_insert"] == 0 and re_json["duplicate_skipped"] == 2
    assert re_csv["ok"] is True and re_csv["would_insert"] == 0 and re_csv["duplicate_skipped"] == 2


def test_http_batch_j_all_6_routes_rbac_and_roundtrip(live_app, monkeypatch) -> None:
    """真实 HTTP 全链路覆盖 J 批 6 条新增路由（SG-79/80）：访客 403、越权 403 与正常读写回环。"""
    state, base = live_app
    users = story(state.database)
    admin, op, _, _, cash, auditor = users
    sessions = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def client_for(space):
        tok = ""
        if space is not None:
            tok = "bj." + secrets.token_hex(12)
            sessions[tok] = space
        opener = build_opener(ProxyHandler({}))

        def req(method: str, path: str, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"}
            if tok:
                headers["Cookie"] = f"sg_workspace={tok}"
            request = Request(f"{base}{path}", data=data, headers=headers, method=method)
            try:
                with opener.open(request, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except HTTPError as exc:
                return exc.code, json.load(exc)

        return req

    guest = client_for(None)
    c_admin, c_op, c_cash, c_aud = (client_for(u) for u in (admin, op, cash, auditor))

    assert guest("GET", "/api/ops/runtime")[0] == 403
    assert guest("GET", "/api/exchange/export")[0] == 403
    assert c_op("GET", "/api/ops/runtime")[0] == 403
    assert c_aud("GET", "/api/ops/runtime")[0] == 200
    assert c_aud("POST", "/api/ops/recover-jobs", {})[0] == 403
    assert c_admin("POST", "/api/ops/recover-jobs", {})[0] == 200

    assert c_aud("GET", "/api/exchange/schema")[0] == 200
    imp_body = {
        "schema_version": "v2", "dataset": "bank_entries", "format": "json", "batch_id": "HTTP-BK-1",
        "records": [{
            "account_label": "工行基本户", "bank_txn_id": "HTTP-TX-1", "direction": "inflow",
            "booked_on": "2026-06-10", "amount": "500.00", "counterparty": "合成客户", "memo": "回款", "currency": "CNY",
        }],
    }
    assert c_aud("POST", "/api/exchange/preflight", imp_body)[0] == 200
    assert c_op("POST", "/api/exchange/import", imp_body)[0] == 403
    assert c_cash("POST", "/api/exchange/import", imp_body)[0] == 200
    assert c_cash("GET", "/api/exchange/export?dataset=bank_entries&fmt=json")[0] == 403
    st_ex, ex = c_aud("GET", "/api/exchange/export?dataset=bank_entries&fmt=json")
    assert st_ex == 200 and ex["record_count"] == 1 and ex["records"][0]["amount"] == "500.00"
