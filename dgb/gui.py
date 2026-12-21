"""PySide6 desktop application (Windows).  Colours: Oracle red #C74634, deep gray #312D2A."""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
import tempfile
from dataclasses import fields
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QObject, QRectF, QSettings, QSize, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QKeySequence, QPainter, QPen, QPixmap, QBrush, QShortcut
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
                               QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
                               QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox,
                               QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QToolButton, QVBoxLayout, QWidget)

from . import __version__, detect, logical, monitor, prechecks, protection, util, workflow
from .models import (AUTHS, DUP_METHODS, LAYOUTS, PROTECTIONS, TRANSPORTS, HostCfg, Profile, pairs_to_text,
                     parse_pairs, validate)
from .remote import Ora
from . import job as jobmod
from .transport import Cancelled, SshTransport, Transport

RED = "#C74634"
RED_DARK = "#A63A2B"
GRAY = "#312D2A"
BG = "#F6F4F2"
CARD = "#FFFFFF"
LINE = "#DDD8D3"
LEVEL_COLORS = {"OK": "#2E7D32", "INFO": "#5F6B73", "WARN": "#B26A00", "FAIL": "#B3261E"}

from . import icons
from .theme import COLORS, ThemeController, stylesheet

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
    done = Signal(object)
    failed = Signal(str)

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
                          "Detached RMAN jobs continue; run stage 4 to re-attach or use Abort duplicate job.")
        except Exception as e:
            self._log(traceback.format_exc())
            self.error = str(e)



class NoWheelSpinBox(QSpinBox):
    """A spin box that ignores the mouse wheel unless it has keyboard focus (scrolling a form must not change values)."""

    def __init__(self, *a):
        super().__init__(*a)
        self.setFocusPolicy(Qt.StrongFocus)

    def wheelEvent(self, e) -> None:  # noqa: N802
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class NoWheelComboBox(QComboBox):
    """Same for drop-down lists: the wheel over an unfocused list must scroll the page, not change the choice."""

    def __init__(self, *a):
        super().__init__(*a)
        self.setFocusPolicy(Qt.StrongFocus)

    def wheelEvent(self, e) -> None:  # noqa: N802
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


# ----------------------------------------------------------------------------- form helpers
HOST_FIELDS = [
    ("host", "Host name / IP", "text"), ("ssh_port", "SSH port", "int"), ("ssh_user", "SSH user", "text"),
    ("auth", "SSH authentication", "choice:" + ",".join(AUTHS)), ("key_file", "SSH key file", "file"),
    ("run_as", "Run as (sudo -n -u), optional", "text"),
    ("oracle_home", "ORACLE_HOME", "text"), ("oracle_sid", "ORACLE_SID", "text"),
    ("db_unique_name", "DB_UNIQUE_NAME", "text"),
    ("grid_home", "GRID_HOME (for asmcmd), optional", "text"), ("tns_admin", "TNS_ADMIN, optional", "text"),
    ("listener_name", "Listener name", "text"), ("listener_port", "Listener port", "int"),
    ("listener_home", "Listener home, optional", "text"), ("listener_ora", "listener.ora path, optional", "text"),
    ("manage_listener", "Edit listener.ora automatically", "bool"),
]

