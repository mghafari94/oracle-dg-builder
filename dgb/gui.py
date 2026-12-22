"""PySide6 desktop application (Windows).  Colours and styles live in theme.py."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
import tempfile
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QObject, QRectF, QSettings, QSize, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QKeySequence, QPainter, QPixmap, QBrush, QShortcut
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
                               QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
                               QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox,
                               QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QToolButton, QVBoxLayout, QWidget)

from . import __version__, detect, icons, logical, monitor, prechecks, protection, util, workflow
from .models import Profile, validate
from .forms import ADVANCED, FIELD_TIPS, HOST_FIELDS, PROFILE_FIELDS, FormBlock, NoWheelComboBox
from .job import JobError
from .remote import Ora, OraError
from .progress import Progress
from .theme import COLORS, ThemeController, stylesheet
from .transport import Cancelled, SshTransport, Transport, TransportError

# Errors that already explain themselves; anything else is a defect and gets its traceback in the log.
EXPECTED_ERRORS = (workflow.StageError, JobError, OraError, TransportError)
LEVEL_COLORS = {"OK": "#2E7D32", "INFO": "#5F6B73", "WARN": "#B26A00", "FAIL": "#B3261E"}

QSS = stylesheet("light")
NAV_ICONS = {"Home": "home", "1  Profile": "profile", "2  Pre-flight": "preflight", "3  Build standby": "build",
             "4  Monitor": "monitor", "5  Role / protection": "role", "6  Logical standby": "logical"}
STATE_GLYPH = {"pending": "\u25CB  ", "running": "\u25B6  ", "done": "\u2713  ", "failed": "\u2717  "}


def app_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "DGBuilder" if os.environ.get("APPDATA") else ".dgbuilder")
    os.makedirs(d, exist_ok=True)
    return d


def pick_font() -> str:
    have = set(QFontDatabase.families())
    for name in ("Segoe UI Variable Text", "Segoe UI", "Inter", "Noto Sans", "Open Sans", "DejaVu Sans"):
        if name in have:
            return name
    return QApplication.font().family()


ICON_BLUE = "#4355B9"     # same blue as the DG logo in the header
ICON_LIGHT = "#8F9CEB"    # the "copy" block; lighter than the primary so the pair reads at 16 px


def icon_pixmap(size: int = 64) -> QPixmap:
    """Two big overlapping blocks that fill the whole icon: the dark one is the primary, the light one its copy.
    No font and no thin lines, so it stays clear at 16 px on light and dark backgrounds."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    blk = size * 0.66
    r = size * 0.17
    gap = max(1.0, size * 0.07)
    back = QRectF(size - blk - size * 0.01, size * 0.01, blk, blk)
    front = QRectF(size * 0.01, size - blk - size * 0.01, blk, blk)
    p.setBrush(QBrush(QColor(ICON_LIGHT)))
    p.drawRoundedRect(back, r, r)
    p.setCompositionMode(QPainter.CompositionMode_Clear)       # cut a clean gap around the front block
    p.drawRoundedRect(front.adjusted(-gap, -gap, gap, gap), r + gap, r + gap)
    p.setCompositionMode(QPainter.CompositionMode_SourceOver)
    p.setBrush(QBrush(QColor(ICON_BLUE)))
    p.drawRoundedRect(front, r, r)
    p.end()
    return pm


def make_icon() -> QIcon:
    ic = QIcon()
    for sz in (16, 24, 32, 48, 64, 128, 256):
        ic.addPixmap(icon_pixmap(sz))
    return ic


# ----------------------------------------------------------------------------- threading helpers
class Bridge(QObject):
    log = Signal(str)
    ask = Signal(str, str, object)
    hostkey = Signal(str, str, object)
    state = Signal(str, str)
    progress = Signal(object)
    job = Signal(str, str, str)

    def __init__(self):
        super().__init__()
        self.cancelled = threading.Event()

    def _wait(self, sig, a, b) -> bool:
        holder = {"ev": threading.Event(), "ans": False}
        sig.emit(a, b, holder)
        while not holder["ev"].wait(0.1):
            if self.cancelled.is_set():
                return False
        return bool(holder["ans"])

    def confirm(self, title: str, message: str) -> bool:
        return self._wait(self.ask, title, message)

    def confirm_hostkey(self, host: str, fingerprint: str) -> bool:
        return self._wait(self.hostkey, host, fingerprint)


class Task(QThread):
    """Runs one function outside the GUI thread; ``result`` or ``error`` is set when the thread has finished."""

    def __init__(self, fn: Callable[[], object], log: Callable[[str], None]):
        super().__init__()
        self.fn, self._log = fn, log
        self.result = None
        self.error = None

    def run(self) -> None:
        try:
            self.result = self.fn()
        except Cancelled:
            self.error = ("Cancelled locally. Commands already started may still be running on the server. "
                          "Detached RMAN jobs continue; run stage 4 to re-attach or use Abort build job.")
        except Exception as e:  # noqa: BLE001 - reported by _task_finished
            if not isinstance(e, EXPECTED_ERRORS):
                self._log(traceback.format_exc())
            self.error = str(e) or type(e).__name__


class TextDialog(QDialog):
    def __init__(self, parent, title: str, text: str):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(820, 560)
        lay = QVBoxLayout(self)
        ed = QPlainTextEdit(text)
        ed.setReadOnly(True)
        ed.setObjectName("log")
        ed.setFont(QFont("Consolas", 10))
        lay.addWidget(ed)
        row = QHBoxLayout()
        cp = QPushButton("Copy")
        cp.clicked.connect(lambda: QApplication.clipboard().setText(text))
        ok = QPushButton("Close")
        ok.setObjectName("primary")
        ok.clicked.connect(self.accept)
        row.addStretch(1)
        row.addWidget(cp)
        row.addWidget(ok)
        lay.addLayout(row)


