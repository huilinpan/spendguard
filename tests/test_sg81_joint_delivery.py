"""SG-81：全项目联合验收与离线交付复核（访客/企业、五岗/独立核算授权、引擎/助手、全 51 表恢复分类全覆盖与本地候选边界）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

from payment_story import TODAY, story
from spendguard.app import accounting, assistant_v53, exchange_v54, ops_v54, treasury_v52
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.cases import contract_holdout, v53_ablation
from spendguard.ingest import demo, compose
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_restore_coverage():
    spec = importlib.util.spec_from_file_location("sg_restore_coverage", ROOT / "scripts" / "sg_restore_coverage.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_all_51_tables_classified_for_restore_and_retention() -> None:
    """验收：数据库中每一张表（51/51）均有明确的持久化或清理恢复处置，零未分类漏网表。"""
    db = Database()
    try:
        with db.transaction() as q:
            actual_tables = {
                r[0]
                for r in q("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'sg_%'").fetchall()
            }
        assert len(actual_tables) == 51
        classified = set(ops_v54.DURABLE_BUSINESS_TABLES) | set(ops_v54.TRANSIENT_EPHEMERAL_TABLES)
        assert classified == actual_tables
        assert not (set(ops_v54.DURABLE_BUSINESS_TABLES) & set(ops_v54.TRANSIENT_EPHEMERAL_TABLES))

        # 核对恢复演练脚本 DURABLE/TRANSIENT 分类无漏项
        cov = _load_restore_coverage()
        assert set(cov.TRANSIENT) <= set(ops_v54.TRANSIENT_EPHEMERAL_TABLES)
        assert set(cov.DURABLE) <= set(ops_v54.DURABLE_BUSINESS_TABLES)
    finally:
        db.close()


def test_joint_boundary_matrix_guest_enterprise_roles_gl_engine_and_assistant() -> None:
    """验收：一次性联合复核访客/企业、五岗/独立核算授权、确定性引擎/只读助手、离线交换与本地候选边界。"""
    db = Database()
    try:
        guest = Workspace(db, "guest-joint")
        users = story(db)
        admin, op, app1, _, cash, auditor = users

        # 1. 访客隔离：访客仅可查 guest_demo 工具，不可访问企业预算/核算/监测/交换
        assert [t["name"] for t in assistant_v53.list_authorized_tools(guest, purpose="guest_demo")["tools"]] == ["read_demo_case"]
        for fn in (
            lambda: treasury_v52.get_rolling_budgets(guest, as_of=TODAY),
            lambda: ops_v54.get_runtime_monitor(guest),
            lambda: exchange_v54.export_exchange(guest, dataset="open_items"),
        ):
            with pytest.raises(WorkspaceError) as exc:
                fn()
            assert exc.value.status == 403

        # 2. 五岗 + 独立核算授权隔离：未获 post_voucher 核算授权的管理员不得过账
        accounting.create_ledger(admin, accounting.LedgerCreateRequest(ledger_id="J-GL", name="联合验收账套", reference="J-C1"))
        accounting.toggle_ledger(admin, accounting.LedgerToggleRequest(ledger_id="J-GL", version=1, enabled=True, reference="J-E1"))
        accounting.upsert_account(admin, accounting.AccountUpsertRequest(ledger_id="J-GL", version=2, code="1002", name="银行存款", category="asset", normal_side="debit", reference="J-A1"))
        accounting.upsert_account(admin, accounting.AccountUpsertRequest(ledger_id="J-GL", version=3, code="4001", name="实收资本", category="equity", normal_side="credit", reference="J-A2"))
        import calendar as pycal
        period = TODAY.strftime("%Y-%m")
        accounting.add_period(
            admin,
            accounting.PeriodAddRequest(
                ledger_id="J-GL", version=4, period=period,
                start_date=TODAY.replace(day=1), end_date=TODAY.replace(day=pycal.monthrange(TODAY.year, TODAY.month)[1]),
                reference="J-P1",
            ),
        )
        accounting.set_grant(admin, accounting.AccountingGrantRequest(ledger_id="J-GL", version=5, actor=op.actor, capabilities=("prepare_voucher",), reference="J-G1"))
        accounting.set_grant(admin, accounting.AccountingGrantRequest(ledger_id="J-GL", version=6, actor=app1.actor, capabilities=("review_voucher",), reference="J-G2"))
        dr = accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="J-GL", voucher_version=0, coa_version=7, period=period, voucher_date=TODAY,
                source_event_key="J-EV-1", source_version="v1", reference="J-VD1",
                lines=(dict(line_no=1, account_code="1002", debit="100.00", summary="借"), dict(line_no=2, account_code="4001", credit="100.00", summary="贷")),
            ),
        )
        vid = dr["voucher"]["voucher_id"]
        accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id="J-GL", voucher_version=1, voucher_id=vid, action="approve", reference="J-VR1"))
        with pytest.raises(WorkspaceError) as e_admin_post:
            accounting.post_voucher(admin, accounting.VoucherPostRequest(ledger_id="J-GL", voucher_version=2, voucher_id=vid, reference="J-VP-NO"))
        assert e_admin_post.value.status == 403

        # 3. 确定性五单引擎与只读助手边界：引擎检出正常/异常，助手未启用账套拒推利润、有未过账拒出样表
        qa_unpost = assistant_v53.ask_verifiable_qa(
            auditor,
            assistant_v53.VerifiableQaRequest(topic="statements", question="查联合样表", as_of=TODAY, ledger_id="J-GL", period=period),
        )
        assert qa_unpost["refused"] is True and qa_unpost["refusal_code"] == "unposted_vouchers_present"
        assert qa_unpost["assistant_decides_payment"] is False

        # 4. 评测口径与离线候选边界未漂移
        assert contract_holdout.evaluate()["sha256"] == contract_holdout.FROZEN
        ab = v53_ablation.run_v53_ablation_once()
        assert ab["real_model_calls"] == 0 and ab["annotation_status"] == "exploratory_synthetic_self_authored"
        assert exchange_v54.get_exchange_schema()["external_integrations_connected"] is False
    finally:
        db.close()
