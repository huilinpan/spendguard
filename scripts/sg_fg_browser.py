"""SG-62..69 · Disposable synthetic ledger fixtures for sg_de_browser.py --accounting."""
from datetime import date
import secrets


def seed(db, tag):
    from payment_story import story
    from spendguard.app import accounting as ac, cashflow, http_models as schema, reconciliation
    from spendguard.app.workspace import _verifier
    from test_sg62_accounting_setup import seed_standard_ledger
    from test_sg65_reversal_replay import _draft_review_post
    from test_sg66_source_mapping import seed_standard_mappings

    u = story(db)
    admin, op, reviewer, other, cash, audit = u
    credentials = {}
    for name, user in zip(("admin", "operator", "approver", "closer", "cashier", "auditor"), u, strict=True):
        login, password, salt = secrets.token_hex(8), secrets.token_hex(16), secrets.token_hex(16)
        with db.transaction() as q:
            q("UPDATE sg_accounts SET login=?,salt=?,verifier=? WHERE id=?",
              (login, salt, _verifier(password, salt), user.actor))
        credentials[tag + name] = dict(login=login, password=password)
    ver, _ = seed_standard_mappings(u, "L", seed_standard_ledger(u, "L"))
    if tag == "a":
        # Synthetic closing-day balance in the independent cash book.
        cashflow.set_opening_balance(cash, schema.OpeningBalanceRequest(
            version=0, account_label="合成账户", as_of=date(2026, 7, 31), balance_amount="1070.00",
            balance_timing="start_of_day", operator="cash", reference="BANK-1070"))
        ac.set_grant(admin, ac.AccountingGrantRequest(
            ledger_id="L", version=ver, actor=reviewer.actor,
            capabilities=("review_voucher", "confirm_opening", "close_period"), reference="EXTRA"))
    else:
        day = date(2026, 7, 8)
        reconciliation.import_open_items(op, schema.OpenItemImportRequest(
            batch_id="GL-OI", items=[dict(counterparty="合成乙", direction="payable", source_type="invoice",
                source_ref=ref, original_amount=amt, issued_on=day, due_on=day)
                for ref, amt in (("B-ONE", "100.01"), ("B-TWO", "100.00"), ("B-THREE", "9.99"))]))
        for index, (ref, amount) in enumerate((("B-ONE", "100.00"), ("B-TWO", "100.01"))):
            _draft_review_post(op, reviewer, cash, ledger_id="L", vver=index * 3, coa_ver=ver,
                period="2026-07", day=day, src="accrual:payable_invoice:" + ref, ref=ref, lines=[
                    dict(line_no=1, account_code="6602", debit=amount, department="RD", summary="费用"),
                    dict(line_no=2, account_code="2202", credit=amount, counterparty="合成乙", summary="应付")])
    return u, credentials
