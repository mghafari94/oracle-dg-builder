"""Progress of the detached RMAN job, and coming back to it after DG Builder was closed."""
import json
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from dgb import job as jobmod, methods, progress, workflow
from dgb.job import JobState
from dgb.transport import Cancelled, LocalTransport
from dgb.workflow import Ctx, StageError, run_stage
from conftest import state_of

GiB = 1024 ** 3


def patch_state(home, **kv):
    s = state_of(home)
    s.update(kv)
    path = os.path.join(home, "fake_state.json")
    with open(path + ".t", "w") as f:
        json.dump(s, f)
    os.replace(path + ".t", path)


def mkctx(env, **kw):
    c = Ctx(prof=env["prof"], ora=env["ora"], tr=env["tr"], secret=env["pw"], log=env["logs"].append,
            confirm=lambda t, m: False, sleep=lambda s: time.sleep(0.05))
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class Meter(progress.Meter):
    def __init__(self, copied):
        super().__init__(None, "job", [], 8192)
        self.copied = copied

    def _running_bytes(self, age):
        return self.copied


def test_percent_and_time_left():
    p = Meter(25 * GiB).measure(JobState("running", plan=[("copy", 100 * GiB)], age=600))
    assert (p.percent, p.done, p.seconds_left) == (25, 25 * GiB, 1800)
    assert "25%" in p.text() and "25.0 GB of 100.0 GB" in p.text() and "30m left" in p.text()


def test_finished_steps_count_and_100_is_never_guessed():
    plan = [("cf", 0), ("b001", 60 * GiB), ("b002", 40 * GiB), ("redo", 0)]
    p = Meter(10 * GiB).measure(JobState("running", plan=plan, steps=["cf", "b001"], age=100))
    assert p.percent == 70 and "step 3 of 4 (b002)" in p.phase
    assert Meter(10 ** 15).measure(JobState("running", plan=plan, steps=["cf"], age=100)).percent == 60      # capped at the step
    assert Meter(0).measure(JobState("running", plan=plan, steps=["cf", "b001", "b002"], age=1)).percent == 99
    p = Meter(0).measure(JobState("running", plan=[("copy", 5)], recovering=True))
    assert p.percent == 99 and "archived redo" in p.phase


def test_percent_never_runs_backwards_and_old_jobs_have_none():
    m = Meter(50)
    st = JobState("running", plan=[("copy", 100)], age=5)
    assert m.measure(st).percent == 50
    m.copied = 0                                         # the auxiliary instance restarts: the view is empty for a moment
    assert m.measure(st).percent == 50
    assert Meter(5).measure(JobState("running")).percent == -1


def test_step_sizes_come_from_the_datafiles(env):
    files = [methods.DataFile(i, "+DATA/f%d" % i, i * GiB) for i in range(1, 11)]
    env["prof"].restore_batch = 4
    steps = methods.restore_service_steps(env["prof"], files)
    assert sum(s.bytes for s in steps) == 55 * GiB and [s.bytes for s in steps if s.id == "b001"] == [34 * GiB]
    assert methods.primary_backup_steps(env["prof"], files)[0].bytes == 55 * GiB


