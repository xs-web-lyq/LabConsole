"""Publication, privacy and bounded background storage using synthetic data."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import pytest

from test_solver_ledger import lab, register, event, START, OWNER
from test_monitor_service import lab as service_lab, start


def test_public_snapshot_omits_windows_actor_but_local_audit_preserves_it(lab):
    reg=register(lab)
    event(lab,reg,"unknown",0)
    lab[1][0]=START+100
    lab[0].confirm(OWNER,"b1",START,START+50,"synthetic evidence","private-actor")
    value=lab[0].snapshot()
    assert "actor" not in value["confirmations"][0]
    assert OWNER not in json.dumps(value)
    with lab[0].store.connect() as db:
        assert db.execute("SELECT actor FROM solver_confirmations").fetchone()[0]==OWNER


def test_future_period_cannot_be_reported_as_zero_observed_usage(lab):
    with pytest.raises(ValueError,match="尚未开始"):
        lab[0].report(period="week",week_ending="2026-12-18")
    with pytest.raises(ValueError,match="尚未开始"):
        lab[0].report(period="month",month="2027-01")


def test_concurrent_report_exports_always_publish_complete_bundle(lab):
    register(lab)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:lab[0].export_report(lab[2]),range(24)))
    parent=Path(results[0]["directory"]).parent
    latest=parent/json.loads((parent/"latest.json").read_text(encoding="utf-8"))["directory"]
    assert latest.is_dir()
    assert {p.name for p in latest.iterdir()}=={"summary.csv","details.csv","report.json"}
    assert len({r["directory"] for r in results})==24


def test_automatic_reports_keep_two_bundles_and_explicit_exports(lab):
    register(lab)
    explicit=Path(lab[0].export_report(lab[2])["directory"])
    for _ in range(12):
        newest=Path(lab[0].export_report(lab[2],automatic=True)["directory"])
    parent=newest.parent
    assert len(list(parent.glob("auto-r*")))==2
    assert newest.is_dir() and explicit.is_dir()
    assert json.loads((parent/"latest.json").read_text(encoding="utf-8"))["directory"]==newest.name


def test_auto_cleanup_leaves_unknown_files_untouched(lab):
    register(lab)
    protected=Path(lab[0].export_report(lab[2],automatic=True)["directory"])
    (protected/"user-note.txt").write_text("synthetic",encoding="utf-8")
    for _ in range(5):
        lab[0].export_report(lab[2],automatic=True)
    assert (protected/"user-note.txt").read_text(encoding="utf-8")=="synthetic"


def test_background_reports_throttle_and_backfill_missed_periods(service_lab,monkeypatch):
    service,_,clock,_=service_lab
    calls=[]
    monkeypatch.setattr(service.ledger,"export_report",lambda folder,**options:calls.append(options))
    start(service_lab)
    service.export_due()
    assert len(calls)==2 and all(row["automatic"] for row in calls)
    start_count=len(calls)
    with service.store.connect() as db:
        service.ledger._bump(db)
    clock[0]+=60
    service.export_due()
    assert len(calls)==start_count
    clock[0]+=3600
    service.export_due()
    assert len(calls)==start_count+2
    clock[0]=START+35*86400
    service.export_due()
    weeks={row["week_ending"] for row in calls if row["period"]=="week"}
    months={row["month"] for row in calls if row["period"]=="month"}
    assert len(weeks)==6 and months=={"2026-12","2027-01"}
