"""Regressions from the December 2026 code review; every test names the behaviour that was wrong before."""
import json
import os
import subprocess

import pytest

from dgb import detect, job as jobmod, logical, monitor, prechecks, rmangen, workflow
from dgb.facts import MAX_APPLIED_SQL, MAX_ARCHIVED_SQL, gather
from dgb.workflow import Ctx, StageError, run_stage
from conftest import state_of


def mkctx(env, **kw):
    c = Ctx(prof=env["prof"], ora=env["ora"], tr=env["tr"], secret=env["pw"], log=env["logs"].append,
            confirm=lambda t, m: True, sleep=lambda s: None)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def patch_state(home, **kv):
    s = state_of(home)
    for k, v in kv.items():
        if isinstance(v, dict) and isinstance(s.get(k), dict):
            s[k].update(v)
        else:
            s[k] = v
    json.dump(s, open(os.path.join(home, "fake_state.json"), "w"))


def add_existing_standby(env):
    """The primary already ships redo to another standby 'stby1' through the broker."""
    patch_state(env["prim"],
                params={"log_archive_config": "DG_CONFIG=(prim,stby1)", "dg_broker_start": "TRUE",
                        "log_archive_dest_2": 'service="STBY1" ASYNC valid_for=(online_logfile,all_roles) db_unique_name="stby1"'},
                broker={"exists": True, "name": "dgconf", "enabled": True, "polls": 5, "protection": "MaxPerformance",
                        "members": [["prim", "Primary database"], ["stby1", "Physical standby database"]]})


def test_second_standby_can_join_an_existing_configuration(env):
    """The spfile copy brought LOG_ARCHIVE_DEST_2 of the primary along; ADD DATABASE then failed with ORA-16698."""
    add_existing_standby(env)
    ctx = mkctx(env)
    for sid in ("primary", "network", "standby", "duplicate", "post", "broker", "verify"):
        run_stage(ctx, sid)
    assert state_of(env["stby"])["params"]["log_archive_dest_2"] == ""
    p = state_of(env["prim"])
    assert [m[0] for m in p["broker"]["members"]] == ["prim", "stby1", "stby"]
    assert p["params"]["log_archive_config"] == "DG_CONFIG=(prim,stby1,stby)"


def test_destinations_of_a_broker_managed_standby_are_left_alone():
    params = {"dg_broker_start": "TRUE", "log_archive_dest_2": "service=x"}
    assert workflow.clear_copied_destinations(params) == []
    params.update({"dg_broker_start": "FALSE", "log_archive_dest_1": "location=/arch/service", "log_archive_dest_state_2": "ENABLE"})
    assert workflow.clear_copied_destinations(params) == ["alter system set log_archive_dest_2='' scope=both;"]


def test_detect_does_not_propose_the_name_of_an_existing_standby(env, fake_servers):
    patch_state(env["prim"], params={"log_archive_config": "DG_CONFIG=(prim,prim2)"})
    det = detect.detect_profile(env["ora"], env["prof"], env["logs"].append)
    assert (env["prof"].standby.oracle_sid, env["prof"].standby.db_unique_name) == ("PRIM3", "prim3")
    assert any("already has other Data Guard members: prim2" in f.text for f in det.findings)


def test_detect_honours_the_sid_typed_by_the_user(env, fake_servers):
    """The message told the user to type the SID and detect again, but the first instance was always taken."""
    other = subprocess.Popen(["bash", "-c", 'exec -a ora_pmon_AAA "%s" 600' % os.path.join(env["prim"], "bin", "oracle")])
    try:
        import time
        time.sleep(0.3)
        for typed, want in (("PRIM", "PRIM"), ("", "AAA")):
            env["prof"].primary.oracle_sid = typed
            detect.detect_profile(env["ora"], env["prof"], env["logs"].append)
            assert env["prof"].primary.oracle_sid == want
    finally:
        other.kill()
        other.wait()


