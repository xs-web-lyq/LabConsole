"""2.6.9 regressions. Synthetic solver processes, private ledgers and temporary logs only."""
from datetime import datetime
from types import SimpleNamespace
import time
import pytest

from portable_console import progress_evidence as pe
from portable_console.monitor_service import describe_observations
from test_monitor_service import lab, request, start
from test_passive_monitor import Observer
from test_sidebar import desktop, wait_for
from test_solver_ledger import START, OWNER, event

HEADER = b"  iter    continuity  x-velocity  y-velocity time/iter\n"
ROW = b"   32  1.00e-05  2.000e-06  2.7E-4 0:00:38 100\n"


@pytest.mark.parametrize("raw,expected",[
    (HEADER+ROW,("iteration",32)), (ROW,None), (HEADER+ROW[:-1],None),
    (HEADER+ROW+b"Calculation complete.\n",None),
    (HEADER+ROW+b"> /solve/iterate 200\n",None),
    (b"Flow time = 1.5 s, time step = 42\n",("step",42)),
    (b"Flow time = 1e999 s, time step = 40\n",None),
    (HEADER+ROW.replace(b"1.00",b"NaN"),None),
])
def test_progress_requires_complete_output(raw,expected):
    assert pe.progress(raw)==expected


def test_native_readonly_progress(tmp_path,monkeypatch):
    import win32api
    stamp=time.time()
    pid=126
    proc=SimpleNamespace(create_time=lambda:stamp,cwd=lambda:str(tmp_path))
    monkeypatch.setattr(pe.psutil,"Process",lambda _:proc)
    name="fluent-"+datetime.now().strftime("%Y%m%d-%H%M%S")+"-126.trn"
    path=tmp_path/name
    path.write_bytes(HEADER+ROW)
    ident=(win32api.GetUserNameEx(2),1,"auth")
    fact=dict(name="fluent.exe",created=stamp,pid=pid)
    reader=pe.TranscriptReader()
    assert reader._sample(fact,ident).point==("iteration",32)
    assert reader.sample([dict(fact,pid=127)],ident) is None
    assert reader.sample([dict(fact,created=stamp-3600)],ident) is None
    assert reader.sample([dict(fact,name="fl_mpi242.exe")],ident) is None
    assert reader.sample([fact],("S-1-0-0",1,"auth")) is None
    assert path.read_bytes()==HEADER+ROW
    link=tmp_path/"alias"
    link.hardlink_to(path)
    assert reader.sample([fact],ident) is None


def fake_scan(lab, endpoint):
    service,scanner,clock,_=lab
    service.monitor.monotonic=lambda:clock[0]
    service.tick()
    scanner.add(10,START+1)
    args=["fluent.exe",r"-sifile=C:\temp\serverinfo.txt"] if endpoint else None
    scanner.add(20,START+2,"fluent.exe",parent=10,args=args)
    def read(sec,count,identity=(1,)):
        clock[0]=START+sec
        sample=None if count is None else pe.Sample(identity,100+count,("iteration",count))
        scanner.progress_sample=lambda *a:sample
        service.tick()
        assert not service.last_error
        return request(lab,"solver_list",include_archived=True)["batches"][0]
    return read


@pytest.mark.parametrize("endpoint",[False,True])
def test_progress_stall_and_channel_boundaries(lab,endpoint):
    read=fake_scan(lab,endpoint)
    first=read(3,10)
    assert first["live_instances"]==1 and first["automatic_seconds"]==0
    if endpoint:
        Observer.values[-1].emit("unknown",at=START+3)
    read(4,10)
    assert read(6,11)["state"]=="running"
    assert read(8,11)["automatic_seconds"]==0
    assert read(10,12)["automatic_seconds"]==4
    if endpoint:
        Observer.values[-1].emit("running",at=START+11)
        assert read(11,13)["automatic_seconds"]==4
        Observer.values[-1].emit("paused","calculations_paused",at=START+15)
        assert read(15,18)["automatic_seconds"]==8
        assert read(17,20)["state"]=="paused"
    else:
        assert read(25,12)["state"]=="unknown"
        assert read(27,13)["automatic_seconds"]==4
        assert read(29,14,(2,))["automatic_seconds"]==4
        assert read(33,None)["state"]=="unknown"
        assert read(34,60)["automatic_seconds"]==4


def test_claim_continues_across_handover(lab):
    service,scanner,clock,_=lab
    read=fake_scan(lab,False)
    bid=read(3,1)["batch_id"]
    read(5,2)
    read(7,3)
    reg=start(lab,"NEXT")
    claim=dict(student="Fixture A",student_id="A",batch_ids=[bid],request_id="claim-batch")
    result=request(lab,"solver_claim",**claim)
    revision=service.ledger.snapshot()["ledger_revision"]
    assert request(lab,"solver_claim",**claim)==result
    assert service.ledger.snapshot()["ledger_revision"]==revision
    assert service.ledger.controls()[0]["id"]==reg["id"]
    del scanner.facts[20]
    read(8,None)
    scanner.add(30,START+9,"fluent.exe",parent=10)
    row=read(10,30)
    assert row["registration_id"]==result["registration_id"] and row["batch_id"]==bid
    read(12,31)
    assert read(14,32)["automatic_seconds"]==4
    assert service.ledger.restored_assignments()[bid]==result["registration_id"]
    assert request(lab,"solver_list",include_live=True)["batches"][0]["batch_id"]==bid
    manual=dict(batch_id=bid,started=START+4,ended=START+7,note="fixture review",request_id="review-claim")
    assert request(lab,"solver_confirm",**manual)==request(lab,"solver_confirm",**manual)
    row=request(lab,"solver_list",include_live=True)["batches"][0]
    assert row["manual_seconds"]==1 and row["solver_seconds"]==5


