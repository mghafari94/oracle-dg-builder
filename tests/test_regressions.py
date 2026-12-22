"""Portable regression checks; no database, SSH server or production values."""
import json
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from dgb import job, methods, util
from dgb.models import HostCfg, Profile, validate
from dgb.remote import Ora, OraError
from dgb.transport import RunResult


@pytest.mark.parametrize("raw", [[], None, {"primary": []}, {"channels": "4"},
                                {"create_srl": "false"}, {"primary": {"ssh_port": True}},
                                {"convert_db": [["/a"]]}, {"convert_db": [[None, "/b"]]},
                                {"version": 2}, {"channels": 65}, {"layout": "unknown"}])
def test_bad_json_rejected_before_widget_coercion(raw):
    with pytest.raises(ValueError):
        Profile.from_json(json.dumps(raw))


def test_invalid_programmatic_type_is_validation_error():
    p = Profile(channels=None)
    assert any("channels" in e for e in validate(p))


@pytest.mark.parametrize("regex,value", [(util.DBUNIQ_RE, "db\n"), (util.HOST_RE, "host\n"),
                                        (util.USER_RE, "oracle\n"), (util.FS_PATH_RE, "/home\n")])
def test_whitelists_reject_trailing_newline(regex, value):
    assert not regex.match(value)


def test_overlapping_secrets_mask_longest_first():
    assert util.mask("abcdef abc", ["abc", "abcdef"]) == "****** ******"


@pytest.mark.parametrize("value", ["0G", "1\nG", "1G\n", "9" * 400])
def test_invalid_size_literals(value):
    with pytest.raises(ValueError):
        util.parse_size(value)


def test_broker_nonzero_exit_is_not_success():
    from dgb.remote import Out
    from dgb.workflow import _check_dgmgrl, StageError
    with pytest.raises(StageError):
        _check_dgmgrl(Out("command not found", 127), "test")


def test_ssh_channel_closed_and_network_error_normalized():
    from types import SimpleNamespace
    from dgb.transport import SshTransport, Transport, TransportError
    class Channel:
        closed = False
        def settimeout(self, value): pass
        def set_combine_stderr(self, value): pass
        def exec_command(self, command): raise EOFError("lost")
        def close(self): self.closed = True
    channel = Channel()
    client = SimpleNamespace(get_transport=lambda: SimpleNamespace(open_session=lambda **kw: channel), close=lambda: None)
    tr = SshTransport.__new__(SshTransport)
    Transport.__init__(tr)
    tr._pm = SimpleNamespace(SSHException=type("SSHException", (Exception,), {}))
    tr._clients = {}
    tr._client = lambda h: client
    with pytest.raises(TransportError, match="lost"):
        tr._exec(HostCfg(), "true")
    assert channel.closed


def test_cancel_releases_worker_confirmation():
    pytest.importorskip("PySide6")
    from dgb.gui import Bridge
    bridge = Bridge()
    result = []
    thread = threading.Thread(target=lambda: result.append(bridge.confirm("test", "test")))
    thread.start()
    bridge.cancelled.set()
    thread.join(1)
    assert not thread.is_alive()
    assert result == [False]


def test_wallet_permissions_are_restricted_before_write():
    from dgb.transport import SshTransport
    tr = SshTransport.__new__(SshTransport)
    commands = []
    tr._exec = lambda h, cmd, **kw: (commands.append(cmd) or (0, b""))
    tr.write_file(HostCfg(), "/wallet/cwallet.sso", b"test", "600")
    assert commands[0].index("umask 077") < commands[0].index("cat >")
    assert commands[0].index("chmod 600") < commands[0].index("cat >")
    tr.write_file(HostCfg(), "/network/tnsnames.ora", b"test")
    assert "umask 022" in commands[1]


def test_long_job_names_are_supported_and_distinct():
    p = Profile(standby=HostCfg(db_unique_name="s" * 30))
    assert job._check_name("dup_" + p.standby.db_unique_name)
    first = methods.jn("ib10_", p)
    p.standby.db_unique_name = "s" * 29 + "t"
    assert first != methods.jn("ib10_", p)


def test_oracle_layer_masks_stream_and_result_and_rejects_bad_secret():
    logs = []
    class Transport:
        def run(self, h, text, secret=None, timeout=None, on_line=None):
            if on_line:
                on_line("echo " + secret)
            return RunResult(1, "echo " + secret)
    ora = Ora(Transport(), logs.append)
    assert ora.script(HostCfg(), "", secret="example", stream=True).raw == "echo ******"
    assert logs == ["echo ******"]
    with pytest.raises(OraError):
        ora.script(HostCfg(), "", secret="bad\nvalue")


