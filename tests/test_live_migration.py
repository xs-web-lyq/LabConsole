"""Side-by-side migration with a real open WAL, synthetic data and OS test doubles."""
import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from local_usage.store import Store
from portable_console import live_migration as live
from portable_console.monitor_service import MonitorService
from portable_console.platform import PIPE as LEGACY
from test_passive_monitor import Scanner, Observer
from test_solver_ledger import START, OWNER, TOKEN

KEY="a"*32


def legacy(root):
    (root/"runtime").mkdir()
    store=Store(root/"usage.db","fixture")
    row=store.start(OWNER,"A","Original","old",now=START-100,tracked=True,session_token=TOKEN)
    store.start(OWNER,"B","Manual","manual",now=START-200)
    with store.connect() as db:
        db.execute("""CREATE TABLE usage_sessions(entry_id TEXT, root_pid INTEGER,root_created REAL,
                      server_pid INTEGER,server_created REAL,closed INTEGER)""")
        db.execute("INSERT INTO usage_sessions VALUES(?,12,?,15,?,0)",(row["id"],START-81,START-80))
        db.execute("UPDATE entries SET last_seen=? WHERE id=?",(START-9,row["id"]))
        db.execute("UPDATE entry_intervals SET last_seen=? WHERE entry_id=?",(START-9,row["id"]))
    return store,row


def copy(root,key=KEY):
    folder=live.ledger_dir(root,key)
    folder.mkdir(parents=True)
    info=live.snapshot(root/"usage.db",folder,clock=lambda:START)
    (folder/"import.json").write_text(json.dumps(info))
    return folder,info


def start(folder,scanner=None,boot="boot"):
    return MonitorService(folder,"fixture",boot=boot,clock=lambda:START,scanner=scanner or Scanner(),
                          observer_factory=Observer,migration=folder.name)


def test_open_wal_copy_archive_and_restart(tmp_path):
    old,row=legacy(tmp_path)
    with old.connect() as writer:
        writer.execute("UPDATE entries SET note='committed' WHERE id=?",(row["id"],))
        writer.commit()
        writer.execute("UPDATE entries SET note='not committed' WHERE id=?",(row["id"],))
        folder,info=copy(tmp_path)
        writer.rollback()
        live.check_source(old.path,info)
        assert info["rows"]==2 and info["device_id"]==old.meta["device_id"]
        scanner=Scanner()
        scanner.add(15,START-80,"fluent.exe")
        s=start(folder,scanner)
        try:
            assert s.backup.is_file()
            query=lambda action:s.dispatch_session(OWNER,dict(action=action),1,"auth")
            assert query("upgrade_status")["imported_rows"]==2
            with pytest.raises(ValueError,match="迁移校验"):
                query("start")
            assert not s.ledger.registrations()
            history=s.ledger.registrations(True)
            assert all(item["archived"] and not item["solver_seconds"] for item in history)
            tracked=next(item for item in history if item["id"]==row["id"])
            assert tracked["note"]=="committed" and tracked["last_seen"]==START-9
            manual=next(item for item in history if item["student_id"]=="B")
            assert manual["ended"]==manual["started"]
            assert any(item["registration_id"]==row["id"] for item in s.ledger.snapshot()["batches"])
            assert writer.execute("SELECT count(*) FROM entries WHERE ended IS NULL").fetchone()[0]==2
            assert writer.execute("SELECT count(*) FROM sqlite_master WHERE name='solver_meta'").fetchone()[0]==0
            (tmp_path/"runtime"/live.MARKER).write_text(KEY)
            s.dispatch_session(OWNER,dict(action="start",student="New",student_id="C"),1,"auth")
            assert len(s.ledger.registrations())==1
        finally:
            s.close()
    s=start(folder)
    try:
        assert s.imported_rows==2 and s.backup is None
        assert len(s.ledger.registrations(True))==3 and s.ledger.registrations()[0]["student_id"]=="C"
    finally:
        s.close()


@pytest.mark.parametrize("boot,delta,auth,name",[
    ("different",0,"auth","fluent.exe"), ("boot",1,"auth","fluent.exe"),
    ("boot",0,"other","fluent.exe"), ("boot",0,"auth","python.exe")])
def test_no_guessed_binding(tmp_path,boot,delta,auth,name):
    legacy(tmp_path)
    folder,_=copy(tmp_path)
    scanner=Scanner()
    scanner.add(15,START-80+delta,name,identity=(OWNER,1,auth))
    service=start(folder,scanner,boot)
    try:
        assert not any(row["registration_id"] for row in service.ledger.snapshot()["batches"])
    finally:
        service.close()


def test_detect_legacy_declaration_changes_and_foreign_db(tmp_path):
    old,_=legacy(tmp_path)
    folder,info=copy(tmp_path)
    with pytest.raises(ValueError,match="覆盖"):
        live.snapshot(old.path,folder)
    with pytest.raises(ValueError,match="编号"):
        live.snapshot(old.path,tmp_path/"other","different")
    old.start(OWNER,"C","Other",now=START)
    with pytest.raises(ValueError,match="有变化"):
        live.check_source(old.path,info)
    with pytest.raises(ValueError,match="有变化"):
        with sqlite3.connect(folder/"usage.db") as db:
            db.execute("DELETE FROM entries")
        start(folder)
    assert live.active_key(tmp_path) is None


