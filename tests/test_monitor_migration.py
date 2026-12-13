"""Failure injection proves migration rollback without a production database."""
import sqlite3

import pytest

from local_usage.store import Store
from portable_console.solver_ledger import SolverLedger
from test_solver_ledger import START, OWNER, TOKEN


def test_legacy_schema_migration_rolls_back_all_ddl_and_data(tmp_path,monkeypatch):
    path=tmp_path/"usage.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE entries(id TEXT PRIMARY KEY,student_id TEXT NOT NULL,student TEXT NOT NULL,
                owner TEXT NOT NULL,purpose TEXT NOT NULL,started REAL NOT NULL,ended REAL,note TEXT NOT NULL DEFAULT '');
            CREATE UNIQUE INDEX active_case ON entries(student_id,purpose) WHERE ended IS NULL;
            INSERT INTO entries VALUES('legacy','S','Synthetic','PC\\shared','',1,NULL,'');
        """)
        before=db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    original=sqlite3.connect
    class FaultConnection(sqlite3.Connection):
        def execute(self,sql,*args,**kwargs):
            if "CREATE UNIQUE INDEX IF NOT EXISTS active_case24" in sql:
                raise sqlite3.OperationalError("synthetic migration failure")
            return super().execute(sql,*args,**kwargs)
    monkeypatch.setattr(sqlite3,"connect",lambda *args,**kwargs:original(*args,factory=FaultConnection,**kwargs))
    with pytest.raises(sqlite3.OperationalError,match="synthetic"):
        Store(path,"fixture")
    with original(path) as db:
        assert db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()==before
        assert db.execute("SELECT ended FROM entries WHERE id='legacy'").fetchone()[0] is None


def test_accounting_switch_failure_preserves_legacy_then_retries(tmp_path,monkeypatch):
    store=Store(tmp_path/"usage.db","fixture")
    reg=store.start(OWNER,"A","Synthetic",now=START-100,session_token=TOKEN,tracked=True)
    audit=store.audit
    def fail(*args,**kwargs):
        raise sqlite3.OperationalError("synthetic disk failure")
    monkeypatch.setattr(store,"audit",fail)
    with pytest.raises(sqlite3.OperationalError,match="synthetic"):
        SolverLedger(store,"boot",lambda:START)
    with store.connect() as db:
        assert db.execute("SELECT control_active FROM entries WHERE id=?",(reg["id"],)).fetchone()[0]==1
        assert db.execute("SELECT ended FROM entry_intervals WHERE entry_id=?",(reg["id"],)).fetchone()[0] is None
        assert not db.execute("SELECT 1 FROM solver_meta WHERE key='effective_from'").fetchone()
    monkeypatch.setattr(store,"audit",audit)
    ledger=SolverLedger(store,"boot",lambda:START)
    assert ledger.effective_from==START
    assert not ledger.controls() and not ledger.snapshot()["intervals"]