@pytest.fixture
def window(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtWidgets import QApplication, QMessageBox
    from dgb import gui
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    if os.name == "nt":
        QFontDatabase.addApplicationFont(os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts", "segoeui.ttf"))
    app.setFont(QFont(gui.pick_font(), 10))
    monkeypatch.setattr(gui, "app_dir", lambda: str(tmp_path))
    monkeypatch.setattr(gui, "QSettings", lambda *a: QSettings(str(tmp_path / "settings.ini"), QSettings.IniFormat))
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.No)
    w = gui.MainWindow(transport_factory=lambda *a: None)
    w.show()
    yield w
    if w.task is not None:
        w.task.wait(5000)
        app.processEvents()
    w.close()
    w.theme.deleteLater()
    w.deleteLater()
    app.processEvents()


def wait_task(w):
    from PySide6.QtTest import QTest
    for _ in range(200):
        QTest.qWait(10)
        if w.task is None:
            return
    pytest.fail("Worker did not finish")


def contrast(a, b):
    def lum(c):
        channels = [v / 255 for v in (c.red(), c.green(), c.blue())]
        values = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
        return sum(x * y for x, y in zip(values, [.2126, .7152, .0722]))
    x, y = sorted([lum(a), lum(b)])
    return (y + .05) / (x + .05)


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_theme_palette_and_all_tabs_render(window, mode, tmp_path):
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from dgb.theme import COLORS
    window.theme_choice.setCurrentText(mode.title())
    for role, base in [(QPalette.Text, QPalette.Base), (QPalette.WindowText, QPalette.Window),
                       (QPalette.ButtonText, QPalette.Button), (QPalette.ToolTipText, QPalette.ToolTipBase)]:
        p = QApplication.palette()
        assert contrast(p.color(role), p.color(base)) >= 4.5
    assert window.sys_pw.palette().color(QPalette.Base).name().upper() == COLORS[mode]["card"]
    destination = os.environ.get("DGB_SHOTS", str(tmp_path))
    os.makedirs(destination, exist_ok=True)
    for i in range(window.tabs.count()):
        window.tabs.setCurrentIndex(i)
        QTest.qWait(30)
        assert window.grab().save(os.path.join(destination, "%s-tab-%d.png" % (mode, i)))


def test_worker_lifecycle_locks_edits_and_masks_errors(window):
    from PySide6.QtWidgets import QApplication
    entered, finish = threading.Event(), threading.Event()
    failures = []
    window.sys_pw.setText("example-secret")
    def work():
        entered.set()
        finish.wait(2)
        window._log("example-secret in worker")
        raise RuntimeError("example-secret failure")
    window._start(work, lambda _: None, failures.append)
    assert entered.wait(1)
    assert not window.sys_pw.isEnabled()
    assert not window.stage_buttons["duplicate"][0].isEnabled()
    assert not window.forms["primary"].w["host"].isEnabled()
    window.close()
    assert window.isVisible()
    finish.set()
    wait_task(window)
    QApplication.processEvents()
    assert window.sys_pw.isEnabled()
    assert failures == ["****** failure"]
    assert "example-secret" not in window.log.toPlainText()
    assert "example-secret" not in open(window.logfile).read()


def test_chained_worker_starts_after_thread_finishes(window):
    result = []
    window._start(lambda: 1, lambda _: window._start(lambda: 2, result.append))
    wait_task(window)
    assert result == [2]


def test_system_theme_notification_and_saved_override(window, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    scheme = [Qt.ColorScheme.Dark]
    monkeypatch.setattr(window.theme.app, "styleHints", lambda: SimpleNamespace(colorScheme=lambda: scheme[0]))
    window.theme.set_preference("system")
    assert window.theme.mode == "dark"
    scheme[0] = Qt.ColorScheme.Light
    window.theme._system_changed(scheme[0])
    QTest.qWait(20)
    assert window.theme.mode == "light"
    window.theme.set_preference("dark")
    window.theme._system_changed(scheme[0])
    QTest.qWait(20)
    assert window.theme.mode == "dark"
    assert window.settings.value("theme") == "dark"


def test_failed_atomic_save_preserves_previous_file(window, tmp_path, monkeypatch):
    from dgb import gui
    path = tmp_path / "profile.json"
    path.write_text("previous")
    def fail(*a):
        raise PermissionError("read-only destination")
    monkeypatch.setattr(gui.os, "replace", fail)
    window._write_profile(str(path))
    assert path.read_text() == "previous"
    assert not list(tmp_path.glob(".dgb-*.tmp"))


def test_failed_preflight_prevents_all_build_mutations(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from dgb import gui
    from dgb.prechecks import Report, Check
    monkeypatch.setattr(window, "_need_valid", lambda: True)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    ctx = gui.workflow.Ctx(Profile(), None, None, secret="example")
    monkeypatch.setattr(window, "_make_ctx", lambda: ctx)
    monkeypatch.setattr(gui.prechecks, "run_prechecks", lambda *a: Report(checks=[Check("FAIL", "blocked")]))
    calls = []
    monkeypatch.setattr(gui.workflow, "run_stage", lambda *a: calls.append(a))
    window._run_all()
    wait_task(window)
    assert calls == []
    assert "Pre-flight blocked" in window.log.toPlainText()


def test_ico_has_every_size_and_is_valid(tmp_path):
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from dgb import make_ico
    out = tmp_path / "x.ico"
    assert make_ico.main(str(out)) == 0
    data = out.read_bytes()
    import struct
    reserved, kind, count = struct.unpack("<HHH", data[:6])
    assert (reserved, kind, count) == (0, 1, len(make_ico.SIZES))
    for i in range(count):
        w, h, _c, _r, _planes, bpp, size, off = struct.unpack("<BBBBHHII", data[6 + 16 * i:22 + 16 * i])
        assert bpp == 32 and data[off:off + 8] == b"\x89PNG\r\n\x1a\n" and off + size <= len(data)