@pytest.mark.parametrize("value",["","../other","1"*33,"/"*32,"a"*32+"\n"])
def test_invalid_marker_never_falls_back(tmp_path,value):
    (tmp_path/"runtime").mkdir()
    (tmp_path/"runtime"/live.MARKER).write_text(value)
    with pytest.raises(ValueError):
        live.active_key(tmp_path)


@pytest.mark.parametrize("failure",["changed","not_ready","gate","none"])
def test_handover_and_failure_isolation(tmp_path,monkeypatch,failure):
    old,_=legacy(tmp_path)
    events=[]
    target=tmp_path/"runtime"/("e"*16)/"LabConsole.exe"
    services=[]
    def write(path,content,public_read=False):
        with path.open("xb") as handle:
            handle.write(content)
    def probe(root,pipe=live.PIPE):
        if pipe==LEGACY:
            return dict(version="2.5.11",device_id=old.meta["device_id"])
        if services:
            return services[0].dispatch_session(OWNER,dict(action="upgrade_status"),1,"auth")
    def register(scheduler,tasks,exe,key,previous):
        assert not previous and target==exe
        def run(arg):
            events.append("run")
            folder=live.ledger_dir(tmp_path,key)
            assert live.pending(folder)
            services.append(start(folder))
            if failure=="changed":
                old.start(OWNER,"C","Third",now=START)
            if failure=="not_ready":
                services[0].imported_rows=0
        return SimpleNamespace(Run=run)
    def gate(root,folder):
        if failure=="gate":
            raise ValueError("conflict")
    monkeypatch.setattr(live,"_probe",probe)
    monkeypatch.setattr(live,"_task_folder",lambda:(None,None))
    monkeypatch.setattr(live,"_existing",lambda *_:None)
    monkeypatch.setattr(live,"_register",register)
    monkeypatch.setattr(live,"_verify_login",lambda *_:None)
    monkeypatch.setattr(live,"_install_image",lambda root:target)
    monkeypatch.setattr(live,"_login",lambda exe:events.append("login"))
    monkeypatch.setattr(live,"create_protected_directory",lambda path:path.mkdir())
    monkeypatch.setattr(live,"write_protected_file",write)
    monkeypatch.setattr(live,"_check_gate",gate)
    try:
        if failure!="none":
            with pytest.raises(ValueError):
                live._handover(tmp_path)
            assert live.active_key(tmp_path) is None and events==["run"]
            assert not live.pending(services[0].folder)
        else:
            assert live._handover(tmp_path)["rows"]==2
            key=live.active_key(tmp_path)
            assert events==["run","login"] and services[0].folder==live.ledger_dir(tmp_path,key)
            old.start(OWNER,"C","LegacyExtra",now=START)
            action=SimpleNamespace(Arguments="--live-host "+key,Path=str(target))
            task=SimpleNamespace(Enabled=True,Definition=SimpleNamespace(Actions=SimpleNamespace(Item=lambda i:action)))
            monkeypatch.setattr(live,"_existing",lambda *_:task)
            assert live._handover(tmp_path)["rows"]==2
            assert events.count("run")==1 and live.active_key(tmp_path)==key
    finally:
        for service in services:
            service.close()


def test_legacy_ui_selects_live_flow_and_cancel_does_nothing(monkeypatch):
    from portable_console import app
    seen=[]
    window=SimpleNamespace(pipe=LEGACY,backend_version="2.5.11",setup_running=False,mutating=False,
        pending_mutation=None,root=None,migrate_live=lambda:seen.append("offer"))
    app.ConsoleApp.setup(window)
    assert seen==["offer"]
    monkeypatch.setattr(app.messagebox,"askyesno",lambda *a,**kw:False)
    monkeypatch.setattr(app,"elevated",lambda *_:pytest.fail("cancelled"))
    app.ConsoleApp.migrate_live(window)
    assert not window.setup_running


def test_cli_is_exclusive(monkeypatch):
    from portable_console import entry
    monkeypatch.setattr(sys,"argv",["LabConsole.exe","--migrate-live","--setup-host"])
    with pytest.raises(ValueError,match="混用"):
        entry.main()


def test_regular_setup_cannot_reopen_old_db_after_activation(monkeypatch):
    from portable_console import runtime,updates
    monkeypatch.setattr(sys,"frozen",True,raising=False)
    monkeypatch.setattr(live,"active_key",lambda:KEY)
    monkeypatch.setattr(updates,"require_idle",lambda:pytest.fail("in-place installer"))
    seen=[]
    monkeypatch.setattr(live,"migrate",lambda:seen.append("live"))
    assert runtime.setup_host().name=="LabConsole.exe" and seen==["live"]