def test_software_only_standby_gets_listener_ora_and_a_running_listener(env):
    path = os.path.join(env["stby"], "network/admin/listener.ora")
    os.remove(path)
    env["prof"].standby.grid_home = ""
    patch_state(env["stby"], lsnr_down=True)
    run_stage(mkctx(env), "network")
    text = open(path).read()
    assert "LISTENER =" in text and "(PORT = %d)" % env["prof"].standby.listener_port in text and "SID_LIST_LISTENER" in text
    assert text.count("(") == text.count(")")
    assert state_of(env["stby"])["lsnr_down"] is False
    run_stage(mkctx(env), "network")
    assert open(path).read() == text                                    # a second run changes nothing


def test_stopped_grid_listener_is_not_started(env):
    patch_state(env["stby"], lsnr_down=True)
    with pytest.raises(StageError, match="srvctl start listener"):
        run_stage(mkctx(env), "network")


def test_failed_open_switches_redo_apply_on_again(env):
    """A failing ALTER DATABASE OPEN left the standby with apply-off."""
    ctx = mkctx(env)
    for sid in ("primary", "network", "standby", "duplicate", "post", "broker"):
        run_stage(ctx, sid)
    patch_state(env["stby"], open_fails=True)
    with pytest.raises(Exception, match="ORA-10458"):
        run_stage(ctx, "adg")
    assert state_of(env["prim"])["broker"]["apply"] == "on"
    patch_state(env["stby"], open_fails=False)
    assert "apply on" in run_stage(ctx, "adg")
    assert "already open" in run_stage(ctx, "adg")


def test_reinstate_understands_the_real_dgmgrl_message(env):
    """The code waited for 'Reinstate succeeded', which DGMGRL never prints, and reported a success as a failure."""
    monitor.reinstate(env["ora"], env["prof"], env["pw"], env["logs"].append)
    assert any("Reinstate finished" in l for l in env["logs"])


def test_monitor_and_logical_work_without_v_managed_standby(env):
    ctx = mkctx(env)
    for sid in ("primary", "network", "standby", "duplicate", "post", "broker"):
        run_stage(ctx, sid)
    patch_state(env["stby"], no_managed_standby=True)
    snap = monitor.take_snapshot(env["ora"], env["prof"], env["pw"])
    assert snap.standby["mrp"].startswith("MRP0 APPLYING_LOG") and not snap.errors
    assert logical._mrp_running(ctx) == 1


def test_snapshot_reports_each_broken_part(env):
    patch_state(env["stby"], instance={"status": "DOWN"})
    snap = monitor.take_snapshot(env["ora"], env["prof"], env["pw"])
    assert snap.primary["role"] == "PRIMARY" and any(e.startswith("standby:") for e in snap.errors)


def test_sequences_are_compared_within_the_current_incarnation():
    for sql in (MAX_ARCHIVED_SQL % "max", MAX_APPLIED_SQL):
        assert "resetlogs_change#=(select resetlogs_change# from v$database)" in sql


def test_preflight_finds_a_blocked_listener_port(env):
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert sum("can connect to the other server's listener" in c.title for c in rep.checks) == 2
    env["prof"].standby.listener_port = 1                                # nothing listens there
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    bad = [c for c in rep.checks if c.level == "FAIL"]
    assert len(bad) == 1 and "Primary: cannot connect" in bad[0].title and "firewall-cmd" in bad[0].detail


def test_fact_queries_use_two_sessions(env):
    env["tr"].scripts.clear()
    gather(env["ora"], env["prof"].primary)
    assert len(env["tr"].scripts) == 2