PROFILE_FIELDS = {
    "storage": [
        ("layout", "File layout", "choice:" + ",".join(LAYOUTS)),
        ("data_dest", "Data destination (+DG or /path)", "text"),
        ("redo_dest", "Redo destination, optional", "text"),
        ("fra_dest", "Recovery area (+DG or /path)", "text"),
        ("fra_size", "Recovery area size (e.g. 200G)", "text"),
        ("control_files", "Control files, optional (comma separated)", "text"),
        ("convert_db", "Datafile convert pairs (from = to, one per line)", "pairs"),
        ("convert_log", "Logfile convert pairs, optional", "pairs"),
    ],
    "duplicate": [
        ("dup_method", "Duplicate method", "choice:" + ",".join(DUP_METHODS)),
        ("section_size", "Section size (e.g. 32G), optional", "text"),
        ("channels", "Channels per side", "int"),
        ("build_method", "Build method", "choice:duplicate,restore_service,backup_restore"),
        ("stage_dir", "backup_restore: shared staging directory", "text"),
        ("restore_batch", "restore methods: datafiles per resumable batch", "int"),
        ("inc_rounds", "backup_restore: incremental rounds", "int0"),
        ("source_kind", "Build source (duplicate method only)", "choice:primary,standby"),
        ("net_mbps", "Expected throughput in MB/s, 0 = unknown (planner)", "int0"),
    ],
    "dg": [
        ("config_name", "Broker configuration name", "text"),
        ("transport", "Redo transport", "choice:" + ",".join(TRANSPORTS)),
        ("protection", "Protection mode", "choice:" + ",".join(PROTECTIONS)),
        ("create_srl", "Create standby redo logs", "bool"),
        ("flashback_standby", "Enable Flashback Database on the standby", "bool"),
        ("adg_open", "Open standby read only (needs Active Data Guard licence)", "bool"),
        ("tde_mode", "TDE wallet", "choice:auto,manual"),
        ("wallet_target", "Wallet directory on standby, optional", "text"),
        ("allow_rac_primary", "Allow RAC primary (single-instance standby)", "bool"),
        ("compare_patches", "Compare patch lists (slower)", "bool"),
    ],
}


ADVANCED = {
    "host": {"ssh_port", "auth", "key_file", "run_as", "grid_home", "tns_admin", "listener_name", "listener_home",
             "listener_ora", "manage_listener"},
    "storage": {"redo_dest", "control_files", "convert_db", "convert_log"},
    "duplicate": {"section_size", "stage_dir", "restore_batch", "inc_rounds", "net_mbps"},
    "dg": {"tde_mode", "wallet_target", "allow_rac_primary", "compare_patches"},
}


FIELD_TIPS = {
    "host": "Server name or IP address that DG Builder connects to over SSH. Example: 192.168.70.101",
    "ssh_port": "SSH port of the server. The default is 22.",
    "ssh_user": "Operating-system user for the SSH login. root works: Oracle commands then run as the Oracle owner through sudo.",
    "auth": "How DG Builder logs in over SSH: with a password or with a private key file.",
    "key_file": "Private key file for key-based SSH login. The key passphrase, if any, goes into the SSH password box at the top.",
    "run_as": "Optional OS user for Oracle commands (sudo -n -u <user>). Needed when you log in as root or another user. Detect fills it in.",
    "oracle_home": "ORACLE_HOME of the database software on this server. Example: /u01/app/oracle/product/19.0.0/dbhome_1",
    "oracle_sid": "ORACLE_SID of the instance on this server. On a new standby this is the name the instance will get.",
    "db_unique_name": "DB_UNIQUE_NAME. It must differ between the primary and the standby. Example: orcl and orcl2.",
    "grid_home": "Optional. GRID_HOME, needed for asmcmd when the database uses ASM.",
    "tns_admin": "Optional. TNS_ADMIN directory if tnsnames.ora and listener.ora are not in ORACLE_HOME/network/admin.",
    "listener_name": "Name of the listener that serves this database. The default is LISTENER.",
    "listener_port": "TCP port the listener listens on. The default is 1521; Detect reads the real port from the server.",
    "listener_home": "Optional. ORACLE_HOME of the listener when it runs from another home (for example the Grid home).",
    "listener_ora": "Optional. Full path of listener.ora if it is not in the default place.",
    "manage_listener": "Let DG Builder add the static listener entry it needs between '# DGB BEGIN' and '# DGB END' markers.",
    "layout": "How datafiles are placed on the standby: omf (ASM or Oracle Managed Files) or convert (file system with name conversion).",
    "data_dest": "Where the standby datafiles go: an ASM disk group such as +DATA, or a directory such as /u01/oradata.",
    "redo_dest": "Optional. Separate location for online redo logs on the standby.",
    "fra_dest": "Fast recovery area of the standby: a disk group such as +FRA or a directory.",
    "fra_size": "Size of the recovery area, for example 200G.",
    "control_files": "Optional. Control file locations on the standby, separated by commas.",
    "convert_db": "Datafile path conversion, one pair per line: primary path = standby path.",
    "convert_log": "Optional. Redo log path conversion, one pair per line: primary path = standby path.",
    "dup_method": "RMAN method: backupset sends compressed backup sets (12.1+), image sends image copies.",
    "section_size": "Optional. Splits big datafiles into sections so several channels copy one file, for example 32G.",
    "channels": "Number of parallel RMAN channels on each side. Detect proposes a value from the CPU count.",
    "build_method": "duplicate = RMAN DUPLICATE; restore_service = RESTORE FROM SERVICE (19c and later); backup_restore = backup and incremental rounds.",
    "stage_dir": "Shared directory both servers can reach. Only used by the backup_restore method.",
    "restore_batch": "How many datafiles one resumable restore batch handles.",
    "inc_rounds": "Number of incremental catch-up rounds for the backup_restore method.",
    "source_kind": "Where the copy is taken from: the primary, or an existing standby to spare the primary.",
    "net_mbps": "Expected network throughput in MB per second for the time estimate. 0 means unknown.",
    "config_name": "Name of the Data Guard broker configuration. Example: dgconf",
    "transport": "Redo transport: ASYNC (best performance), SYNC or FASTSYNC (no data loss, needs a fast link).",
    "protection": "Data Guard protection mode: MaxPerformance, MaxAvailability or MaxProtection.",
    "create_srl": "Create standby redo logs on both databases. Needed for real-time apply and for SYNC transport.",
    "flashback_standby": "Turn on Flashback Database on the standby. Needs a recovery area.",
    "adg_open": "Open the standby read only while it applies redo. Needs the Active Data Guard licence.",
    "tde_mode": "auto copies the TDE wallet when the primary uses encryption; manual leaves the wallet to you.",
    "wallet_target": "Optional. Directory for the TDE wallet on the standby.",
    "allow_rac_primary": "Allow a RAC primary. The standby is still a single instance.",
    "compare_patches": "Compare the patch lists of both homes during Pre-flight. Slower.",
}