# ----------------------------------------------------------------------------- main window
class MainWindow(QMainWindow):
    def __init__(self, transport_factory: Optional[Callable[[Dict, "Bridge"], Transport]] = None):
        super().__init__()
        self._set_title()
        self.setWindowIcon(make_icon())
        self.resize(1240, 880)
        self.setMinimumSize(1000, 700)
        self.prof = Profile()
        self.report: Optional[prechecks.Report] = None
        self.task: Optional[Task] = None
        self.transport: Optional[Transport] = None
        self.stage_status: Dict[str, str] = {}
        self.lstage_state: Dict[str, str] = {}
        self.settings = QSettings("DGBuilder", "DGBuilder")
        self.bridge = Bridge()
        self.bridge.log.connect(self._append_log)
        self.bridge.ask.connect(self._on_ask)
        self.bridge.hostkey.connect(self._on_hostkey)
        self.bridge.state.connect(self._set_stage_state)
        self.bridge.progress.connect(self._show_progress)
        self.bridge.job.connect(self._on_job)
        self._transport_factory = transport_factory or self._ssh_factory
        self.sleep_fn: Optional[Callable[[float], None]] = None        # None = the transport's cancellable wait
        self._close_when_done = False
        self.logfile = os.path.join(app_dir(), "dgbuilder-%s.log" % time.strftime("%Y%m%d"))
        self._log_stream = None
        self._task_secrets = ()
        self.theme = ThemeController(QApplication.instance(), self.settings)
        self._build_ui()
        self.theme.changed.connect(self._recolor_stages)
        self.theme.changed.connect(self._recolor_tiles)
        self.theme.changed.connect(self._recolor_nav)
        self.prof_path = self.settings.value("last_profile", "") or ""
        if self.prof_path and os.path.exists(self.prof_path):
            self._open_profile(self.prof_path, quiet=True)
        else:
            self._load_profile_to_ui()
        self._show_remembered_job()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._auto_refresh)

    # ---- UI construction ------------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QFrame()
        header.setObjectName("header")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(18, 10, 18, 10)
        hl.setSpacing(12)
        logo = QLabel()
        logo.setPixmap(icon_pixmap(88))
        logo.setScaledContents(True)
        logo.setFixedSize(44, 44)
        logo.setAccessibleName("DG Builder logo")
        hl.addWidget(logo)
        t = QLabel("DG Builder")
        t.setObjectName("title")
        s = QLabel("Oracle Data Guard standby builder")
        s.setObjectName("subtitle")
        v = QVBoxLayout()
        v.setSpacing(0)
        v.addWidget(t)
        v.addWidget(s)
        hl.addLayout(v)
        hl.addStretch(1)
        self.theme_choice = NoWheelComboBox()
        self.theme_choice.addItems(["System", "Light", "Dark"])
        self.theme_choice.setCurrentText(self.theme.preference.title())
        self.theme_choice.setAccessibleName("Appearance")
        self.theme_choice.setToolTip("Follow the system appearance (System) or force Light or Dark.")
        self.theme_choice.currentTextChanged.connect(lambda value: self.theme.set_preference(value.lower()))
        hl.addWidget(self.theme_choice)
        self.native_check = QCheckBox("System controls")
        self.native_check.setToolTip("Use this computer's own control style (Windows 11, Windows 10 or macOS). Turn off for the built-in Fluent style.")
        self.native_check.setChecked(self.theme.native)
        self.native_check.toggled.connect(self.theme.set_native)
        self.theme.changed.connect(lambda _m: self.native_check.setVisible(self.theme.native_available()))
        self.native_check.setVisible(self.theme.native_available())
        hl.addWidget(self.native_check)
        root.addWidget(header)

        shell = QWidget()
        sh = QHBoxLayout(shell)
        sh.setContentsMargins(0, 0, 0, 0)
        sh.setSpacing(0)
        root.addWidget(shell, 1)
        self.rail = QFrame()
        self.rail.setObjectName("rail")
        self.rail.setFixedWidth(210)
        self.rail_layout = QVBoxLayout(self.rail)
        self.rail_layout.setContentsMargins(10, 12, 10, 12)
        self.rail_layout.setSpacing(4)
        sh.addWidget(self.rail)
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(14, 12, 14, 8)
        sh.addWidget(body, 1)

        creds = QFrame()
        creds.setObjectName("creds")
        cv = QVBoxLayout(creds)
        cv.setContentsMargins(12, 8, 12, 8)
        cv.setSpacing(6)
        top = QHBoxLayout()
        self.sys_pw = self._pw_edit("SYS password")
        self.sys_pw.setToolTip("Password of the SYS user, used for SYSDBA connections (duplicate, broker, role changes). Never saved to disk.")
        self.pri_pw = self._pw_edit("Primary SSH password / key passphrase")
        self.stb_pw = self._pw_edit("Standby SSH password / key passphrase")
        self.src_pw = self._pw_edit("Source standby SSH password (only if the build source is a standby)")
        self.pri_pw.setToolTip("SSH password of the primary server, or the passphrase of its key file. Never saved.")
        self.stb_pw.setToolTip("SSH password of the standby server, or the passphrase of its key file. Never saved.")
        self.src_pw.setToolTip("SSH password of the source standby. Only needed when Build source is a standby. Never saved.")
        lab = QLabel("SYS password")
        top.addWidget(lab)
        top.addWidget(self.sys_pw, 1)
        self.ssh_toggle = QToolButton()
        self.ssh_toggle.setObjectName("disclosure")
        self.ssh_toggle.setCheckable(True)
        self.ssh_toggle.setCursor(Qt.PointingHandCursor)
        self.ssh_toggle.setToolTip("Show or hide the SSH passwords. Detect everything fills them from the Quick start password.")
        top.addWidget(self.ssh_toggle)
        cv.addLayout(top)
        self.ssh_row = QWidget()
        sr = QHBoxLayout(self.ssh_row)
        sr.setContentsMargins(0, 0, 0, 0)
        for label, e in (("Primary SSH", self.pri_pw), ("Standby SSH", self.stb_pw), ("Source SSH", self.src_pw)):
            sr.addWidget(QLabel(label))
            sr.addWidget(e, 1)
        cv.addWidget(self.ssh_row)
        self.ssh_row.setVisible(False)

        def _ssh_toggled(on: bool) -> None:
            self.ssh_row.setVisible(on)
            self.ssh_toggle.setText("SSH passwords \u25BE" if on else "SSH passwords \u25B8")
        self.ssh_toggle.toggled.connect(_ssh_toggled)
        _ssh_toggled(False)
        bl.addWidget(creds)
        bl.addWidget(self._build_job_panel())

        split = QSplitter(Qt.Vertical)
        bl.addWidget(split, 1)
        self.tabs = QTabWidget()
        self.tabs.tabBar().hide()
        split.addWidget(self.tabs)
        self.log = QPlainTextEdit()
        self.log.setObjectName("log")
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Consolas", 10))
        self.log.setMaximumBlockCount(20000)
        self.log.setAccessibleName("Activity log")
        self.log_panel = QWidget()
        lp = QVBoxLayout(self.log_panel)
        lp.setContentsMargins(0, 0, 0, 0)
        lp.setSpacing(4)
        lh = QHBoxLayout()
        lt = QLabel("Activity log")
        lt.setObjectName("card_title")
        self.log_toggle = QToolButton()
        self.log_toggle.setObjectName("disclosure")
        self.log_toggle.setCheckable(True)
        self.log_toggle.setChecked(True)
        self.log_toggle.setCursor(Qt.PointingHandCursor)
        clear = QPushButton("Clear")
        clear.clicked.connect(self.log.clear)
        lh.addWidget(lt)
        lh.addStretch(1)
        lh.addWidget(clear)
        lh.addWidget(self.log_toggle)
        lp.addLayout(lh)
        lp.addWidget(self.log, 1)

        def _log_toggled(on: bool) -> None:
            self.log.setVisible(on)
            self.log_toggle.setText("Hide \u25BE" if on else "Show \u25B8")
            self.log_panel.setMaximumHeight(16777215 if on else 40)
        self.log_toggle.toggled.connect(_log_toggled)
        _log_toggled(True)
        split.addWidget(self.log_panel)
        split.setSizes([620, 190])
        split.setCollapsible(0, False)

        self._build_profile_tab()
        self._build_preflight_tab()
        self._build_build_tab()
        self._build_monitor_tab()
        self._build_role_tab()
        self._build_logical_tab()
        self._build_home_tab()
        self._build_rail()
        self.tabs.setCurrentIndex(self._home_index)
        self._sync_rail()
        self.tabs.currentChanged.connect(lambda _i: self._sync_rail())
        for n in range(7):
            QShortcut(QKeySequence("Ctrl+%d" % (n + 1)), self,
                      activated=lambda i=n: self.tabs.setCurrentIndex(self._home_index if i == 0 else i - 1))
        self._fill_missing_tooltips()
        self.statusBar().showMessage("Ready  -  Ctrl+1 to Ctrl+7 switch pages")

    def _fill_missing_tooltips(self) -> None:
        """Every input gets a tooltip: its placeholder or accessible name when no specific text was written."""
        for cls in (QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QCheckBox):
            for w in self.findChildren(cls):
                if w.toolTip() or w.objectName().startswith("qt_") or (cls is QPlainTextEdit and w.isReadOnly()):
                    continue
                text = ""
                if hasattr(w, "placeholderText"):
                    text = w.placeholderText()
                text = text or w.accessibleName() or (w.text() if isinstance(w, QCheckBox) else "")
                if text:
                    w.setToolTip(text)

    # ---- navigation rail and home tiles --------------------------------------------
    NAV = (("Home", None), ("1  Profile", 0), ("2  Pre-flight", 1), ("3  Build standby", 2),
           ("4  Monitor", 3), ("5  Role / protection", 4), ("6  Logical standby", 5))

    def _recolor_nav(self, mode: str) -> None:
        col = COLORS[mode]["rail_text"]
        for b in getattr(self, "nav_buttons", {}).values():
            b.setIcon(icons.icon(b.property("icon_name"), col, 20))

    def _build_rail(self) -> None:
        self.nav_buttons: Dict[int, QPushButton] = {}
        head = QLabel("WORKFLOW")
        head.setObjectName("railhead")
        self.rail_layout.addWidget(head)
        for label, idx in self.NAV:
            idx = self._home_index if idx is None else idx
            b = QPushButton(label)
            b.setIconSize(QSize(20, 20))
            b.setProperty("icon_name", NAV_ICONS[label])
            b.setObjectName("nav")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _c=False, i=idx: self.tabs.setCurrentIndex(i))
            self.rail_layout.addWidget(b)
            self.nav_buttons[idx] = b
        self.rail_layout.addStretch(1)
        self._recolor_nav(self.theme.mode)

    def _sync_rail(self) -> None:
        cur = self.tabs.currentIndex()
        for i, b in self.nav_buttons.items():
            b.setChecked(i == cur)

    TILES = (
        ("detect", "Detect", "detect", "Read both servers and fill the profile", "t1", 0),
        ("pre", "Pre-flight", "preflight", "Read-only checks before anything is built", "t2", 1),
        ("build", "Build standby", "build", "RMAN duplicate, broker, verify", "t3", 2),
        ("mon", "Monitor", "monitor", "Lag, apply rate and broker state", "t4", 3),
        ("role", "Role / protection", "role", "Switchover, failover, protection mode", "t5", 4),
        ("logical", "Logical standby", "logical", "Convert and check a logical standby", "t6", 5),
    )

    def _build_home_tab(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 4, 4, 4)
        h = QLabel("What do you want to do?")
        h.setObjectName("home_title")
        lay.addWidget(h)
        grid = QGridLayout()
        grid.setSpacing(14)
        self.tiles: Dict[str, QPushButton] = {}
        self.tile_status: Dict[str, QLabel] = {}
        for n, (key, title, glyph, text, color, tab) in enumerate(self.TILES):
            b = QPushButton()
            b.setObjectName("tile")
            b.setMinimumSize(250, 150)
            b.setCursor(Qt.PointingHandCursor)
            b.setAccessibleName(title)
            tl = QVBoxLayout(b)
            tl.setContentsMargins(18, 14, 18, 14)
            top = QHBoxLayout()
            g = QLabel()
            g.setPixmap(icons.pixmap(glyph, 40, "#FFFFFF"))
            g.setAccessibleName(title + " icon")
            st = QLabel("")
            st.setObjectName("tile_status")
            st.hide()
            top.addWidget(g)
            top.addStretch(1)
            top.addWidget(st)
            tl.addLayout(top)
            tl.addStretch(1)
            tt = QLabel(title)
            tt.setObjectName("tile_title")
            tx = QLabel(text)
            tx.setObjectName("tile_text")
            tx.setWordWrap(True)
            tl.addWidget(tt)
            tl.addWidget(tx)
            for w in (g, st, tt, tx):
                w.setAttribute(Qt.WA_TransparentForMouseEvents)
            b.clicked.connect(lambda _c=False, i=tab: self.tabs.setCurrentIndex(i))
            grid.addWidget(b, n // 3, n % 3)
            self.tiles[key] = b
            self.tile_status[key] = st
        lay.addLayout(grid)
        lay.addStretch(1)
        self._home_index = self.tabs.addTab(page, "Home")
        self._recolor_tiles(self.theme.mode)

    def _recolor_tiles(self, mode: str) -> None:
        c = COLORS[mode]
        for key, _t, _g, _x, color, _tab in self.TILES:
            if key in self.tiles:
                self.tiles[key].setStyleSheet("QPushButton#tile { background: %s; } "
                                              "QPushButton#tile:hover { background: %s; }" % (c[color], c[color]))

    def set_tile_status(self, key: str, text: str) -> None:
        lab = self.tile_status.get(key)
        if lab is not None:
            lab.setText(text)
            lab.setVisible(bool(text))

    @staticmethod
    def _pw_edit(ph: str) -> QLineEdit:
        e = QLineEdit()
        e.setEchoMode(QLineEdit.Password)
        e.setPlaceholderText(ph)
        return e

    def _build_profile_tab(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)

        qs = QGroupBox("Quick start")
        qg = QGridLayout(qs)
        qg.setHorizontalSpacing(10)
        qg.setVerticalSpacing(8)
        hint = QLabel("Enter the two servers and a login. DG Builder reads everything else from them (read-only).")
        hint.setObjectName("section_hint")
        hint.setWordWrap(True)
        qg.addWidget(hint, 0, 0, 1, 4)
        self.qs_primary = QLineEdit()
        self.qs_primary.setPlaceholderText("IP or host name")
        self.qs_primary.setToolTip(FIELD_TIPS["host"])
        self.qs_standby = QLineEdit()
        self.qs_standby.setPlaceholderText("IP or host name")
        self.qs_standby.setToolTip("Server that will become the standby. It needs the same Oracle release installed.")
        self.qs_user = QLineEdit("root")
        self.qs_user.setToolTip("root works: the Oracle OS user is found and used through sudo. The oracle user works too.")
        self.qs_pw = self._pw_edit("SSH password (not saved)")
        self.qs_pw.setToolTip("SSH password for both servers (also used as the key passphrase). Never saved to disk.")
        for e, name in ((self.qs_primary, "Primary server"), (self.qs_standby, "Standby server"),
                        (self.qs_user, "SSH user"), (self.qs_pw, "SSH password")):
            e.setAccessibleName(name)
        self.btn_detect = QPushButton("Detect everything")
        self.btn_detect.setObjectName("primary")
        self.btn_detect.setToolTip("Reads instances, ORACLE_HOME, listener port, storage and sizes from both servers "
                                   "and fills the profile. Nothing is changed on the servers.")
        self.btn_detect.clicked.connect(self._detect)
        qg.addWidget(QLabel("Primary server"), 1, 0)
        qg.addWidget(self.qs_primary, 2, 0)
        qg.addWidget(QLabel("Standby server"), 1, 1)
        qg.addWidget(self.qs_standby, 2, 1)
        qg.addWidget(QLabel("SSH user"), 1, 2)
        qg.addWidget(self.qs_user, 2, 2)
        qg.addWidget(QLabel("SSH password"), 1, 3)
        qg.addWidget(self.qs_pw, 2, 3)
        qg.addWidget(self.btn_detect, 2, 4)
        for c in range(4):
            qg.setColumnStretch(c, 1)
        lay.addWidget(qs)

        self.details_toggle = QToolButton()
        self.details_toggle.setObjectName("disclosure")
        self.details_toggle.setCheckable(True)
        self.details_toggle.setCursor(Qt.PointingHandCursor)
        self.details_toggle.setToolTip("Review or change every value Detect filled in")
        lay.addWidget(self.details_toggle, 0, Qt.AlignLeft)

        bar = QHBoxLayout()
        for text, fn in (("Open profile...", self._ui_open), ("Save profile", self._ui_save),
                         ("Save as...", self._ui_save_as)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            bar.addWidget(b)
        bar.addStretch(1)
        self.btn_test = QPushButton("Test SSH connections")
        self.btn_test.setObjectName("primary")
        self.btn_test.clicked.connect(self._test_connections)
        bar.addWidget(self.btn_test)
        lay.addLayout(bar)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        inner = QWidget()
        stack = QVBoxLayout(inner)
        stack.setSpacing(12)
        self.forms: Dict[str, FormBlock] = {}

        def card(title: str, spec, key: str, columns: int, adv_key: str) -> None:
            g = QGroupBox(title)
            v = QVBoxLayout(g)
            v.setSpacing(8)
            self.forms[key] = FormBlock(spec, v, columns, ADVANCED[adv_key])
            stack.addWidget(g)

        card("Primary server", HOST_FIELDS, "primary", 3, "host")
        card("Standby server", HOST_FIELDS, "standby", 3, "host")
        card("Standby storage", PROFILE_FIELDS["storage"], "storage", 2, "storage")
        card("RMAN duplicate", PROFILE_FIELDS["duplicate"], "duplicate", 3, "duplicate")
        card("Data Guard", PROFILE_FIELDS["dg"], "dg", 3, "dg")
        card("Source standby server (used only when 'Build source' = standby)", HOST_FIELDS, "source", 3, "host")
        stack.addStretch(1)
        scroll.setWidget(inner)
        lay.addWidget(scroll, 1)
        self.profile_scroll = scroll

        def _details_toggled(on: bool) -> None:
            scroll.setVisible(on)
            self.details_toggle.setText("\u25BE Hide details" if on else "\u25B8 Review and edit details (servers, storage, RMAN, Data Guard)")
        self.details_toggle.toggled.connect(_details_toggled)
        _details_toggled(False)
        lay.addStretch(0)
        self.tabs.addTab(page, "1  Profile")

    def _build_preflight_tab(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        bar = QHBoxLayout()
        self.btn_pre = QPushButton("Run pre-flight checks")
        self.btn_pre.setObjectName("primary")
        self.btn_pre.clicked.connect(self._run_preflight)
        self.btn_apply = QPushButton("Apply suggestions to profile")
        self.btn_apply.clicked.connect(self._apply_suggestions)
        self.btn_apply.setEnabled(False)
        self.pre_summary = QLabel("Read-only checks. Nothing is changed on the servers.")
        bar.addWidget(self.btn_pre)
        bar.addWidget(self.btn_apply)
        bar.addWidget(self.pre_summary, 1)
        lay.addLayout(bar)
        self.pre_table = QTableWidget(0, 3)
        self.pre_table.setHorizontalHeaderLabels(["Result", "Check", "Detail"])
        self.pre_table.setAlternatingRowColors(True)
        self.pre_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.pre_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.pre_table.setWordWrap(True)
        h = self.pre_table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.Fixed)
        self.pre_table.setColumnWidth(0, 70)
        h.setSectionResizeMode(1, QHeaderView.Interactive)
        self.pre_table.setColumnWidth(1, 430)
        h.setSectionResizeMode(2, QHeaderView.Stretch)
        self.pre_table.verticalHeader().setVisible(False)
        self.pre_empty = QFrame()
        self.pre_empty.setObjectName("empty")
        ev = QVBoxLayout(self.pre_empty)
        ev.setAlignment(Qt.AlignCenter)
        et = QLabel("No checks have run yet")
        et.setObjectName("empty_title")
        et.setAlignment(Qt.AlignCenter)
        ex = QLabel("Pre-flight reads both servers and tells you what must be fixed before the build.\n"
                    "Enter the SYS password at the top, then press Run pre-flight checks.")
        ex.setObjectName("empty_text")
        ex.setAlignment(Qt.AlignCenter)
        ev.addWidget(et)
        ev.addWidget(ex)
        lay.addWidget(self.pre_empty, 1)
        self.pre_table.hide()
        lay.addWidget(self.pre_table, 1)
        self.sugg_label = QLabel("")
        self.sugg_label.setWordWrap(True)
        lay.addWidget(self.sugg_label)
        self.tabs.addTab(page, "2  Pre-flight")

    def _build_build_tab(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        bar = QHBoxLayout()
        self.btn_all = QPushButton("Build standby (stages 1-7)")
        self.btn_all.setObjectName("primary")
        self.btn_all.clicked.connect(self._run_all)
        self.btn_cancel = QPushButton("Cancel task")
        self.btn_cancel.setObjectName("danger")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel)
        self.btn_abort = QPushButton("Abort build job")
        self.btn_abort.setObjectName("danger")
        self.btn_abort.setToolTip("Stops the detached RMAN job of the current build method on the server (only needed after Cancel)")
        self.btn_abort.clicked.connect(self._abort_job)
        bar.addWidget(self.btn_all)
        bar.addWidget(self.btn_cancel)
        bar.addWidget(self.btn_abort)
        bar.addStretch(1)
        bar.addWidget(QLabel("Each stage checks the current state first, so a failed build can be continued."))
        lay.addLayout(bar)
        self.stage_table = QTableWidget(len(workflow.STAGES), 5)
        self.stage_table.setHorizontalHeaderLabels(["State", "Stage", "What it does", "", ""])
        self.stage_table.verticalHeader().setVisible(False)
        self.stage_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.stage_table.setSelectionMode(QTableWidget.NoSelection)
        hh = self.stage_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        self.stage_table.setColumnWidth(0, 90)
        hh.setSectionResizeMode(1, QHeaderView.Interactive)
        self.stage_table.setColumnWidth(1, 270)
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.Fixed)
        hh.setSectionResizeMode(4, QHeaderView.Fixed)
        self.stage_table.setColumnWidth(3, 90)
        self.stage_table.setColumnWidth(4, 90)
        self.stage_buttons: Dict[str, List[QPushButton]] = {}
        for i, st in enumerate(workflow.STAGES):
            self.stage_table.setRowHeight(i, 40)
            self.stage_table.setItem(i, 0, QTableWidgetItem(STATE_GLYPH["pending"] + "pending"))
            self.stage_table.setItem(i, 1, QTableWidgetItem(st.title + ("  (optional)" if st.optional else "")))
            self.stage_table.setItem(i, 2, QTableWidgetItem(st.note))
            pv = QPushButton("Preview")
            rn = QPushButton("Run")
            rn.setObjectName("run")
            pv.clicked.connect(lambda _=False, s=st.id: self._preview(s))
            rn.clicked.connect(lambda _=False, s=st.id: self._run_one(s))
            self.stage_table.setCellWidget(i, 3, pv)
            self.stage_table.setCellWidget(i, 4, rn)
            self.stage_buttons[st.id] = [pv, rn]
            self.stage_status[st.id] = "pending"
        lay.addWidget(self.stage_table, 1)
        self.tabs.addTab(page, "3  Build standby")

    def _build_monitor_tab(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        bar = QHBoxLayout()
        self.btn_mon = QPushButton("Refresh")
        self.btn_mon.setObjectName("primary")
        self.btn_mon.clicked.connect(self._refresh_monitor)
        self.chk_auto = QCheckBox("Auto refresh every 30 s")
        self.chk_auto.toggled.connect(lambda on: self.timer.start(30000) if on else self.timer.stop())
        bar.addWidget(self.btn_mon)
        bar.addWidget(self.chk_auto)
        bar.addStretch(1)
        lay.addLayout(bar)
        cards = QHBoxLayout()
        self.mon_cfg = QLabel("-")
        self.mon_cfg.setObjectName("big_warn")
        self.mon_primary = QLabel("-")
        self.mon_standby = QLabel("-")
        for title, w in (("Broker configuration", self.mon_cfg), ("Primary", self.mon_primary), ("Standby", self.mon_standby)):
            g = QGroupBox(title)
            gl = QVBoxLayout(g)
            w.setWordWrap(True)
            w.setTextInteractionFlags(Qt.TextSelectableByMouse)
            gl.addWidget(w)
            gl.addStretch(1)
            cards.addWidget(g, 1)
        lay.addLayout(cards)
        self.mon_text = QPlainTextEdit()
        self.mon_text.setReadOnly(True)
        self.mon_text.setObjectName("log")
        self.mon_text.setFont(QFont("Consolas", 10))
        lay.addWidget(self.mon_text, 1)
        self.tabs.addTab(page, "4  Monitor")

    def _build_logical_tab(self) -> None:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        warn = QLabel("<b>One-way conversion.</b> The physical standby becomes a LOGICAL standby (SQL Apply): its DB_NAME and DBID "
                      "change and the broker no longer manages it. Unsupported tables are not replicated.")
        warn.setObjectName("warn_box")
        warn.setWordWrap(True)
        lay.addWidget(warn)
        top = QHBoxLayout()
        top.addWidget(QLabel("Logical standby DB_NAME:"))
        self.logical_name = QLineEdit()
        self.logical_name.setMaximumWidth(160)
        self.logical_name.setPlaceholderText("e.g. STBYL")
        self.logical_name.setToolTip("New DB_NAME for the logical standby (up to 8 characters). It must differ from the primary DB_NAME.")
        top.addWidget(self.logical_name)
        self.btn_lcheck = QPushButton("Run readiness checks")
        self.btn_lcheck.setObjectName("primary")
        self.btn_lcheck.clicked.connect(self._logical_check)
        top.addWidget(self.btn_lcheck)
        top.addStretch(1)
        self.lkind = QLabel("")
        top.addWidget(self.lkind)
        lay.addLayout(top)
        self.lcheck_table = QTableWidget(0, 3)
        self.lcheck_table.setHorizontalHeaderLabels(["Result", "Check", "Detail"])
        self.lcheck_table.setAlternatingRowColors(True)
        self.lcheck_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.lcheck_table.setWordWrap(True)
        self.lcheck_table.verticalHeader().setVisible(False)
        h = self.lcheck_table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.Fixed)
        self.lcheck_table.setColumnWidth(0, 70)
        h.setSectionResizeMode(1, QHeaderView.Interactive)
        self.lcheck_table.setColumnWidth(1, 430)
        h.setSectionResizeMode(2, QHeaderView.Stretch)
        self.lcheck_table.setMinimumHeight(210)
        lay.addWidget(self.lcheck_table, 1)
        self.lstage_table = QTableWidget(len(logical.LSTAGES), 4)
        self.lstage_table.setHorizontalHeaderLabels(["State", "Stage", "What it does", ""])
        self.lstage_table.verticalHeader().setVisible(False)
        self.lstage_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.lstage_table.setSelectionMode(QTableWidget.NoSelection)
        hh = self.lstage_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        self.lstage_table.setColumnWidth(0, 90)
        hh.setSectionResizeMode(1, QHeaderView.Interactive)
        self.lstage_table.setColumnWidth(1, 290)
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.Fixed)
        self.lstage_table.setColumnWidth(3, 170)
        self.lstage_buttons: Dict[str, List[QPushButton]] = {}
        for i, st in enumerate(logical.LSTAGES):
            self.lstage_table.setRowHeight(i, 40)
            self.lstage_table.setItem(i, 0, QTableWidgetItem(STATE_GLYPH["pending"] + "pending"))
            self.lstage_table.setItem(i, 1, QTableWidgetItem(st.title))
            self.lstage_table.setItem(i, 2, QTableWidgetItem(st.note))
            holder = QWidget()
            hl = QHBoxLayout(holder)
            hl.setContentsMargins(2, 2, 2, 2)
            pv = QPushButton("Preview")
            rn = QPushButton("Run")
            rn.setObjectName("run")
            pv.clicked.connect(lambda _=False, s=st.id: self._lpreview(s))
            rn.clicked.connect(lambda _=False, s=st.id: self._lrun(s))
            hl.addWidget(pv)
            hl.addWidget(rn)
            self.lstage_table.setCellWidget(i, 3, holder)
            self.lstage_buttons[st.id] = [pv, rn]
            self.lstage_state[st.id] = "pending"
        self.lstage_table.setFixedHeight(34 + 40 * len(logical.LSTAGES) + 4)
        lay.addWidget(self.lstage_table)
        bar = QHBoxLayout()
        self.btn_lstatus = QPushButton("Refresh SQL Apply status")
        self.btn_lstart = QPushButton("Start SQL Apply")
        self.btn_lstop = QPushButton("Stop SQL Apply")
        self.btn_lstatus.clicked.connect(self._logical_status)
        self.btn_lstart.clicked.connect(lambda: self._logical_apply(True))
        self.btn_lstop.clicked.connect(lambda: self._logical_apply(False))
        for b in (self.btn_lstatus, self.btn_lstart, self.btn_lstop):
            bar.addWidget(b)
        bar.addStretch(1)
        lay.addLayout(bar)
        self.lstatus_text = QPlainTextEdit()
        self.lstatus_text.setReadOnly(True)
        self.lstatus_text.setObjectName("log")
        self.lstatus_text.setFont(QFont("Consolas", 10))
        self.lstatus_text.setFixedHeight(120)
        lay.addWidget(self.lstatus_text)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(inner)
        self.tabs.addTab(scroll, "6  Logical standby")

    @staticmethod
    def _action_card(title: str, text: str, buttons) -> QFrame:
        f = QFrame()
        f.setObjectName("card")
        v = QVBoxLayout(f)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(6)
        t = QLabel(title)
        t.setObjectName("card_title")
        d = QLabel(text)
        d.setObjectName("section_hint")
        d.setWordWrap(True)
        v.addWidget(t)
        v.addWidget(d)
        v.addStretch(1)
        row = QHBoxLayout()
        for b in buttons:
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)
        return f

    def _build_role_tab(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(12)
        hint = QLabel("Role changes use the Data Guard broker. Every action asks you to type the database name first.")
        hint.setObjectName("section_hint")
        lay.addWidget(hint)
        self.btn_validate = QPushButton("Validate first")
        self.btn_switch = QPushButton("Switchover")
        self.btn_switch.setObjectName("primary")
        self.btn_fail = QPushButton("Failover")
        self.btn_fail.setObjectName("danger")
        self.btn_reinstate = QPushButton("Reinstate old primary")
        self.btn_validate.clicked.connect(self._validate_switch)
        self.btn_switch.clicked.connect(lambda: self._role_action("switchover"))
        self.btn_fail.clicked.connect(lambda: self._role_action("failover"))
        self.btn_reinstate.clicked.connect(lambda: self._role_action("reinstate"))
        cards = QHBoxLayout()
        cards.setSpacing(12)
        cards.addWidget(self._action_card("Switchover", "Planned role swap with no data loss. Both databases must be healthy.",
                                          (self.btn_validate, self.btn_switch)))
        cards.addWidget(self._action_card("Failover", "The primary is lost. Promotes the standby; some data may be lost.",
                                          (self.btn_fail,)))
        cards.addWidget(self._action_card("Reinstate", "After a failover, turns the old primary into a standby (needs Flashback Database).",
                                          (self.btn_reinstate,)))
        lay.addLayout(cards)
        sw = QLabel("After a role change the profile roles are swapped automatically. Save the profile afterwards.")
        sw.setObjectName("section_hint")
        lay.addWidget(sw)

        g = QGroupBox("Protection mode")
        gl = QGridLayout(g)
        gl.setHorizontalSpacing(14)
        gl.setVerticalSpacing(8)
        self.prot_current = QLabel("Current mode: not read yet")
        self.prot_current.setObjectName("card_title")
        self.prot_current.setWordWrap(True)
        self.prot_target = NoWheelComboBox()
        self.prot_target.setToolTip("Protection mode to switch to. MaxPerformance cannot go straight to MaxProtection.")
        self.prot_target.addItems(protection.MODES)
        self.prot_xpt = NoWheelComboBox()
        self.prot_xpt.setToolTip("Redo transport used when the mode needs synchronous shipping. automatic picks SYNC or FASTSYNC.")
        self.prot_xpt.addItems(["automatic", "SYNC", "FASTSYNC"])
        self.btn_prot_read = QPushButton("Read current state")
        self.btn_prot_plan = QPushButton("Preview plan")
        self.btn_prot_apply = QPushButton("Apply protection mode")
        self.btn_prot_apply.setObjectName("primary")
        self.btn_prot_read.clicked.connect(self._prot_read)
        self.btn_prot_plan.clicked.connect(self._prot_preview)
        self.btn_prot_apply.clicked.connect(self._prot_apply)
        gl.addWidget(self.prot_current, 0, 0, 1, 2)
        for col, (label, w) in enumerate((("Target mode", self.prot_target), ("Transport for MaxAvailability", self.prot_xpt))):
            lab = QLabel(label)
            lab.setObjectName("field_label")
            gl.addWidget(lab, 1, col)
            gl.addWidget(w, 2, col)
        gl.setColumnStretch(0, 1)
        gl.setColumnStretch(1, 1)
        row2 = QHBoxLayout()
        for b in (self.btn_prot_read, self.btn_prot_plan, self.btn_prot_apply):
            row2.addWidget(b)
        row2.addStretch(1)
        gl.addLayout(row2, 3, 0, 1, 2)
        note = QLabel("MaxPerformance cannot go straight to MaxProtection; the plan goes through MaxAvailability. "
                      "Both stronger modes need standby redo logs. With MaxProtection the primary stops if the standby is unreachable.")
        note.setObjectName("section_hint")
        note.setWordWrap(True)
        gl.addWidget(note, 4, 0, 1, 2)
        lay.addWidget(g)
        rt = QLabel("Result")
        rt.setObjectName("card_title")
        lay.addWidget(rt)
        self.role_text = QPlainTextEdit()
        self.role_text.setReadOnly(True)
        self.role_text.setObjectName("log")
        self.role_text.setFont(QFont("Consolas", 10))
        self.role_text.setMinimumHeight(110)
        lay.addWidget(self.role_text, 1)
        self.tabs.addTab(page, "5  Role / protection")

    # ---- profile <-> UI ------------------------------------------------------
    def _load_profile_to_ui(self) -> None:
        if self.prof.primary.host or self.prof.standby.host:
            self.qs_primary.setText(self.prof.primary.host)
            self.qs_standby.setText(self.prof.standby.host)
            self.qs_user.setText(self.prof.primary.ssh_user)
        self.forms["primary"].load(self.prof.primary)
        self.forms["standby"].load(self.prof.standby)
        self.forms["source"].load(self.prof.source)
        for k in ("storage", "duplicate", "dg"):
            self.forms[k].load(self.prof)
        self.logical_name.setText(self.prof.logical_name)
        self._refresh_kind()

    def _refresh_kind(self) -> None:
        logical_now = self.prof.standby_kind == "logical"
        self.lkind.setText("Standby kind in the profile: %s" % self.prof.standby_kind)
        for b in (self.btn_switch, self.btn_fail, self.btn_reinstate, self.btn_validate, self.btn_prot_apply,
                  self.btn_prot_read, self.btn_prot_plan):
            b.setToolTip("The standby is logical: the broker is not used for it." if logical_now else "")

    def _store_ui_to_profile(self) -> Profile:
        self.forms["primary"].store(self.prof.primary)
        self.forms["standby"].store(self.prof.standby)
        self.forms["source"].store(self.prof.source)
        for k in ("storage", "duplicate", "dg"):
            self.forms[k].store(self.prof)
        self.prof.logical_name = self.logical_name.text().strip()
        return self.prof

    def _open_profile(self, path: str, quiet: bool = False) -> None:
        try:
            with open(path, encoding="utf-8") as f:
                self.prof = Profile.from_json(f.read())
        except Exception as e:  # noqa: BLE001
            if not quiet:
                QMessageBox.critical(self, "Open profile", "Cannot read the profile:\n%s" % e)
            return
        self.report = None
        self.prof_path = path
        self.settings.setValue("last_profile", path)
        self._load_profile_to_ui()
        self.statusBar().showMessage("Profile: %s" % path)

    def _ui_open(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, "Open profile", self.prof_path or app_dir(), "DG Builder profile (*.json)")
        if p:
            self._open_profile(p)

    def _ui_save(self) -> None:
        if not self.prof_path:
            return self._ui_save_as()
        self._write_profile(self.prof_path)

    def _ui_save_as(self) -> None:
        p, _ = QFileDialog.getSaveFileName(self, "Save profile", self.prof_path or os.path.join(app_dir(), "profile.json"),
                                           "DG Builder profile (*.json)")
        if p:
            self._write_profile(p)

    def _write_profile(self, path: str) -> None:
        self._store_ui_to_profile()
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=os.path.dirname(os.path.abspath(path)),
                                             prefix=".dgb-", suffix=".tmp", delete=False) as f:
                temporary = f.name
                f.write(self.prof.to_json())
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, path)
        except OSError as exc:
            QMessageBox.critical(self, "Save profile", "Cannot save the profile:\n%s" % exc)
            return
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
        self.prof_path = path
        self.settings.setValue("last_profile", path)
        self.statusBar().showMessage("Saved %s (no passwords are stored)" % path)

    # ---- logging -------------------------------------------------------------
    def _secrets(self) -> List[str]:
        return [self.sys_pw.text(), self.pri_pw.text(), self.stb_pw.text(), self.src_pw.text()]

    def _log(self, line: str) -> None:
        self.bridge.log.emit(line)

    @Slot(str)
    def _append_log(self, line: str) -> None:
        line = util.mask(line, (*self._task_secrets, *self._secrets()))
        self.log.appendPlainText(line)
        try:
            if self._log_stream is None:            # kept open: a long RMAN log would otherwise open the file per line
                self._log_stream = open(self.logfile, "a", encoding="utf-8", buffering=1)
            self._log_stream.write("%s %s\n" % (time.strftime("%H:%M:%S"), line))
        except OSError:
            self._close_log()

    def _close_log(self) -> None:
        stream, self._log_stream = self._log_stream, None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass

    # ---- dialogs from worker threads -------------------------------------------
    def _on_ask(self, title: str, message: str, holder) -> None:
        if self.bridge.cancelled.is_set():
            holder["ev"].set()
            return
        r = QMessageBox.question(self, title, message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        holder["ans"] = r == QMessageBox.Yes
        holder["ev"].set()

    def _on_hostkey(self, host: str, fp: str, holder) -> None:
        if self.bridge.cancelled.is_set():
            holder["ev"].set()
            return
        r = QMessageBox.question(self, "Unknown SSH host key",
                                 "The authenticity of %s cannot be verified.\n\nKey fingerprint:\n%s\n\nTrust this server?" % (host, fp),
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        holder["ans"] = r == QMessageBox.Yes
        holder["ev"].set()

    # ---- task plumbing ----------------------------------------------------------
    def _ssh_factory(self, passwords: Dict[str, str], bridge: Bridge) -> Transport:
        return SshTransport(passwords=passwords, known_hosts=os.path.join(app_dir(), "known_hosts"),
                            confirm_hostkey=bridge.confirm_hostkey)

    def _make_ctx(self) -> workflow.Ctx:
        prof = self._store_ui_to_profile()
        self._task_secrets = tuple(self._secrets())
        pw = {SshTransport.host_key(prof.primary): self.pri_pw.text(),
              SshTransport.host_key(prof.standby): self.stb_pw.text()}
        if prof.use_source:
            pw[SshTransport.host_key(prof.source)] = self.src_pw.text()
        if self.transport is None:
            self.transport = self._transport_factory(pw, self.bridge)
        if hasattr(self.transport, "passwords"):
            self.transport.passwords = pw  # type: ignore[attr-defined]
        self.transport.reset_cancel()
        ora = Ora(self.transport, self._log)
        return workflow.Ctx(prof=prof, ora=ora, tr=self.transport, secret=self.sys_pw.text(), log=self._log,
                            confirm=self.bridge.confirm, sleep=self.sleep_fn or self.transport.sleep,
                            on_progress=self.bridge.progress.emit, on_job=self.bridge.job.emit)

    # ---- the detached RMAN job: progress, and finding it again after a restart -----------
    def _build_job_panel(self) -> QFrame:
        self.job_panel = QFrame()
        self.job_panel.setObjectName("creds")
        v = QVBoxLayout(self.job_panel)
        v.setContentsMargins(12, 8, 12, 10)
        v.setSpacing(6)
        row = QHBoxLayout()
        self.job_text = QLabel("")
        self.job_text.setWordWrap(True)
        self.btn_reconnect = QPushButton("Reconnect and continue")
        self.btn_reconnect.setObjectName("primary")
        self.btn_reconnect.setToolTip("Follows the RMAN job on the server, then runs stages 5 to 7. Never starts a new copy.")
        self.btn_reconnect.clicked.connect(self._reconnect)
        self.btn_forget = QPushButton("Dismiss")
        self.btn_forget.setToolTip("Hides this reminder. The job on the server is not touched.")
        self.btn_forget.clicked.connect(self._forget_job)
        row.addWidget(self.job_text, 1)
        row.addWidget(self.btn_reconnect)
        row.addWidget(self.btn_forget)
        v.addLayout(row)
        self.job_bar = QProgressBar()
        self.job_bar.setObjectName("job_bar")
        self.job_bar.setTextVisible(False)
        self.job_bar.setAccessibleName("Progress of the database copy")
        v.addWidget(self.job_bar)
        self.job_panel.hide()
        return self.job_panel

    def _remembered_job(self) -> Dict:
        try:
            note = json.loads(self.settings.value("active_build", "") or "{}")
            return note if isinstance(note, dict) and note.get("job") else {}
        except (TypeError, ValueError):
            return {}

    def _on_job(self, host: str, name: str, state: str) -> None:
        """A job was started, finished or failed: remember it (no passwords), so that a restarted DG Builder can offer it."""
        if state == "failed":
            self._forget_job()
            return
        old = self._remembered_job()
        started = old.get("started") if old.get("job") == name else None
        self.settings.setValue("active_build", json.dumps({
            "host": host, "job": name, "state": state, "started": started or time.strftime("%Y-%m-%d %H:%M"),
            "profile": self.prof.to_json(), "path": self.prof_path}))
        self.settings.sync()
        if state == "running":
            self._show_progress(Progress(name, phase="running on %s" % host))

    def _forget_job(self) -> None:
        self.settings.remove("active_build")
        self.job_panel.hide()
        self._set_title()
        self.set_tile_status("build", "")

    def _set_title(self, prefix: str = "") -> None:
        self.setWindowTitle(prefix + "DG Builder - Oracle Data Guard standby builder   v%s" % __version__)

    def _show_remembered_job(self) -> None:
        note = self._remembered_job()
        if not note:
            self.job_panel.hide()
            return
        what = ("The database copy (job %s, started %s) runs on %s and does not need DG Builder to stay open."
                if note.get("state") == "running" else
                "The database copy (job %s, started %s) on %s has finished; the last build stages are still open.")
        self.job_text.setText(what % (note["job"], note.get("started", "?"), note.get("host", "?"))
                              + " Enter the passwords, then reconnect.")
        self.job_bar.hide()
        self.set_tile_status("build", "On the server" if note.get("state") == "running" else "Unfinished")
        self.btn_reconnect.show()
        self.btn_forget.show()
        self.job_panel.show()
        self._set_title()

    def _show_progress(self, p: Progress) -> None:
        self.job_text.setText(p.text())
        self.job_bar.setRange(0, 100 if p.percent >= 0 else 0)          # 0..0 = busy, percentage not known yet
        self.job_bar.setValue(max(0, p.percent))
        self.job_bar.show()
        self.btn_reconnect.hide()
        self.btn_forget.hide()
        self.job_panel.show()
        percent = "%d%%" % p.percent if p.percent >= 0 else ""
        self.set_tile_status("build", percent)
        self._set_title(percent + "  " if percent and p.percent < 100 else "")

    def _reconnect(self) -> None:
        note = self._remembered_job()
        try:
            prof = Profile.from_json(note.get("profile", "{}"))
        except ValueError:
            prof = self.prof
        current = self._store_ui_to_profile()
        if prof.primary.host and [(h.host, n) for h, n in workflow.build_jobs(prof)] != [
                (h.host, n) for h, n in workflow.build_jobs(current)]:
            self.prof, self.prof_path = prof, note.get("path") or ""       # another profile is open: go back to that build
            self._load_profile_to_ui()
            self._log("Loaded the profile of job %s" % note["job"])
        if not self._need_valid():
            return
        hosts = [(self.prof.primary, self.pri_pw), (self.prof.standby, self.stb_pw)]
        if self.prof.use_source:
            hosts.append((self.prof.source, self.src_pw))
        if any(h.auth == "password" and not e.text() for h, e in hosts) or not self.sys_pw.text():
            self.ssh_toggle.setChecked(True)
            QMessageBox.information(self, "Reconnect", "Enter the SYS password and the SSH passwords at the top. "
                                    "They are never saved, so they are needed again after a restart.")
            return
        ctx = self._make_ctx()
        ctx.attach_only = True
        self._log("=== Reconnect to job %s ===" % note.get("job", workflow.job_name(ctx.prof)))
        ids = ["duplicate", "post", "broker", "verify"] + (["adg"] if ctx.prof.adg_open else [])

        def work():
            workflow.require_job(ctx)
            self._run_stages(ctx, ids)

        def done(_res):
            QMessageBox.information(self, "Build", "The build is finished.\nOpen the Monitor tab to watch the standby.")

        self.tabs.setCurrentIndex(2)
        self._start(work, done)

    def _run_stages(self, ctx: workflow.Ctx, ids: List[str]) -> None:
        """Runs in the worker thread."""
        for sid in ids:
            self._log("=== %s ===" % workflow.stage_by_id(sid).title)
            self.bridge.state.emit(sid, "running")
            try:
                msg = workflow.run_stage(ctx, sid)
            except Exception:
                self.bridge.state.emit(sid, "failed")
                raise
            self.bridge.state.emit(sid, "done")
            self._log("OK: %s" % msg)

    def _busy(self, on: bool, buttons_only: bool = False) -> None:
        if on:
            controls = [b for b in self.findChildren(QPushButton) if b.objectName() not in ("nav", "tile")]
            if not buttons_only:
                for cls in (QLineEdit, QComboBox, QSpinBox, QCheckBox):
                    controls += self.findChildren(cls)
                controls += [w for w in self.findChildren(QPlainTextEdit) if not w.isReadOnly()]
            self._enabled_before = [(w, w.isEnabled()) for w in controls if w is not self.btn_cancel]
            for w, _enabled in self._enabled_before:
                w.setEnabled(False)
        else:
            for w, enabled in getattr(self, "_enabled_before", []):
                w.setEnabled(enabled)
        self.btn_cancel.setEnabled(on)
        self.statusBar().showMessage("Working ..." if on else "Ready")

    def _start(self, fn, on_done, on_fail=None, background: bool = False) -> None:
        """Run fn in a worker thread.  background=True (auto refresh) leaves the input fields usable, so typing is not
        interrupted; buttons are locked in both cases because only one task runs at a time."""
        if self.task is not None:
            return
        self.bridge.cancelled.clear()
        self._task_secrets = tuple(self._secrets())
        self._callbacks = (on_done, on_fail)
        self._busy(True, background)
        self.task = Task(fn, self._log)
        self.task.finished.connect(self._task_finished)
        self.task.start()

    @Slot()
    def _task_finished(self) -> None:
        task = self.task
        self.task = None
        self._busy(False)
        on_done, on_fail = self._callbacks
        self._show_remembered_job()                 # not finished (cancelled, or stages left): offer to continue
        if self._close_when_done:
            task.deleteLater()
            self.close()
            return
        try:
            if task.error is None:
                on_done(task.result)
            else:
                msg = util.mask(task.error, self._task_secrets)
                self._log("FAILED: %s" % msg)
                if on_fail:
                    on_fail(msg)
                else:
                    QMessageBox.critical(self, "Failed", msg[:1500])
        finally:
            task.deleteLater()

    def _cancel(self) -> None:
        self.bridge.cancelled.set()
        if self.transport is not None:
            self.transport.cancel()
            self._log("Cancel requested ...")

    def _abort_job(self) -> None:
        if not self._need_valid():
            return
        prof = self.prof
        hosts = ", ".join(dict.fromkeys(h.host for h, _name in workflow.build_jobs(prof)))
        after = ("The half-built standby must then be cleaned up by hand." if prof.build_method == "duplicate" else
                 "Finished steps are kept; run stage 4 again to resume.")
        r = QMessageBox.question(self, "Abort build job", "Stop the detached RMAN job on %s?\n%s" % (hosts, after),
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        ctx = self._make_ctx()

        self._start(lambda: workflow.abort_jobs(ctx),
                    self._aborted)

    def _aborted(self, names: List[str]) -> None:
        self._log("Stopped: %s" % ", ".join(names) if names else "No build job is running")
        if names:
            self._forget_job()

    def _need_valid(self) -> bool:
        errs = validate(self._store_ui_to_profile())
        if errs:
            QMessageBox.warning(self, "Profile is not valid", "\n".join(errs))
            return False
        return True

    # ---- actions ----------------------------------------------------------------
    def _detect(self) -> None:
        pri, stb, user = self.qs_primary.text().strip(), self.qs_standby.text().strip(), self.qs_user.text().strip()
        if not pri or not stb or not user:
            QMessageBox.warning(self, "Quick start", "Enter the primary server, the standby server and the SSH user.")
            return
        prof = self._store_ui_to_profile()
        for h, host in ((prof.primary, pri), (prof.standby, stb)):
            h.host, h.ssh_user = host, user
            if self.qs_pw.text():
                h.auth = "password"
        if self.qs_pw.text():
            self.pri_pw.setText(self.qs_pw.text())
            self.stb_pw.setText(self.qs_pw.text())
        self._load_profile_to_ui()
        ctx = self._make_ctx()

        def work():
            return detect.detect_profile(ctx.ora, ctx.prof, self._log)

        def done(det):
            self._load_profile_to_ui()
            self.set_tile_status("detect", "Done" if det.ok else "Problems")
            self.details_toggle.setChecked(True)
            for line in det.text().splitlines():
                self._log(line)
            tail = ("\n\nNext: type the SYS password at the top, then run Pre-flight." if det.ok else
                    "\n\nFix the [FAIL] items, then press Detect everything again.")
            TextDialog(self, "Detection result" if det.ok else "Detection finished with problems", det.text() + tail).exec()
            self.statusBar().showMessage("Detection finished" if det.ok else "Detection found problems")

        self._start(work, done)

    def _test_connections(self) -> None:
        if not self._need_valid():
            return
        ctx = self._make_ctx()

        def work():
            out = []
            for h in workflow.net_hosts(ctx.prof):
                o = ctx.ora.script(h, 'emit id "$(id -un)" "$(hostname)"\nemit oh "$(test -x "$ORACLE_HOME/bin/sqlplus" && echo yes || echo NO)"\n', timeout=60)
                r = o.first("id") or ["?", "?"]
                out.append("%s: connected as %s on %s, sqlplus in ORACLE_HOME: %s" % (h.label, r[0], r[1], o.val("oh")))
            return out

        def done(res):
            for line in res:
                self._log(line)
            QMessageBox.information(self, "Connections", "\n".join(res))

        self._start(work, done)

    def _run_preflight(self) -> None:
        if not self._need_valid():
            return
        ctx = self._make_ctx()
        self._log("=== Pre-flight ===")
        self._start(lambda: prechecks.run_prechecks(ctx.ora, ctx.prof, ctx.secret or None, self._log), self._show_report)

    @staticmethod
    def _fill_checks(t: QTableWidget, checks) -> None:
        """Result / Check / Detail rows (Pre-flight and logical standby readiness)."""
        t.setUpdatesEnabled(False)
        try:
            t.setRowCount(len(checks))
            for i, c in enumerate(checks):
                it = QTableWidgetItem(c.level)
                it.setForeground(QColor("white"))
                it.setBackground(QColor(LEVEL_COLORS[c.level]))
                it.setTextAlignment(Qt.AlignCenter)
                f = it.font()
                f.setBold(True)
                it.setFont(f)
                t.setItem(i, 0, it)
                t.setItem(i, 1, QTableWidgetItem(c.title))
                t.setItem(i, 2, QTableWidgetItem(c.detail))
            t.resizeRowsToContents()
        finally:
            t.setUpdatesEnabled(True)

    def _show_report(self, rep: prechecks.Report) -> None:
        self.report = rep
        self.pre_empty.hide()
        self.pre_table.show()
        self._fill_checks(self.pre_table, rep.checks)
        n = {k: rep.count(k) for k in ("OK", "INFO", "WARN", "FAIL")}
        verdict = "BLOCKED - fix the FAIL items first" if rep.blocked else "No blocking problems"
        self.pre_summary.setText("%s    OK %d   INFO %d   WARN %d   FAIL %d" % (verdict, n["OK"], n["INFO"], n["WARN"], n["FAIL"]))
        s = rep.suggestions
        parts = []
        if s:
            parts.append("Suggested: channels %s" % s.get("channels"))
            if s.get("section_size"):
                parts.append("section size %s" % s["section_size"])
            if s.get("fra_size"):
                parts.append("recovery area size %s (%s)" % (s["fra_size"], s.get("fra_note", "")))
            if s.get("data_dest"):
                parts.append("data destination %s" % s["data_dest"])
        self.sugg_label.setText("; ".join(parts))
        self.btn_apply.setEnabled(bool(s))
        self._log("Pre-flight finished: %s" % self.pre_summary.text())
        self.set_tile_status("pre", "Blocked" if rep.blocked else "Passed")

    def _apply_suggestions(self) -> None:
        if not self.report:
            return
        prof = self._store_ui_to_profile()
        changed = prechecks.apply_suggestions(prof, self.report.suggestions)
        self._load_profile_to_ui()
        self._log("Applied suggestions: %s" % (", ".join(changed) or "nothing to change"))

    def _set_stage_state(self, sid: str, state: str) -> None:
        self.stage_status[sid] = state
        if sid == "verify" and state == "done":
            self._forget_job()                      # redo is applied: there is nothing left to come back to
        for i, st in enumerate(workflow.STAGES):
            if st.id == sid:
                it = self.stage_table.item(i, 0)
                it.setText(STATE_GLYPH.get(state, "") + state)
                col = self._state_color(state)
                it.setForeground(QColor(col))
                f = it.font()
                f.setBold(state != "pending")
                it.setFont(f)

    def _preview(self, sid: str) -> None:
        if not self._need_valid():
            return
        ctx = self._make_ctx()
        self._start(lambda: workflow.preview_stage(ctx, sid),
                    lambda text: TextDialog(self, "Preview - " + workflow.stage_by_id(sid).title, text).exec())

    def _confirm_stage(self, sid: str) -> bool:
        if sid == "duplicate":
            p = self.prof
            return QMessageBox.question(
                self, "RMAN duplicate",
                "RMAN will copy the whole database from %s to %s and overwrite the auxiliary instance %s there.\n"
                "This can take hours and loads the primary's I/O and network.\n\nStart?" % (
                    p.dup_host.host, p.standby.host, p.standby.oracle_sid),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes
        return True

    def _run_one(self, sid: str) -> None:
        if not self._need_valid() or not self._confirm_stage(sid):
            return
        ctx = self._make_ctx()
        self._set_stage_state(sid, "running")
        self._log("=== %s ===" % workflow.stage_by_id(sid).title)

        def done(msg):
            self._set_stage_state(sid, "done")
            self._log("OK: %s" % msg)

        def fail(msg):
            self._set_stage_state(sid, "failed")
            QMessageBox.critical(self, workflow.stage_by_id(sid).title, msg[:1800])

        self._start(lambda: workflow.run_stage(ctx, sid), done, fail)

    def _run_all(self) -> None:
        if not self._need_valid():
            return
        if QMessageBox.question(self, "Run stages 1-7",
                                "Run all build stages in order, from preparing the primary to the final verification?\n\n"
                                "Fresh pre-flight checks will run before any build changes.", QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) != QMessageBox.Yes:
            return
        ctx = self._make_ctx()
        ids = [s.id for s in workflow.STAGES if not s.optional]
        if ctx.prof.adg_open:
            ids.append("adg")

        reports: List[prechecks.Report] = []

        def work():
            ctx.need_secret()
            rep = prechecks.run_prechecks(ctx.ora, ctx.prof, ctx.secret, self._log)
            reports.append(rep)
            if rep.blocked:
                raise workflow.StageError("Pre-flight blocked the build: " + "; ".join(
                    c.title + ": " + c.detail for c in rep.checks if c.level == "FAIL"))
            ctx.facts = rep.facts
            self._run_stages(ctx, ids)

        def show_report() -> None:
            if reports:
                self._show_report(reports[0])

        def done(_msg):
            show_report()
            QMessageBox.information(self, "Build", "All stages finished.\nOpen the Monitor tab to watch the standby.")

        def fail(msg):
            show_report()
            if reports and reports[0].blocked:
                self.tabs.setCurrentIndex(1)        # the table shows what to fix; the message box alone is hard to read
            QMessageBox.critical(self, "Build", msg[:1800])

        self._start(work, done, fail)

    # ---- monitor ----------------------------------------------------------------
    def _logical_guard(self) -> bool:
        if self.prof.standby_kind == "logical":
            QMessageBox.information(self, "Logical standby", "The standby is a logical standby. It is not in the broker "
                                    "configuration; use the Logical standby tab.")
            return True
        return False

    def _need_password(self) -> bool:
        """True when the SYS password is typed in; says so otherwise."""
        if self.sys_pw.text():
            return True
        QMessageBox.information(self, "SYS password", "Enter the SYS password in the top bar.")
        return False

    def _broker_ready(self) -> bool:
        """The checks before every action that goes through the broker; each problem is reported once."""
        return not self._logical_guard() and self._need_valid() and self._need_password()

    def _refresh_monitor(self, background: bool = False) -> None:
        self._store_ui_to_profile()
        if not background and not self._broker_ready():
            return
        ctx = self._make_ctx()
        self._start(lambda: monitor.take_snapshot(ctx.ora, ctx.prof, ctx.secret), self._show_snapshot,
                    lambda m: self.statusBar().showMessage("Monitor failed: %s" % m[:120]), background)

    def _auto_refresh(self) -> None:
        """Timer slot.  Never opens a dialog: it would come back, and pile up, every 30 seconds."""
        if self.task is not None or QApplication.activeModalWidget() is not None:
            return
        prof = self._store_ui_to_profile()
        if validate(prof) or not self.sys_pw.text() or prof.standby_kind == "logical":
            self.chk_auto.setChecked(False)
            self.statusBar().showMessage("Auto refresh switched off: it needs a valid profile, the SYS password and a physical standby")
            return
        self._refresh_monitor(background=True)

    def _show_snapshot(self, s: monitor.Snapshot) -> None:
        self.mon_cfg.setText(s.cfg_status or "unknown")
        self.mon_cfg.setObjectName({"SUCCESS": "big_ok", "WARNING": "big_warn"}.get(s.cfg_status, "big_fail"))
        self.mon_cfg.setStyleSheet("")
        self.mon_cfg.style().unpolish(self.mon_cfg)
        self.mon_cfg.style().polish(self.mon_cfg)
        p, b = s.primary, s.standby
        self.mon_primary.setText("\n".join("%s: %s" % (k, v) for k, v in p.items()) or "no data")
        self.mon_standby.setText("\n".join("%s: %s" % (k, v) for k, v in b.items()) or "no data")
        text = s.show_database
        if s.errors:
            text += "\n\nProblems:\n" + "\n".join(s.errors)
        self.mon_text.setPlainText(text)
        self.statusBar().showMessage("Monitor refreshed %s" % time.strftime("%H:%M:%S"))

    # ---- role change --------------------------------------------------------------
    def _validate_switch(self) -> None:
        if not self._broker_ready():
            return
        ctx = self._make_ctx()
        self._start(lambda: monitor.validate_switchover(ctx.ora, ctx.prof, ctx.secret),
                    lambda text: self.role_text.setPlainText(text))

    def _role_action(self, what: str) -> None:
        if not self._broker_ready():
            return
        target = self.prof.standby.db_unique_name
        text, ok = QInputDialog.getText(
            self, what.capitalize(), "This will %s %s.\nType the database name %s to confirm:" % (
                {"switchover": "switch roles with", "failover": "FAIL OVER to (the primary is considered lost)",
                 "reinstate": "reinstate"}[what], target, target))
        if not ok or text.strip().lower() != target.lower():
            return
        ctx = self._make_ctx()
        fn = {"switchover": monitor.switchover, "failover": monitor.failover, "reinstate": monitor.reinstate}[what]

        def work():
            fn(ctx.ora, ctx.prof, ctx.secret, self._log)
            return "done"

        def done(_):
            if what != "reinstate":
                primary_pw, standby_pw = self.pri_pw.text(), self.stb_pw.text()
                self.pri_pw.setText(standby_pw)
                self.stb_pw.setText(primary_pw)
                self.report = None
                self._load_profile_to_ui()
            self.role_text.appendPlainText("%s finished. Roles in the profile are now: primary=%s standby=%s" % (
                what, self.prof.primary.db_unique_name, self.prof.standby.db_unique_name))
            QMessageBox.information(self, what.capitalize(), "%s finished. Save the profile to keep the new roles." % what.capitalize())

        self._start(work, done)

    # ---- protection mode ------------------------------------------------------------
    def _prot_xpt_value(self) -> Optional[str]:
        v = self.prot_xpt.currentText()
        return None if v == "automatic" else v

    def _show_prot_state(self, st: protection.ProtState) -> None:
        self.prot_current.setText("Current mode: %s   (V$DATABASE: %s, level %s)   LogXptMode standby: %s   "
                                  "broker: %s   standby redo logs: standby %s, primary %s" % (
                                      st.mode or "unknown", st.db_mode or "?", st.level or "?", st.xpt_standby or "?",
                                      st.cfg_status or "?", st.srl_standby, st.srl_primary))

    def _prot_read(self) -> None:
        if not self._broker_ready():
            return
        ctx = self._make_ctx()
        self._start(lambda: protection.read_state(ctx.ora, ctx.prof, ctx.secret), self._show_prot_state)

    def _prot_preview(self) -> None:
        if not self._broker_ready():
            return
        ctx = self._make_ctx()
        target, xpt = self.prot_target.currentText(), self._prot_xpt_value()

        def work():
            st = protection.read_state(ctx.ora, ctx.prof, ctx.secret)
            return st, protection.plan_text(ctx.prof, protection.make_plan(ctx.prof, st, target, xpt))

        def done(res):
            self._show_prot_state(res[0])
            self.role_text.setPlainText(res[1])

        self._start(work, done)

    def _prot_apply(self) -> None:
        if not self._broker_ready():
            return
        target, xpt = self.prot_target.currentText(), self._prot_xpt_value()
        extra = ("\n\nWith MaxProtection the PRIMARY SHUTS DOWN if it cannot write redo to a synchronized standby."
                 if target == "MaxProtection" else "")
        text, ok = QInputDialog.getText(self, "Change protection mode",
                                        "Type the new protection mode (%s) to confirm.%s" % (target, extra))
        if not ok or text.strip().lower() != target.lower():
            return
        ctx = self._make_ctx()
        self._log("=== Protection mode -> %s ===" % target)

        def work():
            return protection.apply_mode(ctx.ora, ctx.prof, ctx.secret, target, self._log, sleep=ctx.sleep, xpt=xpt)

        def done(st):
            self._show_prot_state(st)
            self._load_profile_to_ui()
            self.role_text.appendPlainText("Protection mode is now %s. Save the profile to keep transport %s." % (st.mode, self.prof.transport))

        def fail(msg):
            self.role_text.appendPlainText("FAILED: " + msg)
            QMessageBox.critical(self, "Protection mode", msg[:1800])

        self._start(work, done, fail)

    # ---- logical standby ---------------------------------------------------------------
    def _logical_check(self) -> None:
        if not (self._need_valid() and self._need_password()):
            return
        ctx = self._make_ctx()
        self._log("=== Logical standby readiness ===")
        self._start(lambda: logical.readiness(ctx), self._show_lchecks)

    def _show_lchecks(self, checks) -> None:
        self._fill_checks(self.lcheck_table, checks)
        self._log("Readiness: %s" % ("BLOCKED" if logical.blocked(checks) else "no blocking problems"))

    def _set_lstate(self, sid: str, state: str) -> None:
        self.lstage_state[sid] = state
        for i, st in enumerate(logical.LSTAGES):
            if st.id == sid:
                it = self.lstage_table.item(i, 0)
                it.setText(STATE_GLYPH.get(state, "") + state)
                it.setForeground(QColor(self._state_color(state)))

    def _lpreview(self, sid: str) -> None:
        if not self._need_valid():
            return
        ctx = self._make_ctx()
        self._start(lambda: logical.run_lstage(ctx, sid, preview=True),
                    lambda text: TextDialog(self, "Preview - " + logical.lstage_by_id(sid).title, text).exec())

    def _lrun(self, sid: str) -> None:
        if not (self._need_valid() and self._need_password()):
            return
        if sid == "convert":
            name = self.prof.standby.db_unique_name
            text, ok = QInputDialog.getText(self, "Convert to a LOGICAL standby",
                                            "This converts %s into a logical standby and restarts it. DB_NAME and DBID "
                                            "change; it cannot be turned back into a physical standby.\n\nType the standby "
                                            "DB_UNIQUE_NAME (%s) to confirm:" % (name, name))
            if not ok or text.strip().lower() != name.lower():
                return
        ctx = self._make_ctx()
        self._set_lstate(sid, "running")
        self._log("=== %s ===" % logical.lstage_by_id(sid).title)

        def done(msg):
            self._set_lstate(sid, "done")
            self._log("OK: %s" % msg)
            self._refresh_kind()

        def fail(msg):
            self._set_lstate(sid, "failed")
            QMessageBox.critical(self, logical.lstage_by_id(sid).title, msg[:1800])

        self._start(lambda: logical.run_lstage(ctx, sid), done, fail)

    def _logical_status(self) -> None:
        if not self._need_valid():
            return
        ctx = self._make_ctx()
        self._start(lambda: logical.logical_status(ctx.ora, ctx.prof), self._show_lstatus)

    def _show_lstatus(self, st: logical.LStatus) -> None:
        lines = ["Role: %s (%s)" % (st.role or "?", st.open_mode or "?"),
                 "SQL Apply state: %s   real-time apply: %s" % (st.state or "not running", st.realtime or "?"),
                 "Applied: %s (SCN %s)   Latest: %s (SCN %s)" % (st.applied_time or "?", st.applied_scn or "?", st.latest_time or "?", st.latest_scn or "?")]
        for k, v in st.lags.items():
            lines.append("%s: %s" % (k, v))
        if st.events:
            lines.append("Last events:")
            lines += ["  %s  %s  %s" % (e[0], e[1] if len(e) > 1 else "", e[2] if len(e) > 2 else "") for e in st.events[:8]]
        lines += ["Problem: " + e for e in st.errors]
        self.lstatus_text.setPlainText("\n".join(lines))

    def _logical_apply(self, start: bool) -> None:
        if not self._need_valid():
            return
        ctx = self._make_ctx()
        self._start(lambda: logical.set_apply(ctx.ora, ctx.prof, start, self._log),
                    lambda msg: self._logical_status())

    def _state_color(self, state):
        colors = COLORS[self.theme.mode]
        return colors[{"done": "ok", "failed": "fail", "running": "accent"}.get(state, "muted")]

    def _recolor_stages(self, _mode):
        for sid, state in list(self.stage_status.items()):
            self._set_stage_state(sid, state)
        for sid, state in list(self.lstage_state.items()):
            self._set_lstate(sid, state)

    def closeEvent(self, e) -> None:  # noqa: N802
        if self.task is not None and not self._close_when_done:
            copying = self.job_panel.isVisible() and self._remembered_job().get("state") == "running"
            text = ("The database copy keeps running on the server. Open DG Builder again to see its progress and to "
                    "finish the last stages." if copying else
                    "A task is still running and will be cancelled. Commands already sent to a server may still finish.")
            if QMessageBox.question(self, "Close DG Builder", text + "\n\nClose now?", QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) != QMessageBox.Yes:
                e.ignore()
                return
        if self.task is not None:                   # asked for the answer above; the task may have ended meanwhile
            self._close_when_done = True
            self._cancel()
            self.statusBar().showMessage("Closing as soon as the current step ends ...")
            e.ignore()
            return
        self.timer.stop()
        self._close_log()
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:  # noqa: BLE001
                pass
        super().closeEvent(e)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("DG Builder")
    fam = pick_font()
    f = QFont(fam, 10)
    app.setFont(f)
    w = MainWindow()
    w.show()
    return app.exec()
