"""Exercise sidebar clicks with real Tk widgets and a private temporary ledger."""
import csv
import gc
import time
import tkinter as tk
from tkinter import ttk

import pytest
from portable_console import app as ui, people, updates
from portable_console.monitor_service import MonitorService
from test_passive_monitor import Scanner, Observer


def widgets(parent):
    for item in parent.winfo_children():
        yield item
        yield from widgets(item)


def wait_for(root, predicate, seconds=4):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        root.update()
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("Tk callback did not complete")


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    # Finalize prior Tk variables before creating the next Tcl interpreter.
    gc.collect()
    root=tk.Tk()
    root.withdraw()
    messages,actions,errors=[],[],[]
    state=dict(legacy=False, offline=False, old_gate=False, user_start=False)
    service=MonitorService(tmp_path/"service","Synthetic",boot="boot",scanner=Scanner(),observer_factory=Observer)
    state["service"]=service
    monkeypatch.setattr(service,"gate_state",lambda:dict(enabled=state["old_gate"],needs_recovery=False))
    root.report_callback_exception=lambda kind,exc,tb:errors.append((kind.__name__,str(exc)))
    def call(pipe,body,**kw):
        actions.append(body.copy())
        if state["offline"]:
            raise TimeoutError()
        result=service.dispatch_session("fixture",body,1,"fixture-auth")
        if body["action"]=="list" and state["legacy"]:
            result.update(version="2.5.11",capabilities=[])
        return result
    class Inline:
        def __init__(self,target,**kw):self.fn=target
        def start(self):self.fn()
    monkeypatch.setattr(ui.threading,"Thread",Inline)
    monkeypatch.setattr(ui, "call", call)
    monkeypatch.setattr(ui,"elevated",lambda *a:pytest.fail("must not elevate during a batch"))
    monkeypatch.setattr(updates,"process_names",lambda:["fluent.exe"])
    monkeypatch.setattr(updates,"latest",lambda:dict(version="2.6.99",sha256="0"*64))
    monkeypatch.setattr(ui.autostart,"status",lambda:dict(machine=False,machine_enabled=False,user=state["user_start"]))
    monkeypatch.setattr(ui.autostart,"boot_status",lambda:("开机任务待核实",False))
    monkeypatch.setattr(ui.autostart,"set_user",lambda b:state.update(user_start=b))
    monkeypatch.setattr(ui.autostart,"remember_choice",lambda:None)
    monkeypatch.setattr(people,"recent",lambda:[])
    monkeypatch.setattr(people,"remember",lambda *a:None)
    monkeypatch.setattr(people,"cleared_at",lambda:0)
    monkeypatch.setattr("portable_console.client_diagnostics.record_request_error",lambda *a:None)
    for method in ("showinfo","showerror","showwarning","askyesno"):
        monkeypatch.setattr(ui.messagebox,method,lambda title,text,**kw:messages.append((title,text)) or True)
    monkeypatch.setattr("tkinter.filedialog.askdirectory",lambda **kw:str(tmp_path))
    app=ui.ConsoleApp(root,pipe="LabConsole.Test.Sidebar",auto_setup=False)
    root.geometry("1080x770+3000+3000")
    root.deiconify()
    app.refresh()
    root.update()
    sidebar=root.winfo_children()[0]
    labels={w.cget("text"):w for w in widgets(sidebar) if isinstance(w,tk.Label) and w.bind("<Button-1>")}
    def click(name):
        widget=labels[name]
        assert widget.winfo_ismapped() and widget.winfo_height()>1
        widget.event_generate("<Button-1>",x=3,y=3)
        root.update()
        assert not errors,errors
    try:
        yield root,app,click,state,messages,actions
    finally:
        for task in root.tk.call("after","info"):
            root.after_cancel(task)
        root.destroy()
        service.close()
        assert not errors,errors


