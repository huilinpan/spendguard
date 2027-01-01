"""Isolated local fixtures for the treasury and assistant workbench."""
import secrets
from datetime import timedelta


def seed(db, tag):
    from payment_story import TODAY, story
    from spendguard.app import budgets, cashflow, http_models as schema, reconciliation, treasury
    from spendguard.app.workspace import _verifier
    from test_budgets import _alloc_req
    from test_sg71_fx_exposures import _add_rate
    from test_sg75_verifiable_qa_workpaper import _seed_enabled_ledger_and_statements

    users = story(db)
    admin, op, reviewer, _, cash, auditor = users
    accounts = {}
    for member in (admin, op, reviewer, cash, auditor):
        login, password, salt = secrets.token_hex(8), secrets.token_hex(16), secrets.token_hex(16)
        with db.transaction() as q:
            q("UPDATE sg_accounts SET login=?,salt=?,verifier=? WHERE id=?",
              (login, salt, _verifier(password, salt), member.actor))
        accounts[tag + member.role] = dict(login=login, password=password)

    budgets.allocate(reviewer, _alloc_req(2, budget_id="SALES-" + tag, department="SALES", limit="10000.00"), as_of=TODAY)
    if tag == "a":
        treasury.register_account(cash, schema.TreasuryAccountRequest(
            version=0, account_label="基本户", bank_name="合成银行", masked_no="6222****0001",
            currency="CNY", account_kind="basic", operator="cashier", reference="ACCT-A"))
        cashflow.set_opening_balance(cash, schema.OpeningBalanceRequest(
            version=0, account_label="基本户", as_of=TODAY, balance_amount="80000.00",
            balance_timing="start_of_day", operator="cashier", reference="OB-A"))
        reconciliation.import_open_items(op, schema.OpenItemImportRequest(
            batch_id="AR-75", items=[dict(counterparty="客户甲", direction="receivable", source_type="invoice",
                source_ref="AR-75-01", original_amount="15000.00", issued_on=TODAY - timedelta(days=20),
                due_on=TODAY - timedelta(days=5))]))
        for version, rate, days in [(0, "7.100000", 10), (1, "7.200000", 0)]:
            _add_rate(cash, version, "USD", rate, TODAY - timedelta(days=days), "v1", "FX-" + str(version))
        _seed_enabled_ledger_and_statements(users, "QA", TODAY.strftime("%Y-%m"))
    return users, accounts