def test_abort_covers_every_build_method(env, tmp_path, monkeypatch):
    prof = env["prof"]
    assert [n for _h, n in workflow.build_jobs(prof)] == ["dup_stby"]
    prof.build_method, prof.inc_rounds = "backup_restore", 1
    assert [n for _h, n in workflow.build_jobs(prof)] == ["bk_stby", "rs_stby", "ib1_stby", "ir1_stby"]
    prof.build_method = "restore_service"
    S = prof.standby
    run_sh = jobmod.steps_script_text(S, "rs_stby", [jobmod.Step("a", "bash", "sleep 60")])
    jobmod.launch(env["ora"], S, "rs_stby", run_sh, env["pw"], fresh=True)
    assert workflow.abort_jobs(mkctx(env)) == ["rs_stby"]
    assert workflow.abort_jobs(mkctx(env)) == []


def test_only_large_enough_standby_redo_logs_count():
    from dgb.facts import Facts, usable_srls
    redo = {1: (3, 200, 3)}
    assert usable_srls([["1", "3", "50"], ["1", "2", "200"]], redo) == {1: (2, 200)}
    f = Facts(redo=redo, srl=usable_srls([["1", "3", "50"], ["1", "2", "200"]], redo))
    assert rmangen.srl_plan(f) == [(1, 200, 2)]                          # 4 needed, 2 usable
    assert usable_srls([["1", "3", "50"]], redo) == {1: (3, 50)}


def test_convert_pairs_change_the_whole_directory_name_first():
    assert rmangen.suggest_convert(["/u01/orcl_data/ORCL"], "orcl", "orcl3") == [["/u01/orcl_data/ORCL", "/u01/orcl_data/ORCL3"]]
    assert rmangen.suggest_convert(["/u01/oradata/orcl"], "orcl", "orcl3") == [["/u01/oradata/orcl", "/u01/oradata/orcl3"]]


# ----------------------------------------------------------------------------- GUI
@pytest.fixture
def win(env, tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QMessageBox
    from dgb import gui
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(gui, "app_dir", lambda: str(tmp_path))
    monkeypatch.setattr(gui, "QSettings", lambda *a: QSettings(str(tmp_path / "s.ini"), QSettings.IniFormat))
    shown = []
    for name in ("critical", "information", "warning"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: shown.append(a[2]) or QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    w = gui.MainWindow(transport_factory=lambda pw, br: env["tr"])
    w.shown = shown
    w.prof = env["prof"]
    w._load_profile_to_ui()
    w.show()
    yield w
    finish(w)
    w.close()


def finish(w):
    from PySide6.QtTest import QTest
    for _ in range(600):
        QTest.qWait(20)
        if w.task is None:
            return
    pytest.fail("the worker did not finish")


def test_auto_refresh_never_opens_dialogs_and_keeps_fields_usable(win, env):
    win.chk_auto.setChecked(True)
    win._auto_refresh()                                                  # no SYS password: used to pop up every 30 s
    assert win.shown == [] and not win.chk_auto.isChecked() and win.task is None
    win.sys_pw.setText(env["pw"])
    win.chk_auto.setChecked(True)
    win._auto_refresh()
    assert win.task is not None and win.sys_pw.isEnabled() and not win.btn_mon.isEnabled()
    finish(win)
    assert win.shown == [] and win.btn_mon.isEnabled() and "PRIMARY" in win.mon_primary.text()


def test_invalid_profile_is_reported_once(win):
    win.forms["primary"].w["oracle_sid"].setText("bad sid")
    win._role_action("switchover")
    assert len(win.shown) == 1 and "ORACLE_SID" in win.shown[0]


def test_blocked_build_shows_the_preflight_table(win, env):
    patch_state(env["prim"], db={"log_mode": "NOARCHIVELOG"})
    win.sys_pw.setText(env["pw"])
    win._run_all()
    assert all(b.isEnabled() for b in win.nav_buttons.values())         # pages can be read while a task runs
    finish(win)
    assert win.tabs.currentIndex() == 1 and win.pre_table.rowCount() > 5 and "BLOCKED" in win.pre_summary.text()
    assert "Traceback" not in win.log.toPlainText()                     # an expected error is not a crash
