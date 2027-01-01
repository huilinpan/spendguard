"""Conflict and replay tests use fresh, synthetic tenants."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import replace
import os
from threading import Event

import pytest

from spendguard.app import expenses, expense_view
from spendguard.app.workspace import Database, WorkspaceError
from test_scope_access import setup_company, install, proposal, batch

PG = os.getenv("SG_TEST_DATABASE_URL")


def setup(db):
    users = setup_company(db)
    install(users, proposal(users))
    return users


def test_sqlite_nested_rollback_and_identity():
    from spendguard.app.transactions import enterprise_write
    db = Database()
    u = setup(db)
    with pytest.raises(RuntimeError, match="interrupt"):
        with enterprise_write(u[2], "expense_batch") as (bound, q):
            assert not expenses.decide_batch(bound, batch("C1"))["duplicate"]
            assert expense_view.detail(bound, "C1")["version"] == 2
            raise RuntimeError("interrupt")
    assert expense_view.detail(u[2], "C1")["version"] == 1
    with pytest.raises(WorkspaceError):
        with enterprise_write(u[2], "expense_batch") as (bound, _):
            with enterprise_write(replace(bound, actor=u[3].actor), "expense_batch"):
                pytest.fail("bound transaction cannot change identity")
    with pytest.raises(WorkspaceError):
        with enterprise_write(u[2], "expense_batch") as (bound, _):
            try:
                with enterprise_write(bound, "expense_batch"):
                    expenses.decide_batch(bound, batch("C1"))
                    raise ValueError("abort child")
            except ValueError:
                pass
    assert not expenses.decide_batch(u[2], batch("C1"))["duplicate"]
    db.close()


@pytest.mark.skipif(not PG, reason="needs disposable PostgreSQL")
def test_pg_batch_serialization_replay_and_independent_owner(monkeypatch):
    from spendguard.app.team_access import CheckedDatabase
    db = Database(PG)
    a, b = setup(db), setup(db)
    first = a[2]
    read = replace(a[-1], db=CheckedDatabase(a[-1], False, "expense_detail"))
    entered, release, reading, retrying = (Event() for _ in range(4))
    original = expenses._act

    def pause(q, space, body, role):
        event = original(q, space, body, role)
        if space.owner == first.owner:
            entered.set()
            assert release.wait(20)
        return event

    def read_latest():
        reading.set()
        return expense_view.detail(read, "C1")

    def replay():
        retrying.set()
        return expenses.decide_batch(first, batch("C1"))

    monkeypatch.setattr(expenses, "_act", pause)
    with ThreadPoolExecutor(4) as pool:
        writer = pool.submit(expenses.decide_batch, first, batch("C1"))
        assert entered.wait(10)
        try:
            retry = pool.submit(replay)
            reader = pool.submit(read_latest)
            assert reading.wait(5) and retrying.wait(5)
            other = pool.submit(expenses.decide_batch, b[2], batch("C1"))
            assert other.result(timeout=8)["decisions"][0]["version"] == 2
            for f in (retry, reader):
                with pytest.raises(TimeoutError):
                    f.result(timeout=0.1)
        finally:
            release.set()
        assert not writer.result()["duplicate"]
        assert retry.result()["duplicate"]
        assert reader.result()["version"] == 2
    with pytest.raises(WorkspaceError) as conflict:
        expenses.decide_batch(first, batch("C1").model_copy(update={
            "decisions":(batch("C1").decisions[0].model_copy(update={"note":"changed"}),)}))
    assert conflict.value.status == 409
    assert len(expense_view.detail(read, "C1")["events"]) == 2
    db.close()


@pytest.mark.skipif(not PG, reason="needs disposable PostgreSQL")
def test_pg_stopped_after_first_write_rolls_back(monkeypatch):
    db = Database(PG)
    u = setup(db)
    original = expenses._act

    def abort(*args):
        original(*args)
        raise RuntimeError("stop before receipt")

    with monkeypatch.context() as m:
        m.setattr(expenses, "_act", abort)
        with pytest.raises(RuntimeError, match="stop before receipt"):
            expenses.decide_batch(u[2], batch("C1"))
    assert expense_view.detail(u[2], "C1")["version"] == 1
    assert not expenses.decide_batch(u[2], batch("C1"))["duplicate"]
    db.close()
