"""Production API integration. No installed service, registry or solver touched."""
import json
import sqlite3

import pytest

from portable_console.monitor_service import MonitorService
from portable_console.host_guard import HostGuard
from portable_console.solver_ledger import BASIS
from test_passive_monitor import Scanner, Observer
from test_solver_ledger import START, OWNER


@pytest.fixture
def lab(tmp_path):
    clock=[START]
    scanner=Scanner()
    service=MonitorService(tmp_path,"fixture-server",boot="boot",clock=lambda:clock[0],scanner=scanner,observer_factory=Observer)
    service.monitor.poll_interval=0
    yield service,scanner,clock,tmp_path
    service.close()


def request(lab,action,**values):
    return lab[0].dispatch_session(OWNER,{"action":action,**values},1,"auth")


def start(lab,identifier="A"):
    return request(lab,"start",student_id=identifier,student="Fixture "+identifier)["entry"]


def test_export_ticket_restricted_to_login_session_and_known_csv_pair(lab):
    import base64
    from pathlib import Path
    result=request(lab,"solver_export",period="week")
    for index in (0,1):
        body=dict(ticket=result["ticket"],index=index,offset=0)
        page=request(lab,"solver_csv",**body)
        assert base64.b64decode(page["content"])==Path(result["files"][index]).read_bytes()
        with pytest.raises(ValueError):
            lab[0].dispatch_session(OWNER,dict(action="solver_csv",**body),1,"other-login")
    for index in (True,-1,2,"../usage.db"):
        with pytest.raises(ValueError):
            request(lab,"solver_csv",ticket=result["ticket"],index=index,offset=0)


def test_start_list_and_archive_use_passive_capabilities(lab):
    reg=start(lab)
    assert "session_token" not in reg
    result=request(lab,"list")
    assert result["basis"]==BASIS
    assert result["current_ids"]==[reg["id"]]
    assert result["entries"][0]["solver_seconds"]==0
    assert "archive_registration" in result["capabilities"]
    request(lab,"archive_registration",id=reg["id"],request_id="request-1")
    assert not request(lab,"list")["entries"]
    assert request(lab,"list",include_archived=True)["entries"][0]["archived"]
    assert start(lab,"B")


def test_legacy_gate_clients_get_no_permission_dependency(lab):
    for action in ("gate_context","gate_authorize","gate_validate"):
        result=request(lab,action,target="fixture.exe",grant="expired")
        assert result["allowed"] and result["grant"] is None
        assert result["observation"] is None
    assert request(lab,"gate_started",grant="expired",pid=999)["tracked"]
    assert not lab[0].ledger.snapshot()["intervals"]
    assert lab[0].stop_computation(OWNER,"any-token")==0


def test_unknown_endpoint_batch_handoff_and_existing_python_owner(lab):
    a=start(lab)
    service,scanner,clock,_=lab
    scanner.add(10,START+1,"python.exe")
    scanner.add(20,START+2,"fluent.exe",parent=10)
    clock[0]=START+3
    service.tick()
    batches=request(lab,"solver_list")["batches"]
    assert len(batches)==1 and batches[0]["registration_id"]==a["id"]
    assert batches[0]["pending_review"] and batches[0]["solver_seconds"]==0
    request(lab,"archive_registration",id=a["id"],request_id="archive-a")
    b=start(lab,"B")
    scanner.add(30,START+4,"fluent.exe",parent=10)
    clock[0]=START+5
    service.tick()
    state=service.ledger.snapshot()
    assert state["batches"][0]["registration_id"]==a["id"]
    assert all(i["registration_id"]!=b["id"] for i in state["intervals"])


def test_scan_failure_has_visible_status_and_never_launches_or_kills(lab,monkeypatch):
    import psutil
    def forbidden(*args,**kwargs):
        raise AssertionError("process control must not be used")
    monkeypatch.setattr(psutil,"Process",forbidden)
    lab[1].scan_error=True
    lab[0].tick()
    assert lab[0].last_error
    assert request(lab,"list")["monthly"]["error"]


def test_request_id_required_and_confirm_has_structured_audit(lab):
    reg=start(lab)
    with pytest.raises(ValueError,match="请求编号"):
        request(lab,"archive_registration",id=reg["id"])
    lab[0].ledger.consume(dict(kind="instance_seen",batch_id="b",instance_id="i",registration_id=reg["id"],observed_at=START,created=START))
    lab[2][0]=START+100
    result=request(lab,"solver_confirm",batch_id="b",started=START,ended=START+60,note="fixture submitter statement",request_id="confirm-1")
    assert result["confirmation"]["actor"]==OWNER
    assert request(lab,"solver_report",period="week")["report"]["summary"][0]["manual_hours"]==1/60
    assert request(lab,"solver_export",period="week")["files"]


