"""Pure-solver evidence acceptance using temporary SQLite and synthetic people."""
from datetime import datetime
import json
from pathlib import Path

import pytest

from local_usage.store import Store, TZ
from portable_console.solver_ledger import SolverLedger, period_bounds

OWNER="PC\\shared"
TOKEN="boot:1:auth"
START=datetime(2026,12,11,8,tzinfo=TZ).timestamp()


@pytest.fixture
def lab(tmp_path):
    clock=[START]
    store=Store(tmp_path/"usage.db","fixture-server")
    ledger=SolverLedger(store,"boot",lambda:clock[0])
    return ledger,clock,tmp_path


def register(lab,student="A"):
    return lab[0].start(OWNER,TOKEN,student,"Fixture "+student)


def event(lab,reg,state,at,instance="i1",batch="b1",seq=1,generation="g1",**extra):
    ledger,clock,_=lab
    clock[0]=max(clock[0],START+at)
    return ledger.consume(dict(kind="solver_state",instance_id=instance,batch_id=batch,registration_id=reg["id"] if reg else None,
        boot="boot",pid=10,created=START,state=state,observed_at=START+at,sequence=seq,
        observer_generation=generation,monotonic_ns=int((1000+at)*1e9),**extra))


def seconds(lab,reg):
    return next(r["solver_seconds"] for r in lab[0].registrations(True) if r["id"]==reg["id"])


def test_registration_and_preparation_do_not_count(lab):
    reg=register(lab)
    lab[1][0]+=7200
    assert seconds(lab,reg)==0
    with lab[0].store.connect() as db:
        assert not db.execute("SELECT 1 FROM entry_intervals WHERE entry_id=?",(reg["id"],)).fetchone()
    event(lab,reg,"running",7200)
    event(lab,reg,"paused",7260,seq=2)
    lab[1][0]+=1000
    assert seconds(lab,reg)==60


def test_unknown_source_cannot_freeze_independent_reliable_source(lab):
    reg=register(lab)
    event(lab,reg,"running",0)
    event(lab,reg,"running",10,instance="i2",seq=1)
    event(lab,reg,"running",20,seq=2)
    event(lab,reg,"unknown",30,seq=3)
    event(lab,reg,"stopped",200,instance="i2",seq=2)
    assert seconds(lab,reg)==200


@pytest.mark.parametrize("order",[("i1","i2"),("i2","i1")])
def test_stop_arrival_order_has_identical_union(lab,order):
    reg=register(lab)
    event(lab,reg,"running",0,instance="i1")
    event(lab,reg,"running",0,instance="i2")
    ends={"i1":50,"i2":100}
    for instance in order:
        event(lab,reg,"stopped",ends[instance],instance=instance,seq=2)
    assert seconds(lab,reg)==100


def test_duplicates_retired_generation_and_reconnect_gap(lab):
    reg=register(lab)
    assert event(lab,reg,"running",0)
    assert event(lab,reg,"running",10,seq=2)
    assert not event(lab,reg,"stopped",11,seq=2)
    event(lab,reg,"unknown",20,generation="g2")
    assert not event(lab,reg,"running",25,seq=3)
    event(lab,reg,"running",30,generation="g2",seq=2)
    event(lab,reg,"stopped",60,generation="g2",seq=3)
    assert seconds(lab,reg)==40


def test_missing_stop_sequence_does_not_bridge_idle(lab):
    reg=register(lab)
    event(lab,reg,"running",0)
    event(lab,reg,"running",10,seq=2)
    event(lab,reg,"running",100,seq=5)
    event(lab,reg,"stopped",110,seq=6)
    assert seconds(lab,reg)==20


def test_clock_reversal_freezes_until_reliable_time_returns(lab):
    reg=register(lab)
    event(lab,reg,"running",0)
    event(lab,reg,"running",40,seq=2)
    event(lab,reg,"stopped",30,seq=3)
    lab[1][0]=START+100
    assert seconds(lab,reg)==40
    assert lab[0].instances()[0]["state"]=="unknown"


def test_forward_wall_jump_is_not_added_as_calculation(lab):
    reg=register(lab)
    event(lab,reg,"running",0)
    event(lab,reg,"running",10,seq=2)
    lab[1][0]=START+4000
    lab[0].consume(dict(kind="solver_state",batch_id="b1",instance_id="i1",state="running",observed_at=START+4000,
                        sequence=3,observer_generation="g1",monotonic_ns=1020_000_000_000))
    assert seconds(lab,reg)==10


def test_archive_is_retry_safe_and_original_batch_continues(lab):
    reg=register(lab)
    event(lab,reg,"running",0)
    event(lab,reg,"running",10,seq=2)
    response=lab[0].archive(reg["id"],OWNER,"archive-request")
    assert response["stopped"]==0 and response["continued"]
    assert lab[0].archive(reg["id"],OWNER,"archive-request")==response
    assert not lab[0].registrations()
    b=register(lab,"B")
    event(lab,reg,"stopped",100,seq=3)
    assert seconds(lab,reg)==100 and seconds(lab,b)==0
    assert lab[0].controls()[0]["id"]==b["id"]


def test_other_windows_owner_cannot_archive_or_confirm(lab):
    reg=register(lab)
    event(lab,reg,"unknown",0)
    lab[1][0]+=100
    with pytest.raises(ValueError,match="账号"):
        lab[0].archive(reg["id"],"PC\\other","bad-archive")
    with pytest.raises(ValueError,match="账号"):
        lab[0].confirm("PC\\other","b1",START,START+50,"fixture evidence","bad-confirm")
    assert lab[0].controls()