def test_progress_is_reported_while_the_copy_runs(env):
    seen, jobs = [], []
    ctx = mkctx(env, on_progress=seen.append, on_job=lambda *a: jobs.append(a))
    for sid in ("primary", "network", "standby"):
        run_stage(ctx, sid)
    total = 102 * GiB                                    # the two fake datafiles
    patch_state(env["prim"], rman_sleep=2)
    patch_state(env["stby"], longops_blocks=total // 2 // 8192)
    run_stage(ctx, "duplicate")
    assert seen[0].percent == 50 and seen[0].total == total and seen[-1].percent == 100
    assert [j[2] for j in jobs] == ["running", "copied"] and jobs[0][1] == "dup_stby"


def test_reconnect_never_starts_a_copy(env):
    ctx = mkctx(env, attach_only=True)
    with pytest.raises(StageError, match="no build job was found"):
        workflow.require_job(ctx)
    for sid in ("primary", "network", "standby"):
        run_stage(ctx, sid)
    with pytest.raises(StageError, match="to reconnect to"):
        run_stage(ctx, "duplicate")
    assert jobmod.poll(env["ora"], env["prof"].primary, "dup_stby", 0).state == "none"


def test_finished_step_job_is_not_run_again(env):
    env["prof"].build_method = "restore_service"
    ctx = mkctx(env)
    for sid in ("primary", "network", "standby", "duplicate"):
        run_stage(ctx, sid)
    n = state_of(env["stby"])["restore_cmds"]
    ctx = mkctx(env, attach_only=True, confirm=lambda t, m: pytest.fail("asked: " + t))
    workflow.require_job(ctx)
    assert "finished" in run_stage(ctx, "duplicate")
    assert state_of(env["stby"])["restore_cmds"] == n


def test_cancel_ends_a_wait_at_once():
    import threading
    tr = LocalTransport()
    threading.Timer(0.2, tr.cancel).start()
    t0 = time.monotonic()
    with pytest.raises(Cancelled):
        tr.sleep(30)
    assert time.monotonic() - t0 < 2


# ----------------------------------------------------------------------------- close DG Builder and open it again
@pytest.fixture
def open_app(env, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QMessageBox
    from dgb import gui
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(gui, "app_dir", lambda: str(tmp_path))
    monkeypatch.setattr(gui, "QSettings", lambda *a: QSettings(str(tmp_path / "s.ini"), QSettings.IniFormat))
    shown, asked, windows = [], [], []
    for name in ("critical", "information", "warning"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: shown.append(a[2]) or QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a[2]) or QMessageBox.Yes)

    def start():
        env["tr"].reset_cancel()
        w = gui.MainWindow(transport_factory=lambda pw, br: env["tr"])
        w.shown, w.asked = shown, asked
        w.show()
        windows.append(w)
        return w
    yield start
    for w in windows:
        w.close()


def until(condition, seconds=30):
    from PySide6.QtTest import QTest
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QTest.qWait(20)
        if condition():
            return
    pytest.fail("timeout")


def test_close_during_the_copy_and_finish_after_reopening(env, open_app, tmp_path):
    for sid in ("primary", "network", "standby"):
        run_stage(mkctx(env), sid)
    patch_state(env["prim"], rman_sleep=5)
    patch_state(env["stby"], longops_blocks=102 * GiB // 4 // 8192)

    first = open_app()
    first.prof = env["prof"]
    first._load_profile_to_ui()
    first.sys_pw.setText(env["pw"])
    first._run_one("duplicate")
    until(lambda: first.job_bar.value() == 25)
    assert first.windowTitle().startswith("25%") and first.tile_status["build"].text() == "25%"
    t0 = time.monotonic()
    first.close()                                        # answers Yes; the 5 s wait between two polls is cut short
    until(lambda: not first.isVisible(), 4)
    assert time.monotonic() - t0 < 4 and "keeps running on the server" in first.asked[-1]
    assert state_of(env["stby"])["db"]["role"] != "PHYSICAL STANDBY"         # RMAN is still busy
    assert env["pw"] not in (tmp_path / "s.ini").read_text()

    second = open_app()                                  # a new start: no profile, no passwords
    assert second.job_panel.isVisible() and "dup_stby" in second.job_text.text()
    second._reconnect()
    assert "never saved" in second.shown[-1] and second.task is None
    assert second.prof.standby.db_unique_name == "stby"                      # the profile of that build is back
    for e in (second.sys_pw, second.pri_pw, second.stb_pw):
        e.setText(env["pw"])
    second.sleep_fn = lambda s: time.sleep(0.05)
    second._reconnect()
    until(lambda: second.task is None, 60)
    assert "build is finished" in second.shown[-1], second.log.toPlainText()[-1500:]
    assert [second.stage_status[s] for s in ("duplicate", "post", "broker", "verify")] == ["done"] * 4
    assert not second.job_panel.isVisible() and not second._remembered_job()
    assert len(list((tmp_path / "jobs" / "dup_stby").glob("log.*"))) == 0    # one single RMAN run


def test_dismiss_forgets_the_reminder_only(env, open_app):
    w = open_app()
    w.prof = env["prof"]
    w._on_job("h", "dup_stby", "running")
    w._forget_job()
    assert not w.job_panel.isVisible() and not open_app().job_panel.isVisible()