def test_snapshot_is_available_without_changing_legacy_task_source(lab):
    start(lab)
    legacy=lab[3]/"task-snapshot.json"
    legacy.write_text('{"fixture":"old auxiliary"}',encoding="utf-8")
    before=legacy.read_bytes()
    lab[0].export()
    value=json.loads((lab[3]/"solver-usage-v2.json").read_text(encoding="utf-8"))
    assert value["accounting_basis"]==BASIS
    assert legacy.read_bytes()==before
    assert not (lab[3]/"usage-snapshot.json").exists()


def test_current_id_and_archive_are_independent_of_history_page(lab):
    with lab[0].store.connect() as db:
        for i in range(305):
            db.execute("INSERT INTO entries(id,student_id,student,owner,purpose,started,ended,note,tracked,control_active) VALUES(?,?,?,?,?,?,NULL,'',1,0)",
                       (f"history-{i}",f"H{i}","Fixture History",OWNER,"",START+i+1))
            db.execute("INSERT INTO solver_registrations VALUES(?,NULL,1)",(f"history-{i}",))
    current=start(lab)
    result=request(lab,"list",limit=20)
    assert result["current_ids"]==[current["id"]]
    assert result["entries"][0]["id"]==current["id"]
    assert result["has_more"]
    assert result["finishable_ids"]==[row["id"] for row in result["entries"]]
    later=request(lab,"list",offset=40,limit=20)
    assert current["id"] not in {row["id"] for row in later["entries"]}
    assert later["finishable_ids"]==[current["id"],*[row["id"] for row in later["entries"]]]
    listed=request(lab,"solver_list")
    assert len(listed["registrations"])==200 and listed["registrations_truncated"]
    assert len(json.dumps(listed).encode())<1024*1024
    archived=request(lab,"archive_registration",id="history-0",request_id="archive-old")
    assert archived["entry"]["archived"]


def test_finishable_ids_are_current_plus_owned_unarchived_page_with_one_history_read(lab,monkeypatch):
    def row(identifier,started,owner=OWNER,archived=False,current=False):
        return dict(id=identifier,started=started,owner=owner,archived=archived,control_active=current)
    current=row("current",1,owner=OWNER.upper(),current=True)
    foreign=row("foreign",30,owner="PC\\other")
    rows=[current,row("ours",20),foreign,row("archived",40,archived=True)]
    calls=[]
    def registrations(include_archived=False):
        calls.append(include_archived)
        return list(rows)
    monkeypatch.setattr(lab[0].ledger,"registrations",registrations)
    monkeypatch.setattr(lab[0].ledger,"controls",lambda:[current,{**foreign,"control_active":True}])
    result=request(lab,"list",include_archived=True,offset=1,limit=3)
    assert calls==[True]
    assert [row["id"] for row in result["entries"]]==["archived","foreign","ours"]
    assert result["current_ids"]==["current"]
    assert result["finishable_ids"]==["current","ours"]
    empty=request(lab,"list",include_archived=True,offset=1000,limit=200)
    assert calls==[True,True] and not empty["entries"]
    assert empty["finishable_ids"]==["current"]


def test_finishable_ids_stay_bounded_by_page_even_with_large_history(lab,monkeypatch):
    rows=[dict(id=f"history-{n}",started=n,owner=OWNER,archived=False,control_active=False) for n in range(3000)]
    current={**rows[0],"id":"current","control_active":True}
    calls=[]
    monkeypatch.setattr(lab[0].ledger,"registrations",lambda *a:(calls.append(1) or [current,*rows]))
    monkeypatch.setattr(lab[0].ledger,"controls",lambda:[current])
    result=request(lab,"list",offset=100,limit=200)
    assert calls==[1] and result["total"]==3001
    assert len(result["entries"])==200 and len(result["finishable_ids"])==201
    assert set(result["finishable_ids"])=={"current",*[row["id"] for row in result["entries"]]}
    assert len(json.dumps(result).encode())<1024*1024


@pytest.mark.parametrize("pagination",[{"limit":0},{"limit":201},{"limit":True},{"offset":-1}])
def test_invalid_list_page_is_rejected_before_reading_history(lab,monkeypatch,pagination):
    def forbidden(*a):
        raise AssertionError("Invalid page must not load all history")
    monkeypatch.setattr(lab[0].ledger,"registrations",forbidden)
    with pytest.raises(ValueError,match="分页"):
        request(lab,"list",**pagination)