def test_atomic_claim_person_union_and_replay(lab):
    service,_,clock,path=lab
    data=(service.ledger,clock,path)
    for i in range(3):
        event(data,None,"running",0,"i"+str(i),"b"+str(i))
        event(data,None,"paused",60,"i"+str(i),"b"+str(i),seq=2)
    report=service.ledger.report()
    assert report["unassigned_batches"]==3 and report["unassigned_hours"]==pytest.approx(1/60)
    assert not report["summary"]
    claim=dict(student="Fixture A",student_id="A",batch_ids=["b1","b0"],request_id="bulk-claim")
    result=request(lab,"solver_claim",**claim)
    assert result["count"]==2
    with pytest.raises(ValueError):
        request(lab,"solver_claim",**dict(claim,request_id="collision",batch_ids=["b2","b0"]))
    with pytest.raises(ValueError):
        request(lab,"solver_claim",**dict(claim,batch_ids=["b2"]))
    assert [r["batch_id"] for r in request(lab,"solver_list",unassigned_only=True)["batches"]]==["b2"]
    for period in ("week","month"):
        report=request(lab,"solver_report",period=period)["report"]
        assert report["summary"][0]["total_hours"]==pytest.approx(1/60)
        assert report["summary"][0]["manual_hours"]==0
        assert report["unassigned_batches"]==1
    assert not service.ledger.controls()


def test_cached_preview_private_and_consistent(lab,monkeypatch):
    ledger=lab[0].ledger
    original=ledger.report()
    monkeypatch.setattr(ledger,"report",lambda **kw:dict(original,details=[dict(student_id="A",n=i) for i in range(210)]))
    report=request(lab,"solver_report")["report"]
    assert len(report["details"])==200 and report["details_truncated"]
    body=dict(detail_ticket=report["detail_ticket"],detail_student="A",offset=200)
    start(lab)
    page=request(lab,"solver_report",**body)
    assert page["revision"]==report["ledger_revision"] and len(page["details"])==10
    with pytest.raises(ValueError):
        lab[0].dispatch_session(OWNER,dict(action="solver_report",**body),2,"other")
    with pytest.raises(ValueError):
        request(lab,"solver_report",period="month",**body)


def test_private_observer_error():
    result=describe_observations(dict(instances=[dict(batch_id="b",reason="PRIVATE PATH")]))
    assert "PRIVATE" not in str(result) and result["b"]["live_instances"]==1


def test_gui_claim_filter_and_drilldown(desktop):
    root,app,click,state,messages,calls=desktop
    ledger=state["service"].ledger
    now=ledger.effective_from
    ledger.clock=lambda:now+75
    for i in range(2):
        for seq,status in enumerate(("running","paused"),1):
            ledger.consume(dict(kind="solver_state",instance_id="i"+str(i),batch_id="b"+str(i),
                boot=ledger.boot,pid=10,created=now,state=status,observed_at=now+60*(seq-1),
                sequence=seq,observer_generation="g",monotonic_ns=int((900+60*seq)*1e9)))
    click("批次与归档")
    view=app.solver_usage_window
    wait_for(root,lambda:len(view.batch_tree.get_children())==2)
    view.batch_tree.selection_set("b0","b1")
    root.update()
    view.claim_button.invoke()
    claim=view.claim_window
    claim.name.set("Fixture")
    claim.number.set("EXAMPLE")
    claim.submit_button.invoke()
    wait_for(root,lambda:not claim.window.winfo_exists() and not view.busy)
    assert not app.registered
    click("月报预览")
    wait_for(root,lambda:bool(view.preview))
    assert len(view.report_tree.get_children())==1
    view.report_tree.query.set("ZZZZ")
    assert not view.report_tree.get_children()
    view.report_tree.query.set("EXAMPLE")
    assert view.report_tree.get_children()==("0",)
    view.chart_click(SimpleNamespace(y=48))
    assert len(view.detail_window.table.get_children())==2
    view.detail_window.window.destroy()
    value=view.period_value.get()
    view.shift_period(-1)
    wait_for(root,lambda:bool(view.preview))
    assert value!=view.period_value.get()
    view.shift_period(1)
    wait_for(root,lambda:bool(view.preview))
    assert value==view.period_value.get()
    view.window.destroy()
    click("批次与归档")
    assert app.solver_usage_window is not view
