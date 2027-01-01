"""SG-08（V2.1）应收应付未结项与银行流水幂等导入、冲突拒绝、缺标识转人工与企业隔离测试。

全部数据均为合成人民币往来及流水，不接真实银行。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import http_models, reconciliation
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts.reconciliation import BankEntry, OpenItem

PG = os.getenv("SG_TEST_DATABASE_URL", "")

SAMPLE_BANK_CSV = "\n".join([
    reconciliation.BANK_CSV_HEADER,
    "工行基本户,TXN-20260401-01,支出,2026-04-01,30000.00,向远设备有限公司,合同C-0621首期款",
    "工行基本户,TXN-20260402-01,收入,2026-04-02,50000.00,星海科技股份有限公司,发票INV-AR-01回款",
])

SAMPLE_OPEN_CSV = "\n".join([
    reconciliation.OPEN_ITEM_CSV_HEADER,
    "应付,付款申请,PR-0621,C-0621,向远设备有限公司,36000.00,2026-03-01,2026-04-10,首期预付款",
    "应收,发票,INV-AR-01,SC-1001,星海科技股份有限公司,50000.00,2026-03-05,2026-04-05,软件实施尾款",
])


@pytest.fixture
def company_http(live_app, monkeypatch):
    """通过真实 Uvicorn HTTP 栈测试多企业与访客路由，不依赖外部 PostgreSQL。"""
    state, base = live_app
    sessions: dict[str, Workspace] = {}
    orig_resolve = state.database.resolve

    def _resolve(token: str):
        if token in sessions:
            return sessions[token]
        return orig_resolve(token)

    monkeypatch.setattr(state.database, "resolve", _resolve)

    def make_client(company: str | None = None, owner: str | None = None):
        token = ""
        if company is not None:
            owner_id = owner or ("owner-" + secrets.token_hex(6))
            token = "c." + secrets.token_hex(12)
            sessions[token] = Workspace(state.database, owner_id, company)
        opener = build_opener(ProxyHandler({}))

        def request(path: str, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Cookie"] = f"sg_workspace={token}"
            req = Request(f"{base}/api/" + path, data, headers)
            with opener.open(req, timeout=10) as resp:
                return json.load(resp)

        return request

    return state, make_client


def _http_err(fn):
    with pytest.raises(HTTPError) as exc:
        fn()
    return exc.value.code, json.load(exc.value)["error"]


def test_rc01_to_rc03_open_items_idempotent_json_and_csv(company_http):
    """RC01-RC03: 未结项首次导入（JSON/CSV）、重复导入无副作用、原额按 Decimal 汇总。"""
    _, make_client = company_http
    c = make_client("晨光制造")

    first = c("open-items/import", {
        "batch_id": "OI-B1",
        "items": [{
            "counterparty": "向远设备有限公司",
            "direction": "payable",
            "source_type": "payment_request",
            "source_ref": "PR-0621",
            "contract_no": "C-0621",
            "original_amount": "36000.00",
            "issued_on": "2026-03-01",
            "due_on": "2026-04-10",
            "note": "首期预付款",
        }],
    })
    assert first["version"] == 1
    assert first["count"] == 1
    assert first["payable_total"] == "36000.00"
    assert first["receivable_total"] == "0.00"
    assert first["summary"]["imported_count"] == 1
    assert first["summary"]["duplicate_count"] == 0

    # RC02: 重复导入完全相同未结项 → 幂等无副作用，版本号与记录数均不变
    again = c("open-items/import", {
        "batch_id": "OI-B2",
        "items": [{
            "counterparty": "向远设备有限公司",
            "direction": "payable",
            "source_type": "payment_request",
            "source_ref": "PR-0621",
            "contract_no": "C-0621",
            "original_amount": "36000.00",
            "issued_on": "2026-03-01",
            "due_on": "2026-04-10",
            "note": "重复同步",
        }],
    })
    assert again["version"] == 1
    assert again["count"] == 1
    assert again["summary"]["imported_count"] == 0
    assert again["summary"]["duplicate_count"] == 1

    # RC03: CSV 混合导入（1 条重复跳过 + 1 条新应收入账）
    csv_res = c("open-items/import", {"batch_id": "OI-CSV-1", "csv_text": SAMPLE_OPEN_CSV})
    assert csv_res["version"] == 2
    assert csv_res["count"] == 2
    assert csv_res["payable_total"] == "36000.00"
    assert csv_res["receivable_total"] == "50000.00"
    assert csv_res["summary"]["imported_count"] == 1
    assert csv_res["summary"]["duplicate_count"] == 1


def test_rc04_to_rc05_open_items_conflict_rejected_atomically(company_http):
    """RC04-RC05: 未结项跨批次内容冲突或批次内冲突，整批 409 拒绝且不覆盖、不写入部分数据。"""
    _, make_client = company_http
    c = make_client("冲突验证公司")

    c("open-items/import", {
        "batch_id": "OI-1",
        "items": [{
            "counterparty": "甲供应商",
            "direction": "payable",
            "source_type": "invoice",
            "source_ref": "INV-100",
            "original_amount": "12000.00",
            "issued_on": "2026-03-01",
            "due_on": "2026-04-01",
        }],
    })

    # RC04: 跨批次冲突（含 1 条合法新记录 + 1 条同 source_ref 篡改金额）→ 整批 409 回滚
    code, err = _http_err(lambda: c("open-items/import", {
        "batch_id": "OI-2",
        "items": [
            {
                "counterparty": "乙供应商",
                "direction": "payable",
                "source_type": "invoice",
                "source_ref": "INV-101",
                "original_amount": "8000.00",
                "issued_on": "2026-03-02",
                "due_on": "2026-04-02",
            },
            {
                "counterparty": "甲供应商",
                "direction": "payable",
                "source_type": "invoice",
                "source_ref": "INV-100",
                "original_amount": "15000.00",
                "issued_on": "2026-03-01",
                "due_on": "2026-04-01",
            },
        ],
    }))
    assert code == 409 and "冲突" in err

    snap = c("open-items")
    assert snap["version"] == 1 and snap["count"] == 1
    assert snap["items"][0]["original_amount"] == "12000.00"

    # RC05: 批次内同来源两条不同金额 → 409
    code, err = _http_err(lambda: c("open-items/import", {
        "batch_id": "OI-3",
        "items": [
            {
                "counterparty": "丙供应商",
                "direction": "receivable",
                "source_type": "invoice",
                "source_ref": "AR-200",
                "original_amount": "5000.00",
                "issued_on": "2026-03-01",
                "due_on": "2026-04-01",
            },
            {
                "counterparty": "丙供应商",
                "direction": "receivable",
                "source_type": "invoice",
                "source_ref": "AR-200",
                "original_amount": "5000.01",
                "issued_on": "2026-03-01",
                "due_on": "2026-04-01",
            },
        ],
    }))
    assert code == 409 and "冲突" in err
    assert c("open-items")["count"] == 1


def test_rc06_to_rc08_bank_entries_csv_idempotent_and_conflict(company_http):
    """RC06-RC08: 银行流水 CSV 导入、重导完全幂等、同 (账户, 流水号) 冲突整批拒绝且不覆盖原流水。"""
    _, make_client = company_http
    c = make_client("流水核对企业")

    first = c("bank-entries/import", {"batch_id": "BK-01", "csv_text": SAMPLE_BANK_CSV})
    assert first["version"] == 2
    assert first["imported_count"] == 2
    assert first["manual_review_count"] == 0
    assert first["outflow_total"] == "30000.00"
    assert first["inflow_total"] == "50000.00"
    assert first["summary"]["imported_count"] == 2
    assert first["summary"]["duplicate_count"] == 0

    # RC07: 再次重导完全相同 CSV（甚至换批次号）→ 幂等跳过，版本和总条数不变
    replay = c("bank-entries/import", {"batch_id": "BK-02", "csv_text": SAMPLE_BANK_CSV})
    assert replay["version"] == 2
    assert replay["imported_count"] == 2
    assert replay["summary"]["imported_count"] == 0
    assert replay["summary"]["duplicate_count"] == 2

    # RC08: 同账户同流水号金额变化 → 409 拒绝且同批内另一条新流水也不得落库
    conflict_csv = "\n".join([
        reconciliation.BANK_CSV_HEADER,
        "工行基本户,TXN-20260403-99,支出,2026-04-03,1000.00,新供应商,新笔",
        "工行基本户,TXN-20260401-01,支出,2026-04-01,30001.00,向远设备有限公司,篡改金额",
    ])
    code, err = _http_err(lambda: c("bank-entries/import", {"batch_id": "BK-03", "csv_text": conflict_csv}))
    assert code == 409 and "冲突" in err
    after = c("bank-entries")
    assert after["version"] == 2 and after["imported_count"] == 2
    assert after["outflow_total"] == "30000.00"


def test_rc09_to_rc11_missing_bank_txn_id_goes_to_manual_queue(company_http):
    """RC09-RC11: 缺 bank_txn_id 转 pending_identity，不进可对账池；同批重放幂等，跨批绝不静默去重。"""
    _, make_client = company_http
    c = make_client("缺标识核查公司")

    # 同一批内两条金额/日期完全相同但均缺 bank_txn_id 的记录
    csv_no_id = "\n".join([
        reconciliation.BANK_CSV_HEADER,
        "招行一般户,,支出,2026-04-05,4500.00,迅达物流,无流水号转账",
        "招行一般户,,支出,2026-04-05,4500.00,迅达物流,无流水号转账",
    ])
    res1 = c("bank-entries/import", {"batch_id": "BK-NOID-1", "csv_text": csv_no_id})
    assert res1["imported_count"] == 0
    assert res1["manual_review_count"] == 2
    assert res1["outflow_total"] == "0.00"  # 未进入可对账池，不计入已入账汇总
    assert all(e["status"] == "pending_identity" and e["bank_txn_id"] is None for e in res1["entries"])
    assert res1["summary"]["manual_review_count"] == 2
    assert res1["summary"]["duplicate_count"] == 0

    # RC10: 相同 batch_id 重放 → 幂等跳过 2 条，不再新增
    res2 = c("bank-entries/import", {"batch_id": "BK-NOID-1", "csv_text": csv_no_id})
    assert res2["manual_review_count"] == 2
    assert res2["summary"]["duplicate_count"] == 2
    assert res2["summary"]["manual_review_count"] == 0

    # RC11: 不同 batch_id 含缺流水号记录 → 绝不跨批次静默去重，继续转入人工队列
    csv_b2 = "\n".join([
        reconciliation.BANK_CSV_HEADER,
        "招行一般户,,支出,2026-04-05,4500.00,迅达物流,无流水号转账",
    ])
    res3 = c("bank-entries/import", {"batch_id": "BK-NOID-2", "csv_text": csv_b2})
    assert res3["manual_review_count"] == 3
    assert res3["imported_count"] == 0
    assert res3["summary"]["manual_review_count"] == 1
    assert res3["summary"]["duplicate_count"] == 0


def test_rc12_different_bank_accounts_may_share_txn_id(company_http):
    """RC12: 不同银行账户出现相同流水号不误判冲突，均正常入账。"""
    _, make_client = company_http
    c = make_client("多账户公司")

    res = c("bank-entries/import", {
        "batch_id": "BK-ACCT",
        "entries": [
            {
                "account_label": "工行基本户",
                "bank_txn_id": "0001",
                "direction": "outflow",
                "booked_on": "2026-04-06",
                "amount": "10000.00",
                "counterparty": "供应商甲",
            },
            {
                "account_label": "建行专户",
                "bank_txn_id": "0001",
                "direction": "outflow",
                "booked_on": "2026-04-06",
                "amount": "20000.00",
                "counterparty": "供应商乙",
            },
        ],
    })
    assert res["imported_count"] == 2
    assert res["outflow_total"] == "30000.00"


def test_rc13_enterprise_isolation_and_guest_forbidden(company_http):
    """RC13: 访客 403；企业 A 与企业 B 数据完全隔离，可使用相同 source_ref / bank_txn_id。"""
    _, make_client = company_http
    guest = make_client(None)
    for path, body in (
        ("open-items", None),
        ("bank-entries", None),
        ("open-items/import", {"batch_id": "G1", "csv_text": SAMPLE_OPEN_CSV}),
        ("bank-entries/import", {"batch_id": "G1", "csv_text": SAMPLE_BANK_CSV}),
    ):
        code, _ = _http_err(lambda p=path, b=body: guest(p, b))
        assert code == 403

    a = make_client("企业甲")
    b = make_client("企业乙")

    a("open-items/import", {"batch_id": "B1", "csv_text": SAMPLE_OPEN_CSV})
    a("bank-entries/import", {"batch_id": "B1", "csv_text": SAMPLE_BANK_CSV})

    # 企业 B 看不到企业 A 的任何数据
    assert b("open-items")["count"] == 0
    assert b("bank-entries")["imported_count"] == 0

    # 企业 B 导入同号不同金额不与企业 A 冲突
    b_res = b("bank-entries/import", {
        "batch_id": "B1",
        "entries": [{
            "account_label": "工行基本户",
            "bank_txn_id": "TXN-20260401-01",
            "direction": "outflow",
            "booked_on": "2026-04-01",
            "amount": "99999.00",
            "counterparty": "企业乙供应商",
        }],
    })
    assert b_res["imported_count"] == 1
    assert b_res["outflow_total"] == "99999.00"
    assert a("bank-entries")["outflow_total"] == "30000.00"


def test_rc14_validation_rejects_float_precision_and_bad_csv(company_http):
    """RC14: 金额拒绝 float 与超两位小数；错误 CSV 表头、空批次均返回 400。"""
    _, make_client = company_http
    c = make_client("校验企业")

    # JSON float 被 Pydantic 严格拒绝（400）
    code, _ = _http_err(lambda: c("open-items/import", {
        "batch_id": "B-FLOAT",
        "items": [{
            "counterparty": "甲",
            "direction": "payable",
            "source_type": "manual",
            "source_ref": "M-1",
            "original_amount": 100.5,
            "issued_on": "2026-04-01",
            "due_on": "2026-04-10",
        }],
    }))
    assert code == 400

    # 超两位小数拒绝（400）
    code, err = _http_err(lambda: c("bank-entries/import", {
        "batch_id": "B-PREC",
        "entries": [{
            "account_label": "工行",
            "bank_txn_id": "T-1",
            "direction": "outflow",
            "booked_on": "2026-04-01",
            "amount": "100.005",
            "counterparty": "甲",
        }],
    }))
    assert code == 400 and "两位小数" in err

    # 错误 CSV 表头拒绝（400）
    code, err = _http_err(lambda: c("bank-entries/import", {
        "batch_id": "B-HDR",
        "csv_text": "错误列1,错误列2\n1,2",
    }))
    assert code == 400 and "表头" in err

    # 空导入拒绝（400）
    code, _ = _http_err(lambda: c("open-items/import", {"batch_id": "B-EMPTY", "items": []}))
    assert code == 400

    # 契约不变量：缺流水号但硬设 status='imported' 直接报 ValueError
    with pytest.raises(ValueError, match="pending_identity"):
        BankEntry(
            account_label="工行",
            bank_txn_id=None,
            direction="outflow",
            booked_on=date(2026, 4, 1),
            amount={"amount": Decimal("100.00"), "currency": "CNY"},
            counterparty="甲",
            batch_id="B1",
            status="imported",
        )


def test_rc15_optimistic_lock_and_concurrent_imports():
    """RC15: 乐观锁版本冲突返回 409；同版本并发导入最多成功一次或全部幂等一致。"""
    db = Database()
    try:
        space = Workspace(db, "owner-rc-lock", "并发测试公司")
        req1 = http_models.BankEntryImportRequest(
            batch_id="B1",
            version=0,
            entries=[http_models.BankEntryInput(
                account_label="工行", bank_txn_id="TX-1", direction="outflow",
                booked_on=date(2026, 4, 1), amount="1000.00", counterparty="甲",
            )],
        )
        res = reconciliation.import_bank_entries(space, req1)
        assert res["version"] == 1

        # 用过期版本 0 提交不同流水 → 409
        stale = http_models.BankEntryImportRequest(
            batch_id="B2",
            version=0,
            entries=[http_models.BankEntryInput(
                account_label="工行", bank_txn_id="TX-2", direction="outflow",
                booked_on=date(2026, 4, 2), amount="2000.00", counterparty="乙",
            )],
        )
        with pytest.raises(WorkspaceError) as exc:
            reconciliation.import_bank_entries(space, stale)
        assert exc.value.status == 409

        # 并发以同一版本 1 提交两条不同流水 → 恰好 1 条成功、1 条 409
        def _submit(idx: int):
            body = http_models.BankEntryImportRequest(
                batch_id=f"CONC-{idx}",
                version=1,
                entries=[http_models.BankEntryInput(
                    account_label="工行", bank_txn_id=f"TX-CONC-{idx}", direction="outflow",
                    booked_on=date(2026, 4, 3), amount="500.00", counterparty=f"供应商{idx}",
                )],
            )
            try:
                reconciliation.import_bank_entries(space, body)
                return "ok"
            except WorkspaceError as err:
                return err.status

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_submit, [1, 2]))
        assert sorted(outcomes, key=str) == [409, "ok"]
        assert reconciliation.read_bank_entries(space).version == 2
    finally:
        db.close()


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_rc16_postgres_persistence_and_concurrency():
    """RC16: PostgreSQL 持久化与并发一致性（需外部隔离 PG）。"""
    db = Database(PG, signup="team-invite")
    try:
        token = db.authenticate(
            {"login": f"rc_pg_{secrets.token_hex(6)}", "company": "PG测试企业", "password": secrets.token_hex(12), "invite": "team-invite"},
            create=True,
        )
        space = db.resolve(token)
        req = http_models.OpenItemImportRequest(batch_id="PG-1", csv_text=SAMPLE_OPEN_CSV)
        res1 = reconciliation.import_open_items(space, req)
        res2 = reconciliation.import_open_items(space, req)
        assert res1["version"] == 2 and res2["version"] == 2
        assert res2["summary"]["duplicate_count"] == 2
    finally:
        db.close()