@pytest.mark.parametrize("count",[0,200,201])
def test_solver_report_caps_both_payload_lists_but_export_keeps_complete_history(lab,count):
    from pathlib import Path
    import csv
    service,_,clock,_=lab
    clock[0]=START+100
    with service.store.connect() as db:
        db.executemany("INSERT INTO entries(id,student_id,student,owner,purpose,started,ended,note,tracked,control_active,last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?)",[
            (f"r{n}",f"P{n:05}",f"Synthetic {n}",OWNER,"",START,START+60,"",1,0,START+60) for n in range(count)])
        db.executemany("INSERT INTO solver_registrations(registration_id,archived_at,legacy) VALUES(?,?,0)",[
            (f"r{n}",START+60) for n in range(count)])
        db.executemany("INSERT INTO solver_batches(batch_id,registration_id,boot,started,last_seen,state,reason) VALUES(?,?,?,?,?,?,?)",[
            (f"b{n}",f"r{n}","boot",START,START+60,"stopped","synthetic") for n in range(count)])
        db.executemany("INSERT INTO solver_instances(instance_id,batch_id,state,last_seen,closed) VALUES(?,?,?,?,1)",[
            (f"i{n}",f"b{n}","stopped",START+60) for n in range(count)])
        db.executemany("INSERT INTO solver_intervals(interval_id,registration_id,batch_id,instance_id,started,ended,confirmed_until,evidence,confirmation_id) VALUES(?,?,?,?,?,?,?,'observed',NULL)",[
            (f"span{n}",f"r{n}",f"b{n}",f"i{n}",START,START+60,START+60) for n in range(count)])
    report=request(lab,"solver_report",period="week",limit=10000,detail_limit=None)["report"]
    assert report["summary_total"]==count and report["summary_truncated"] is (count>200)
    assert len(report["summary"])==min(count,200)
    assert report["details_total"]==count and report["details_truncated"] is (count>200)
    assert len(report["details"])==min(count,200)
    assert len(json.dumps(report).encode())<1024*1024
    exported=request(lab,"solver_export",period="week",limit=1,detail_limit=1)
    complete=json.loads((Path(exported["directory"])/"report.json").read_text(encoding="utf-8"))
    assert len(complete["summary"])==count and len(complete["details"])==count
    assert not complete["details_truncated"]
    for file in exported["files"]:
        with Path(file).open(encoding="utf-8-sig",newline="") as stream:
            assert len(list(csv.DictReader(stream)))==count


def test_restart_freezes_observation_downtime_and_takes_one_migration_backup(lab):
    service,scanner,clock,folder=lab
    reg=start(lab)
    service.ledger.consume(dict(kind="solver_state",batch_id="b",instance_id="i",registration_id=reg["id"],observed_at=START,state="running",observer_generation="g",sequence=1))
    clock[0]=START+10
    service.ledger.consume(dict(kind="solver_state",batch_id="b",instance_id="i",registration_id=reg["id"],observed_at=START+10,state="running",observer_generation="g",sequence=2))
    service.close()
    clock[0]=START+100
    restarted=MonitorService(folder,"fixture-server",boot="boot",clock=lambda:clock[0],scanner=scanner,observer_factory=Observer)
    try:
        assert restarted.ledger.registrations()[0]["solver_seconds"]==10
        assert restarted.ledger.registrations()[0]["pending_review"]
        assert restarted.backup is None
    finally:
        restarted.close()


def test_legacy_database_backup_precedes_freezing_manual_declaration(tmp_path):
    from local_usage.store import Store
    store=Store(tmp_path/"usage.db","fixture")
    old=store.start(OWNER,"OLD","Fixture Old",now=START-100)
    service=MonitorService(tmp_path,"fixture",boot="boot",clock=lambda:START,scanner=Scanner(),observer_factory=Observer)
    try:
        assert service.backup.is_file()
        with sqlite3.connect(service.backup) as db:
            assert db.execute("SELECT ended FROM entries WHERE id=?",(old["id"],)).fetchone()[0] is None
        with service.store.connect() as db:
            assert db.execute("SELECT ended FROM entries WHERE id=?",(old["id"],)).fetchone()[0]==old["started"]
        assert start((service,None,None,None))
    finally:
        service.close()


def test_host_guard_refuses_live_or_ambiguous_pipe_before_migration(tmp_path):
    with pytest.raises(RuntimeError,match="已有登记服务"):
        with HostGuard(tmp_path,"fixture",probe=lambda:{"version":"old"}):
            pytest.fail("must not reach mutation")
    def timeout():
        raise TimeoutError
    with pytest.raises(RuntimeError,match="无法核实"):
        with HostGuard(tmp_path,"fixture",probe=timeout):
            pytest.fail("must not reach mutation")
    def absent():
        raise FileNotFoundError
    with HostGuard(tmp_path,"fixture",probe=absent):
        with pytest.raises(RuntimeError,match="已运行"):
            with HostGuard(tmp_path,"fixture",probe=absent):
                pytest.fail("duplicate host")
