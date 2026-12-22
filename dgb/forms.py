"""The profile form: field lists, tooltips and the widgets that load and store a dataclass."""
from __future__ import annotations

from typing import Dict

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QSpinBox, QToolButton, QVBoxLayout, QWidget)

from .models import AUTHS, DUP_METHODS, LAYOUTS, PROTECTIONS, TRANSPORTS, pairs_to_text, parse_pairs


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