def test_history_compact_display_keeps_full_id_and_separate_solver_state(desktop,monkeypatch):
    from portable_console.solver_usage_dialog import elapsed
    root,app,click,state,messages,calls = desktop
    assert ui.backend_mode("2.6.5",ui.PASSIVE_CAPABILITIES)=="solver"
    key = "batch:"+"983ae57d"*8
    rows = [dict(batch_id=key, student="待核实归属", registration_id=None, state="running",
                 pending_review=True, automatic_seconds=587, manual_seconds=0)]
    request=app.request
    def respond(body, done, *args, **kwargs):
        # The real home page may refresh while the Tk dialog is being built.
        if body["action"]=="list":
            return request(body,done,*args,**kwargs)
        assert body["action"]=="solver_list"
        done(dict(batches=rows, registrations=[], controllers=[], total=len(rows)))
    monkeypatch.setattr(app,"request",respond)
    click("批次与归档")
    view=app.solver_usage_window
    view.window.geometry("920x580+3000+3000")
    root.update()
    assert [w.cget("text") for w in view.metrics]==["1","1","1","0"]
    assert view.batch_tree.item(key,"values")[:4]==("#983AE57D","待核实归属","00:09:47","00:00:00")
    assert elapsed(360061)=="100:01:01" and elapsed(None)=="—"
    assert view.prev.instate(["disabled"]) and view.next.instate(["disabled"])
    assert view.confirm_button.instate(["disabled"])
    view.batch_tree.selection_set(key)
    root.update()
    assert view.confirm_button.instate(["!disabled"]) and view.assign_button.instate(["!disabled"])
    copied=[]
    monkeypatch.setattr(view.window,"clipboard_clear",lambda:None)
    monkeypatch.setattr(view.window,"clipboard_append",copied.append)
    view.copy_batch.invoke()
    assert copied==[key]
    view.assign_button.invoke()
    dialog=view.assignment_window
    assert dialog.targets[dialog.target.get()]==key
    dialog.window.destroy()
    rows.clear()
    view.refresh()
    root.update()
    assert view.batch_tree.blank.winfo_ismapped() and view.copy_batch.instate(["disabled"])
    assert view.confirm_button.instate(["disabled"]) and view.assign_button.instate(["disabled"])


def test_click_every_sidebar_action(desktop,tmp_path,monkeypatch):
    root,app,click,state,messages,calls=desktop
    click("使用登记")
    assert root.focus_lastfor() == app.name_box
    assert "未登记" in app.banner_title.cget("text")
    app.fields["student"].set("Fixture")
    app.fields["student_id"].set("EXAMPLE")
    app.start_button.invoke()
    wait_for(root,lambda:app.registered)
    click("使用登记")
    assert app.tree.selection() and app.tree.selection()[0] in app.current
    click("批次与归档")
    view=app.solver_usage_window
    assert view.tabs.select()==str(view.batch_tab) and any(c["action"]=="solver_list" for c in calls)
    view.tabs.select(view.history_tab)
    wait_for(root,lambda:bool(view.history_tree.get_children()))
    row=view.history_tree.get_children()[0]
    view.history_tree.selection_set(row)
    view.archive_selected()
    wait_for(root,lambda:not app.registered and row not in app.tree.get_children())
    assert len([c for c in calls if c["action"]=="archive_registration"])==1
    for i,(label,period) in enumerate((("周报","week"),("月报","month")),1):
        click(label+"预览")
        wait_for(root,lambda:any(c["action"]=="solver_report" and c["period"]==period for c in calls))
        assert view.tabs.select()==str(view.report_tab) and view.period.get()==label
        assert view.chart.find_all()
        click("导出"+label)
        wait_for(root,lambda:len(list(tmp_path.glob("求解报表-*/details.csv")))==i)
        assert any(c["action"]=="solver_export" and c["period"]==period for c in calls)
    for path in tmp_path.glob("求解报表-*/*.csv"):
        with path.open(encoding="utf-8-sig") as f:
            assert next(csv.reader(f))[:2]==["学号/编号","姓名"]
    assert not list(tmp_path.glob("求解报表-*/*.part"))
    assert len([c for c in calls if c["action"]=="solver_csv"])==4
    view.period_value.set("invalid")
    assert not view.chart.find_all()
    state["old_gate"]=True
    click("ANSYS 门禁")
    assert "旧版" in messages[-1][1] and app.cards["gate"].get()=="旧规则待查"
    assert not any(c["action"].startswith("gate_") for c in calls)
    click("开机自启动")
    window=next(x for x in root.winfo_children() if isinstance(x,tk.Toplevel) and x.title()=="开机自启动")
    toggle=next(x for x in widgets(window) if isinstance(x,ttk.Checkbutton))
    toggle.invoke()
    assert state["user_start"]
    def denied(*a):
        raise PermissionError("fixture")
    monkeypatch.setattr(ui.autostart,"set_user",denied)
    toggle.invoke()
    assert toggle.instate(["selected"]) and messages[-1][0]=="未能更改"
    window.destroy()
    click("修复 / 更新服务")
    assert not app.setup_running and "暂缓" in messages[-1][1]
    click("检查更新")
    dialog=next(x for x in root.winfo_children() if isinstance(x,tk.Toplevel) and x.title()=="检查更新")
    wait_for(root,lambda:any(isinstance(w,ttk.Button) and w.cget("text")=="一键更新" for w in widgets(dialog)))
    buttons={w.cget("text"):w for w in widgets(dialog) if isinstance(w,ttk.Button)}
    buttons["一键更新"].invoke()
    assert any(isinstance(w,ttk.Label) and "暂缓" in w.cget("text") for w in widgets(dialog))
    assert not app.setup_running
    buttons["关闭"].invoke()
    click("使用说明")
    assert messages[-1][0]=="使用说明"