class FormBlock:
    """Labelled widgets bound to attributes of a dataclass instance.

    Each field is a small label above its widget, laid out in a grid of ``columns``.  Fields listed in ``advanced``
    sit behind a collapsible "Advanced" row, so a card shows only what is normally needed."""

    def __init__(self, spec, parent_layout: QVBoxLayout, columns: int = 2, advanced=()):
        self.w: Dict[str, QWidget] = {}
        self.kind: Dict[str, str] = {}
        self.columns = columns
        self.main_grid = QGridLayout()
        self.adv_grid = QGridLayout()
        for g in (self.main_grid, self.adv_grid):
            g.setHorizontalSpacing(14)
            g.setVerticalSpacing(10)
            for c in range(columns):
                g.setColumnStretch(c, 1)
        self._pos = {id(self.main_grid): 0, id(self.adv_grid): 0}
        n_adv = 0
        for attr, label, kind in spec:
            self.kind[attr] = kind
            is_adv = attr in advanced
            n_adv += is_adv
            w = self._make(attr, label, kind)
            self.w[attr] = w
            self._place(self.adv_grid if is_adv else self.main_grid, w, label, kind, attr)
        parent_layout.addLayout(self.main_grid)
        self.adv_toggle = None
        if n_adv:
            self.adv_toggle = QToolButton()
            self.adv_toggle.setObjectName("disclosure")
            self.adv_toggle.setCheckable(True)
            self.adv_toggle.setCursor(Qt.PointingHandCursor)
            self.adv_holder = QWidget()
            self.adv_holder.setLayout(self.adv_grid)
            self.adv_holder.setVisible(False)

            def toggled(on: bool, n=n_adv) -> None:
                self.adv_holder.setVisible(on)
                self.adv_toggle.setText(("\u25BE Hide advanced" if on else "\u25B8 Advanced (%d)" % n))
            self.adv_toggle.toggled.connect(toggled)
            toggled(False)
            parent_layout.addWidget(self.adv_toggle, 0, Qt.AlignLeft)
            parent_layout.addWidget(self.adv_holder)

    def _place(self, grid: QGridLayout, w: QWidget, label: str, kind: str, attr: str = "") -> None:
        pos = self._pos[id(grid)]
        wide = kind in ("bool", "pairs") or kind == "file"
        span = self.columns if kind in ("bool", "pairs") else 1
        if span > 1 and pos % self.columns:
            pos += self.columns - pos % self.columns
        cell = QWidget()
        cv = QVBoxLayout(cell)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(3)
        if kind != "bool":
            lab = QLabel(label)
            lab.setObjectName("field_label")
            lab.setWordWrap(True)
            lab.setToolTip(FIELD_TIPS.get(attr, label))
            cv.addWidget(lab)
        cv.addWidget(w)
        grid.addWidget(cell, pos // self.columns, pos % self.columns, 1, span)
        self._pos[id(grid)] = pos + span
        del wide

    def _make(self, attr: str, label: str, kind: str) -> QWidget:
        if kind == "text":
            w: QWidget = QLineEdit()
            w.setAccessibleName(label)
        elif kind == "int":
            w = NoWheelSpinBox()
            w.setRange(1, 65535)
        elif kind == "int0":
            w = NoWheelSpinBox()
            w.setRange(0, 1000000)
        elif kind == "bool":
            w = QCheckBox(label)
        elif kind.startswith("choice:"):
            w = NoWheelComboBox()
            w.addItems(kind.split(":", 1)[1].split(","))
        elif kind == "file":
            holder = QWidget()
            hl = QHBoxLayout(holder)
            hl.setContentsMargins(0, 0, 0, 0)
            edit = QLineEdit()
            btn = QPushButton("...")
            btn.setFixedWidth(44)
            btn.clicked.connect(lambda _=False, e=edit: self._browse(e))
            hl.addWidget(edit)
            hl.addWidget(btn)
            holder.edit = edit  # type: ignore[attr-defined]
            w = holder
        elif kind == "pairs":
            w = QPlainTextEdit()
            w.setFixedHeight(64)
            w.setPlaceholderText("/u01/oradata/PRIM = /u01/oradata/STBY")
        else:
            raise ValueError(kind)
        tip = FIELD_TIPS.get(attr, label)
        w.setToolTip(tip)
        if kind == "file":
            w.edit.setToolTip(tip)
        if isinstance(w, QSpinBox):
            limits = {"channels": (1, 64), "restore_batch": (1, 200), "inc_rounds": (0, 10)}
            if attr in limits:
                w.setRange(*limits[attr])
        return w

    @staticmethod
    def _browse(edit: QLineEdit) -> None:
        p, _ = QFileDialog.getOpenFileName(None, "Select SSH private key")
        if p:
            edit.setText(p)

    def load(self, obj) -> None:
        for attr, w in self.w.items():
            v = getattr(obj, attr)
            k = self.kind[attr]
            if k == "text":
                w.setText(str(v))
            elif k in ("int", "int0"):
                w.setValue(int(v))
            elif k == "bool":
                w.setChecked(bool(v))
            elif k.startswith("choice:"):
                w.setCurrentText(str(v))
            elif k == "file":
                w.edit.setText(str(v))
            elif k == "pairs":
                w.setPlainText(pairs_to_text(v))

    def store(self, obj) -> None:
        for attr, w in self.w.items():
            k = self.kind[attr]
            if k == "text":
                v = w.text().strip()
            elif k in ("int", "int0"):
                v = w.value()
            elif k == "bool":
                v = w.isChecked()
            elif k.startswith("choice:"):
                v = w.currentText()
            elif k == "file":
                v = w.edit.text().strip()
            else:
                v = parse_pairs(w.toPlainText())
            setattr(obj, attr, v)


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
        self.setWindowTitle("DG Builder - Oracle Data Guard standby builder   v%s" % __version__)
        self.setWindowIcon(make_icon())
        self.resize(1240, 880)
        self.setMinimumSize(1000, 700)
        self.prof = Profile()
        self.report: Optional[prechecks.Report] = None
        self.facts = None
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
        self._transport_factory = transport_factory or self._ssh_factory
        self.sleep_fn: Callable[[float], None] = time.sleep
        self.logfile = os.path.join(app_dir(), "dgbuilder-%s.log" % time.strftime("%Y%m%d"))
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
    NAV_ICONS = None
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
        self.btn_abort = QPushButton("Abort duplicate job")
        self.btn_abort.setObjectName("danger")
        self.btn_abort.setToolTip("Stops the detached RMAN duplicate on the server (only needed after Cancel)")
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
        self.facts = None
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
            with open(self.logfile, "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), line))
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
        ctx = workflow.Ctx(prof=prof, ora=ora, tr=self.transport, secret=self.sys_pw.text(), log=self._log,
                           confirm=self.bridge.confirm, facts=None,
                           sleep=self.sleep_fn)
        return ctx

    def _busy(self, on: bool) -> None:
        if on:
            controls = self.findChildren(QPushButton) + self.findChildren(QLineEdit) + self.findChildren(QComboBox) + self.findChildren(QSpinBox) + self.findChildren(QCheckBox)
            controls += [w for w in self.findChildren(QPlainTextEdit) if not w.isReadOnly()]
            self._enabled_before = [(w, w.isEnabled()) for w in controls if w is not self.btn_cancel]
            for w, _enabled in self._enabled_before:
                w.setEnabled(False)
        else:
            for w, enabled in getattr(self, "_enabled_before", []):
                w.setEnabled(enabled)
        self.btn_cancel.setEnabled(on)
        self.statusBar().showMessage("Working ..." if on else "Ready")

    def _start(self, fn, on_done, on_fail=None) -> None:
        if self.task is not None:
            return
        self.bridge.cancelled.clear()
        self._task_secrets = tuple(self._secrets())
        self._callbacks = (on_done, on_fail)
        self._busy(True)
        self.task = Task(fn, self._log)
        self.task.finished.connect(self._task_finished)
        self.task.start()

    @Slot()
    def _task_finished(self) -> None:
        task = self.task
        self.task = None
        self._busy(False)
        on_done, on_fail = self._callbacks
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
        r = QMessageBox.question(self, "Abort duplicate job",
                                 "Stop the detached RMAN duplicate job on %s?\nThe half-built standby must then be "
                                 "cleaned up by hand." % prof.dup_host.host, QMessageBox.Yes | QMessageBox.No,
                                 QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        ctx = self._make_ctx()

        def work():
            return jobmod.abort(ctx.ora, ctx.prof.dup_host, workflow.job_name(ctx.prof))

        def done(res):
            self._log("Duplicate job %s" % ("was stopped" if res else "is not running"))

        self._start(work, done)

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
            hosts = [ctx.prof.primary, ctx.prof.standby] + ([ctx.prof.source] if ctx.prof.use_source else [])
            for h in hosts:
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

    def _show_report(self, rep: prechecks.Report) -> None:
        self.report = rep
        self.facts = rep.facts
        t = self.pre_table
        self.pre_empty.hide()
        t.show()
        t.setRowCount(len(rep.checks))
        for i, c in enumerate(rep.checks):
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
            self.facts = ctx.facts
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

        def work():
            ctx.need_secret()
            rep = prechecks.run_prechecks(ctx.ora, ctx.prof, ctx.secret, self._log)
            if rep.blocked:
                raise workflow.StageError("Pre-flight blocked the build: " + "; ".join(
                    c.title + ": " + c.detail for c in rep.checks if c.level == "FAIL"))
            ctx.facts = rep.facts
            for sid in ids:
                self.bridge.log.emit("=== %s ===" % workflow.stage_by_id(sid).title)
                self._set_state_threadsafe(sid, "running")
                try:
                    msg = workflow.run_stage(ctx, sid)
                except Exception:
                    self._set_state_threadsafe(sid, "failed")
                    raise
                self._set_state_threadsafe(sid, "done")
                self._log("OK: %s" % msg)
            return "all stages finished"

        def done(msg):
            self.facts = ctx.facts
            QMessageBox.information(self, "Build", "All stages finished.\nOpen the Monitor tab to watch the standby.")

        self._start(work, done)

    def _set_state_threadsafe(self, sid: str, state: str) -> None:
        self.bridge.state.emit(sid, state)

    # ---- monitor ----------------------------------------------------------------
    def _logical_guard(self) -> bool:
        if self.prof.standby_kind == "logical":
            QMessageBox.information(self, "Logical standby", "The standby is a logical standby. It is not in the broker "
                                    "configuration; use the Logical standby tab.")
            return True
        return False

    def _refresh_monitor(self) -> None:
        self._store_ui_to_profile()
        if self._logical_guard():
            return
        if not self._need_valid():
            return
        if not self.sys_pw.text():
            QMessageBox.information(self, "SYS password", "Enter the SYS password in the top bar.")
            return
        ctx = self._make_ctx()
        self._start(lambda: monitor.take_snapshot(ctx.ora, ctx.prof, ctx.secret), self._show_snapshot,
                    lambda m: self.statusBar().showMessage("Monitor failed: %s" % m[:120]))

    def _auto_refresh(self) -> None:
        if self.task is None:
            self._refresh_monitor()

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
        if self._logical_guard():
            return
        if not self._need_valid() or not self.sys_pw.text():
            QMessageBox.information(self, "SYS password", "Enter the SYS password in the top bar.")
            return
        ctx = self._make_ctx()
        self._start(lambda: monitor.validate_switchover(ctx.ora, ctx.prof, ctx.secret),
                    lambda text: self.role_text.setPlainText(text))

    def _role_action(self, what: str) -> None:
        if self._logical_guard():
            return
        if not self._need_valid() or not self.sys_pw.text():
            QMessageBox.information(self, "SYS password", "Enter the SYS password in the top bar.")
            return
        prof = self.prof
        target = {"switchover": prof.standby.db_unique_name, "failover": prof.standby.db_unique_name,
                  "reinstate": prof.standby.db_unique_name}[what]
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
                self.facts = None
                self.report = None
            self._load_profile_to_ui() if what != "reinstate" else None
            self.role_text.appendPlainText("%s finished. Roles in the profile are now: primary=%s standby=%s" % (
                what, self.prof.primary.db_unique_name, self.prof.standby.db_unique_name))
            QMessageBox.information(self, what.capitalize(), "%s finished. Save the profile to keep the new roles." % what.capitalize())

        self._start(work, done)

    # ---- protection mode ------------------------------------------------------------
    def _prot_ready(self) -> bool:
        if self._logical_guard():
            return False
        if not self._need_valid():
            return False
        if not self.sys_pw.text():
            QMessageBox.information(self, "SYS password", "Enter the SYS password in the top bar.")
            return False
        return True

    def _prot_xpt_value(self) -> Optional[str]:
        v = self.prot_xpt.currentText()
        return None if v == "automatic" else v

    def _show_prot_state(self, st: protection.ProtState) -> None:
        self.prot_current.setText("Current mode: %s   (V$DATABASE: %s, level %s)   LogXptMode standby: %s   "
                                  "broker: %s   standby redo logs: standby %s, primary %s" % (
                                      st.mode or "unknown", st.db_mode or "?", st.level or "?", st.xpt_standby or "?",
                                      st.cfg_status or "?", st.srl_standby, st.srl_primary))

    def _prot_read(self) -> None:
        if not self._prot_ready():
            return
        ctx = self._make_ctx()
        self._start(lambda: protection.read_state(ctx.ora, ctx.prof, ctx.secret), self._show_prot_state)

    def _prot_preview(self) -> None:
        if not self._prot_ready():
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
        if not self._prot_ready():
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
            return protection.apply_mode(ctx.ora, ctx.prof, ctx.secret, target, self._log, sleep=self.sleep_fn, xpt=xpt)

        def done(st):
            self._show_prot_state(st)
            self._load_profile_to_ui()
            self.role_text.appendPlainText("Protection mode is now %s. Save the profile to keep transport %s." % (st.mode, self.prof.transport))

        def fail(msg):
            self.role_text.appendPlainText("FAILED: " + msg)
            QMessageBox.critical(self, "Protection mode", msg[:1800])

        self._start(work, done, fail)

    # ---- logical standby ---------------------------------------------------------------
    def _logical_ready(self, need_name: bool = True) -> bool:
        if not self._need_valid():
            return False
        if not self.sys_pw.text():
            QMessageBox.information(self, "SYS password", "Enter the SYS password in the top bar.")
            return False
        return True

    def _logical_check(self) -> None:
        if not self._logical_ready():
            return
        ctx = self._make_ctx()
        self._log("=== Logical standby readiness ===")
        self._start(lambda: logical.readiness(ctx), self._show_lchecks)

    def _show_lchecks(self, checks) -> None:
        t = self.lcheck_table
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
        if not self._logical_ready():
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
        if self.task is not None:
            self._cancel()
            self.statusBar().showMessage("Cancelling local work. Wait for it to finish, then close again; detached jobs continue.")
            e.ignore()
            return
        self.timer.stop()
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