def test_manual_confirmation_union_and_exact_retry(lab):
    reg=register(lab)
    event(lab,reg,"running",0)
    event(lab,reg,"stopped",3600,seq=2)
    lab[1][0]=START+5400
    result=lab[0].confirm(OWNER,"b1",START+1800,START+5400,"fixture operator evidence","confirmation-1")
    assert lab[0].confirm(OWNER,"b1",START+1800,START+5400,"fixture operator evidence","confirmation-1")==result
    report=lab[0].report("week")
    row=report["summary"][0]
    assert row["automatic_hours"]==1
    assert row["manual_hours"]==.5
    assert row["total_hours"]==1.5
    assert len(lab[0].snapshot()["confirmations"])==1
    with pytest.raises(ValueError,match="不同操作"):
        lab[0].confirm(OWNER,"b1",START+1800,START+5000,"changed","confirmation-1")


def test_unassigned_evidence_does_not_get_current_person_until_explicit_confirmation(lab):
    reg=register(lab)
    event(lab,None,"running",0)
    event(lab,None,"stopped",100,seq=2)
    assert seconds(lab,reg)==0
    assert not lab[0].report()["summary"]
    lab[0].confirm(OWNER,"b1",START,START+100,"fixture batch submission proof","bind-1",reg["id"])
    assert seconds(lab,reg)==100
    assert lab[0].snapshot()["batches"][0]["registration_id"]==reg["id"]


def test_snapshot_is_versioned_private_data_free_and_refresh_does_not_change_facts(lab):
    reg=register(lab)
    event(lab,reg,"running",0)
    first=lab[0].snapshot()
    lab[1][0]+=10
    second=lab[0].snapshot()
    assert first["facts_hash"]==second["facts_hash"]
    assert first["snapshot_id"]!=second["snapshot_id"]
    assert first["ledger_revision"]==second["ledger_revision"]
    assert "session_token" not in json.dumps(second)
    assert OWNER not in json.dumps(second)
    assert second["kind"]=="solver-usage" and second["accounting_basis"]=="solver-running-v1"


def test_atomic_snapshot_failure_keeps_previous_complete_file(lab,monkeypatch):
    register(lab)
    lab[0].export(lab[2])
    path=lab[2]/"solver-usage-v2.json"
    before=path.read_bytes()
    original=Path.replace
    def denied(self,target):
        if self.name=="solver-usage-v2.tmp":
            raise PermissionError("fixture replacement denied")
        return original(self,target)
    monkeypatch.setattr(Path,"replace",denied)
    with pytest.raises(PermissionError):
        lab[0].export(lab[2])
    assert path.read_bytes()==before


def test_report_bundle_pointer_only_publishes_complete_pair(lab,monkeypatch):
    register(lab)
    first=lab[0].export_report(lab[2])
    pointer=Path(first["directory"]).parent/"latest.json"
    before=pointer.read_bytes()
    original=Path.write_text
    def fail_detail(self,*args,**kwargs):
        if self.name=="details.csv":
            raise PermissionError("fixture occupied detail")
        return original(self,*args,**kwargs)
    monkeypatch.setattr(Path,"write_text",fail_detail)
    with pytest.raises(PermissionError):
        lab[0].export_report(lab[2])
    assert pointer.read_bytes()==before


def test_week_uses_saturday_to_friday_and_rejects_other_weekday():
    label,left,right=period_bounds("week",week_ending="2026-12-11")
    assert datetime.fromtimestamp(left,TZ).isoformat()=="2026-12-05T00:00:00+08:00"
    assert datetime.fromtimestamp(right,TZ).isoformat()=="2026-12-12T00:00:00+08:00"
    assert right-left==7*86400
    with pytest.raises(ValueError):
        period_bounds("week",week_ending="2026-12-12")


def test_legacy_accounting_is_frozen_without_becoming_solver_evidence(tmp_path):
    store=Store(tmp_path/"usage.db","fixture-server")
    old=store.start(OWNER,"OLD","Fixture Old",now=START-100,session_token=TOKEN,tracked=True)
    with store.connect() as db:
        db.execute("UPDATE entry_intervals SET last_seen=? WHERE entry_id=?",(START-20,old["id"]))
        db.execute("UPDATE entries SET last_seen=? WHERE id=?",(START-20,old["id"]))
    ledger=SolverLedger(store,"boot",lambda:START)
    assert not ledger.snapshot()["intervals"]
    assert ledger.registrations()[0]["legacy"]
    with store.connect() as db:
        row=db.execute("SELECT * FROM entry_intervals WHERE entry_id=?",(old["id"],)).fetchone()
        assert row["ended"]==START-20
    ledger.start(OWNER,TOKEN,"NEW","Fixture New")


def test_late_old_owner_event_does_not_reassign_batch(lab):
    a=register(lab)
    event(lab,a,"running",0)
    lab[0].archive(a["id"],OWNER,"archive-a")
    b=register(lab,"B")
    assert not event(lab,b,"running",10,instance="i2")
    assert lab[0].snapshot()["batches"][0]["registration_id"]==a["id"]


def test_process_exit_caps_unknown_gap(lab):
    reg=register(lab)
    event(lab,reg,"unknown",0)
    event(lab,reg,"unknown",10,seq=2,closed=True,reason="process_exit")
    lab[1][0]+=1000
    assert lab[0].snapshot()["gaps"][0]["ended"]==START+10


def test_python_candidates_without_fluent_are_not_public_batches(lab):
    reg=register(lab)
    assert not lab[0].consume(dict(kind="batch_seen",batch_id="background-python",registration_id=reg["id"],observed_at=START))
    assert not lab[0].batches()