def test_bind_script_from_batch_tab_without_adding_a_time_range(desktop):
    root,app,click,state,messages,calls=desktop
    service=state["service"]
    scanner=service.monitor.scanner
    scanner.add(123,time.time()-30,"python.exe",identity=("fixture",1,"fixture-auth"))
    service.monitor.poll_interval=0
    service.tick()
    app.fields["student"].set("Original")
    app.fields["student_id"].set("A")
    app.start_button.invoke()
    wait_for(root,lambda:app.registered)
    click("批次与归档")
    view=app.solver_usage_window
    wait_for(root,lambda:len(view.controllers)==1 and not view.busy)
    view.assign_button.invoke()
    dialog=view.assignment_window
    assert len(dialog.targets)==len(dialog.choices)==1
    dialog.target.set(next(iter(dialog.targets)))
    dialog.registration.set(next(iter(dialog.choices)))
    dialog.submit_button.invoke()
    wait_for(root,lambda:not view.controllers and not app.awaiting_readback)
    assignments=[b for b in calls if b["action"]=="solver_assign"]
    assert len(assignments)==1 and "started" not in assignments[0] and "ended" not in assignments[0]
    assert not service.ledger.snapshot()["intervals"]


def test_live_migration_button_and_service_switch_during_computation(desktop,monkeypatch):
    root,app,click,state,messages,calls=desktop
    state.update(legacy=True,activated=False)
    monkeypatch.setattr(ui.live_migration,"active_key",lambda:"a"*32 if state["activated"] else None)
    app.pipe=ui.PIPE
    app.refresh()
    root.update()
    assert app.migration_button.winfo_ismapped()
    assert app.migration_button.winfo_width()>70
    launches=[]
    class Handle:
        def Close(self):pass
    monkeypatch.setattr(ui,"elevated",lambda args:launches.append(args) or Handle())
    monkeypatch.setattr(ui,"helper_exit_code",lambda h:0)
    app.migration_button.invoke()
    assert launches==[["--migrate-live"]] and app.setup_running
    assert str(app.start_button.cget("state"))=="disabled"
    app.migration_button.invoke()
    assert len(launches)==1
    state.update(activated=True,legacy=False)
    wait_for(root,lambda:app.solver_mode and not app.setup_running)
    assert app.pipe==ui.live_migration.PIPE
    assert not app.migration_button.winfo_ismapped()
    assert str(app.start_button.cget("state"))=="normal"


def test_legacy_offline_and_bad_month_do_not_lock_or_fake_solver_reports(desktop,tmp_path):
    root,app,click,state,messages,calls=desktop
    state["legacy"]=True
    app.refresh()
    root.update()
    assert not app.solver_mode
    click("批次与归档")
    assert "旧版登记" in messages[-1][1]
    click("周报预览")
    click("导出周报")
    assert "旧口径月报" in messages[-1][1]
    click("月报预览")
    wait_for(root,lambda:app.report_window.image is not None)
    assert not app.awaiting_readback and str(app.start_button.cget("state"))=="normal"
    click("导出月报")
    wait_for(root,lambda:len(list(tmp_path.glob("*.csv")))==2)
    assert not app.awaiting_readback and not any(c["action"].startswith("solver_") for c in calls)
    app.month.set("2099-12")
    click("月报预览")
    assert messages[-1][0]=="月份范围"
    app.month.set("bad-input")
    click("导出月报")
    assert messages[-1][0]=="月份格式"
    state["offline"]=True
    click("ANSYS 门禁")
    assert "无法确认" in messages[-1][1] and not app.connected
    click("导出周报")
    assert not app.connected and app.cards["gate"].get()=="待检查"
    state.update(offline=False,legacy=False)
    click("使用登记")
    wait_for(root,lambda:app.connected and app.solver_mode)
    assert not app.awaiting_readback


def test_retire_boot_button_does_not_migrate_or_restart(desktop, monkeypatch):
    from types import SimpleNamespace
    root, app, click, state, messages, actions = desktop
    app.pipe = ui.live_migration.PIPE
    requested = []
    handle = SimpleNamespace(Close=lambda: requested.append("closed"))
    monkeypatch.setattr(ui, "elevated", lambda args: requested.append(args) or handle)
    monkeypatch.setattr(ui, "helper_exit_code", lambda h: 0)
    monkeypatch.setattr(ui.autostart, "legacy_boot_status", lambda: ("需管理员核验", False))
    def button():
        click("开机自启动")
        return next(w for w in widgets(root) if isinstance(w, ttk.Button)
                    and w.cget("text") == "核验并禁用旧版自启")
    button().invoke()
    assert app.setup_running and app.boot_cleanup
    app.disable_legacy_boot()
    app.poll_setup()
    assert requested == [["--disable-legacy-boot"], "closed"]
    assert not app.setup_running and not app.boot_cleanup and not messages
    monkeypatch.setattr(ui.autostart, "legacy_boot_status", lambda: ("已禁用", True))
    assert button().instate(["disabled"])
