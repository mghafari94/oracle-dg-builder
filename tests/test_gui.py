"""Offscreen GUI tests (Qt platform 'offscreen'), running the real code paths against the fake Oracle homes."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from dgb import gui  # noqa: E402
from conftest import state_of  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setStyleSheet(gui.QSS)
    return app


@pytest.fixture
def win(qapp, env, monkeypatch, tmp_path):
    from PySide6.QtCore import QSettings
    monkeypatch.setattr(gui, "app_dir", lambda: str(tmp_path))
    monkeypatch.setattr(gui, "QSettings", lambda *a: QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat))
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: print("CRITICAL:", a[1:3]))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    w = gui.MainWindow(transport_factory=lambda pw, br: env["tr"])
    w.sleep_fn = lambda s: None
    w.prof = env["prof"]
    w._load_profile_to_ui()
    w.sys_pw.setText(env["pw"])
    w.show()
    yield w
    w.close()


def wait(win, ms=15000):
    t = 0
    while win.task is not None and win.task.isRunning() and t < ms:
        QTest.qWait(50)
        t += 50
    QTest.qWait(100)


def test_profile_roundtrip_through_widgets(win, env):
    win._store_ui_to_profile()
    assert win.prof.primary.oracle_sid == "PRIM" and win.prof.standby.db_unique_name == "stby"
    win.forms["storage"].w["convert_db"].setPlainText("/a = /b\n/c = /d")
    win.forms["dg"].w["transport"].setCurrentText("SYNC")
    win._store_ui_to_profile()
    assert win.prof.convert_db == [["/a", "/b"], ["/c", "/d"]] and win.prof.transport == "SYNC"
    path = os.path.join(str(env["tmp"]), "p.json")
    win._write_profile(path)
    saved = open(path).read()
    assert env["pw"] not in saved and "password" not in saved.lower().replace('"auth": "password"', "")


def test_preflight_and_build_through_gui(win, env):
    win.tabs.setCurrentIndex(1)
    win._run_preflight()
    wait(win)
    assert win.pre_table.rowCount() > 10
    assert "BLOCKED" not in win.pre_summary.text(), win.pre_summary.text()
    assert win.btn_apply.isEnabled()
    win._apply_suggestions()
    assert win.prof.channels == 2 and win.prof.section_size == "32G"
    # run all stages 1..7
    win._run_all()
    wait(win, 60000)
    assert [win.stage_status[s.id] for s in gui.workflow.STAGES if not s.optional] == ["done"] * 7
    win._refresh_monitor()
    wait(win)
    assert win.mon_cfg.text() == "SUCCESS"
    assert "PHYSICAL STANDBY" in win.mon_standby.text()
    assert env["pw"] not in win.log.toPlainText()


def test_preview_dialog_and_failure_marks_stage(win, env, monkeypatch):
    shown = []
    monkeypatch.setattr(gui.TextDialog, "exec", lambda self: shown.append(self) or 0)
    win._preview("duplicate")
    wait(win)
    assert shown
    # stage 4 fails because the standby is not in NOMOUNT
    win._run_one("duplicate")
    wait(win)
    assert win.stage_status["duplicate"] == "failed"


def test_screenshots(win, tmp_path):
    out = os.environ.get("DGB_SHOTS")
    if not out:
        pytest.skip("set DGB_SHOTS=dir to write screenshots")
    os.makedirs(out, exist_ok=True)
    win.resize(1240, 880)
    win._run_preflight()
    wait(win)
    for i, name in enumerate(("profile", "preflight", "build", "monitor")):
        win.tabs.setCurrentIndex(i)
        QTest.qWait(150)
        win.grab().save(os.path.join(out, "%s.png" % name))


# ------------------------------------------------------------------ protection mode and logical standby tabs
def build_standby(env):
    from dgb.workflow import Ctx, run_stage
    ctx = Ctx(prof=env["prof"], ora=env["ora"], tr=env["tr"], secret=env["pw"], log=lambda s: None,
              confirm=lambda t, m: True, sleep=lambda s: None)
    for sid in ("primary", "network", "standby", "duplicate", "post", "broker", "verify"):
        run_stage(ctx, sid)


def test_protection_mode_through_gui(win, env, monkeypatch):
    from PySide6.QtWidgets import QInputDialog
    build_standby(env)
    win._prot_read()
    wait(win)
    assert "MaxPerformance" in win.prot_current.text()
    win.prot_target.setCurrentText("MaxAvailability")
    win._prot_preview()
    wait(win)
    assert "LogXptMode='SYNC'" in win.role_text.toPlainText()
    # a wrong confirmation does nothing
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("nope", True)))
    win._prot_apply()
    wait(win)
    assert "MaxPerformance" in win.prot_current.text()
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("MaxAvailability", True)))
    win._prot_apply()
    wait(win)
    assert "Current mode: MaxAvailability" in win.prot_current.text(), win.role_text.toPlainText()
    assert win.prof.transport == "SYNC"
    win.prot_target.setCurrentText("MaxProtection")
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("MaxProtection", True)))
    win._prot_apply()
    wait(win)
    assert "Current mode: MaxProtection" in win.prot_current.text()
    assert env["pw"] not in win.log.toPlainText()


def test_logical_standby_through_gui(win, env, monkeypatch):
    from PySide6.QtWidgets import QInputDialog
    build_standby(env)
    win.logical_name.setText("STBYL")
    win._logical_check()
    wait(win)
    assert win.lcheck_table.rowCount() >= 8
    assert "no blocking problems" in win.log.toPlainText()
    # convert asks for the standby name first
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("wrong", True)))
    win._lrun("detach")
    wait(win)
    win._lrun("build")
    wait(win)
    asked = []
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: asked.append(1) or ("stby", True)))
    win._lrun("convert")
    wait(win)
    assert asked and win.lstage_state["convert"] in ("failed", "done")
    for sid in ("detach", "build", "convert", "open"):
        win._lrun(sid)
        wait(win)
    assert [win.lstage_state[s] for s in ("detach", "build", "convert", "open")] == ["done"] * 4, win.log.toPlainText()[-1500:]
    assert win.prof.standby_kind == "logical" and "logical" in win.lkind.text()
    win._logical_status()
    wait(win)
    assert "LOGICAL STANDBY" in win.lstatus_text.toPlainText() and "APPLYING" in win.lstatus_text.toPlainText()
    # the broker based tabs refuse a logical standby
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: shown.append(a[2]) or QMessageBox.Ok)
    win._refresh_monitor()
    win._prot_read()
    assert len(shown) == 2 and all("logical standby" in x for x in shown)
    win._logical_apply(False)
    wait(win)
    win._logical_status()
    wait(win)
    assert "not running" in win.lstatus_text.toPlainText()


def test_screenshots_new_tabs(win, env):
    out = os.environ.get("DGB_SHOTS")
    if not out:
        pytest.skip("set DGB_SHOTS=dir to write screenshots")
    os.makedirs(out, exist_ok=True)
    build_standby(env)
    win.resize(1240, 900)
    win.prot_target.setCurrentText("MaxProtection")
    win._prot_preview()
    wait(win)
    win.tabs.setCurrentIndex(4)
    QTest.qWait(200)
    win.grab().save(os.path.join(out, "role_protection.png"))
    win.logical_name.setText("STBYL")
    win._logical_check()
    wait(win)
    win.tabs.setCurrentIndex(5)
    QTest.qWait(200)
    win.grab().save(os.path.join(out, "logical.png"))


def test_source_standby_widgets_and_detached_build(win, env_src, monkeypatch, tmp_path):
    monkeypatch.setenv("DGB_JOB_BASE", str(tmp_path / "jobs"))
    win._load_profile_to_ui()
    assert win.forms["duplicate"].w["source_kind"].currentText() == "standby"
    assert win.forms["source"].w["db_unique_name"].text() == "srcdb"
    win.forms["duplicate"].w["net_mbps"].setValue(250)
    p = win._store_ui_to_profile()
    assert p.net_mbps == 250 and p.source.oracle_sid == "SRC" and p.use_source
    win._run_preflight()
    wait(win, 120000)
    titles = [win.pre_table.item(r, 1).text() for r in range(win.pre_table.rowCount())]
    assert any("Source is a physical standby" in t for t in titles), titles
    assert any("Plan: Estimated copy time" in t for t in titles)
    for sid in ("primary", "network", "standby", "duplicate"):
        win._run_one(sid)
        wait(win, 60000)
        assert win.stage_status[sid] == "done", (sid, win.stage_status)
    assert state_of(env_src["stby"])["db"]["role"] == "PHYSICAL STANDBY"


def test_wheel_does_not_change_unfocused_port_or_combo(win):
    """Scrolling the profile page over a port box must not change it (it once turned 1521 into 1517)."""
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication, QSpinBox

    box = win.forms["primary"].w["listener_port"]
    assert isinstance(box, QSpinBox) and box.focusPolicy() == Qt.StrongFocus
    box.setValue(1521)
    box.clearFocus()
    ev = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, -120), Qt.NoButton, Qt.NoModifier,
                     Qt.NoScrollPhase, False)
    QApplication.sendEvent(box, ev)
    assert box.value() == 1521 and not ev.isAccepted()


def test_quick_start_detect_button_exists_and_validates(win, monkeypatch):
    shown = []
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append(a[2]))
    win.qs_primary.setText("")
    win.btn_detect.click()
    assert shown and "primary server" in shown[0].lower()


def test_explicit_theme_sets_the_qt_colour_scheme(win):
    """A dark app on a light Windows must tell Qt, so native controls are drawn dark too."""
    from PySide6.QtCore import Qt
    hints = win.theme.app.styleHints()
    if not hasattr(hints, "setColorScheme"):
        pytest.skip("Qt older than 6.8")
    win.theme.set_preference("dark")
    assert win.theme.mode == "dark"
    if hints.colorScheme() == Qt.ColorScheme.Unknown:
        pytest.skip("this Qt platform plugin (offscreen) ignores setColorScheme; Windows honours it")
    assert hints.colorScheme() == Qt.ColorScheme.Dark
    win.theme.set_preference("light")
    assert hints.colorScheme() == Qt.ColorScheme.Light and win.theme.mode == "light"
    win.theme.set_preference("system")


def test_every_input_has_a_tooltip(win):
    """Text boxes, spin boxes, drop-downs and check boxes all explain themselves (placeholders get cut off)."""
    from PySide6.QtWidgets import QCheckBox, QComboBox, QLineEdit, QPlainTextEdit, QSpinBox
    missing = []
    for cls in (QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QCheckBox):
        for w in win.findChildren(cls):
            if cls is QPlainTextEdit and w.isReadOnly():
                continue
            if w.objectName().startswith("qt_"):
                continue          # the internal line edit of a spin box / combo
            if not w.toolTip():
                missing.append((cls.__name__, w.objectName(), getattr(w, "placeholderText", lambda: "")()))
    assert not missing, missing
    assert "1521" in win.forms["primary"].w["listener_port"].toolTip()
    assert win.sys_pw.toolTip() and win.pri_pw.toolTip() and win.qs_pw.toolTip()
