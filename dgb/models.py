"""Profile model, strict validation and JSON persistence.

Every value that can end up in a shell script, an SQL statement, an RMAN script
or a DGMGRL command is validated here against a whitelist. Passwords (SSH and
SYS) are never part of the profile and are never written to disk.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields

from . import util

TRANSPORTS = ("ASYNC", "SYNC", "FASTSYNC")
PROTECTIONS = ("MaxPerformance", "MaxAvailability")
DUP_METHODS = ("image", "backupset", "compressed")
LAYOUTS = ("omf", "convert")
AUTHS = ("password", "key")


@dataclass
class HostCfg:
    label: str = ""
    host: str = ""
    ssh_port: int = 22
    ssh_user: str = "oracle"
    auth: str = "password"
    key_file: str = ""
    run_as: str = ""              # OS user to become with "sudo -n -u"; empty = login user
    oracle_home: str = ""
    oracle_sid: str = ""
    db_unique_name: str = ""
    grid_home: str = ""           # only needed for asmcmd; empty = no ASM checks
    grid_sid: str = "+ASM"
    tns_admin: str = ""           # empty = <ORACLE_HOME>/network/admin
    listener_name: str = "LISTENER"
    listener_port: int = 1521
    listener_home: str = ""       # home that runs the listener; empty = grid_home or oracle_home
    listener_ora: str = ""        # explicit listener.ora path; empty = <listener_home>/network/admin/listener.ora
    manage_listener: bool = True  # False = app prints the entries and waits for you to add them

    def effective_tns_admin(self) -> str:
        return self.tns_admin or (self.oracle_home.rstrip("/") + "/network/admin")

    def effective_listener_home(self) -> str:
        return self.listener_home or self.grid_home or self.oracle_home

    def effective_listener_ora(self) -> str:
        if self.listener_ora:
            return self.listener_ora
        if self.tns_admin and not self.listener_home and not self.grid_home:
            return self.tns_admin.rstrip("/") + "/listener.ora"
        return self.effective_listener_home().rstrip("/") + "/network/admin/listener.ora"


@dataclass
class Profile:
    version: int = 1
    config_name: str = "dgconf"
    primary: HostCfg = field(default_factory=lambda: HostCfg(label="Primary"))
    standby: HostCfg = field(default_factory=lambda: HostCfg(label="Standby"))
    # standby storage
    layout: str = "omf"                 # omf | convert
    data_dest: str = ""                 # omf: db_create_file_dest on the standby
    redo_dest: str = ""                 # omf: db_create_online_log_dest_1 (empty = data_dest)
    fra_dest: str = ""                  # db_recovery_file_dest on the standby
    fra_size: str = ""                  # db_recovery_file_dest_size, e.g. 200G
    control_files: str = ""             # optional comma separated override
    convert_db: list = field(default_factory=list)    # [[from, to], ...]
    convert_log: list = field(default_factory=list)
    # duplicate
    dup_method: str = "backupset"       # image | backupset | compressed
    section_size: str = ""              # e.g. 32G (12.1+ with backupset methods)
    channels: int = 4
    # data guard
    transport: str = "ASYNC"
    protection: str = "MaxPerformance"
    create_srl: bool = True
    flashback_standby: bool = True
    adg_open: bool = False              # open standby read only while applying (needs Active Data Guard license)
    tde_mode: str = "auto"              # auto = copy wallet files; manual = you handled the wallet
    wallet_target: str = ""             # empty = same directory as on the primary
    allow_rac_primary: bool = False
    compare_patches: bool = True
    # how the data is copied
    build_method: str = "duplicate"     # duplicate | restore_service (19c+) | backup_restore (older releases)
    stage_dir: str = ""                 # backup_restore: directory readable AND writable at the same path on both servers
    restore_batch: int = 8              # restore_service/backup_restore: datafiles per resumable batch
    inc_rounds: int = 1                 # backup_restore: incremental roll-forward rounds after the first restore
    # build source: duplicate from the primary (default) or from an existing physical standby
    source_kind: str = "primary"        # primary | standby
    source: HostCfg = field(default_factory=lambda: HostCfg(label="Source standby"))
    net_mbps: int = 0                   # measured/expected throughput primary-or-source -> standby in MB/s (0 = unknown)
    # logical standby (only used by the "Logical standby" tab)
    logical_name: str = ""              # new DB_NAME of the standby after conversion (differs from the primary DB_NAME)
    standby_kind: str = "physical"      # physical | logical (set by the app after the conversion)

    # ---- derived helpers -------------------------------------------------
    @property
    def prim_alias(self) -> str:
        return self.primary.db_unique_name.upper()

    @property
    def stby_alias(self) -> str:
        return self.standby.db_unique_name.upper()

    @property
    def source_alias(self) -> str:
        return self.source.db_unique_name.upper()

    @property
    def use_source(self) -> bool:
        return self.source_kind == "standby"

    @property
    def dup_host(self) -> HostCfg:
        """The host whose database RMAN connects to as TARGET."""
        return self.source if self.use_source else self.primary

    @property
    def dup_alias(self) -> str:
        return self.source_alias if self.use_source else self.prim_alias

    def swap_roles(self) -> None:
        self.primary, self.standby = self.standby, self.primary
        self.primary.label, self.standby.label = "Primary", "Standby"

    # ---- persistence -------------------------------------------------------
    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)

    @staticmethod
    def from_json(text: str) -> "Profile":
        raw = json.loads(text)
        if not isinstance(raw, dict):
            raise ValueError("Profile must be a JSON object")
        p = Profile()
        host_names = {f.name for f in fields(HostCfg)}
        for key in ("primary", "standby", "source"):
            if key in raw and not isinstance(raw[key], dict):
                raise ValueError("%s must be an object" % key)
            if isinstance(raw.get(key), dict):
                setattr(p, key, HostCfg(**{k: v for k, v in raw[key].items() if k in host_names}))
        names = {f.name for f in fields(Profile)}
        for k, v in raw.items():
            if k in names and k not in ("primary", "standby", "source"):
                setattr(p, k, v)
        errors = shape_errors(p)
        if errors:
            raise ValueError("; ".join(errors))
        return p


def shape_errors(p):
    errors = []
    for obj, default, prefix in [(p, Profile(), "Profile")]:
        for f in fields(default):
            value, example = getattr(obj, f.name), getattr(default, f.name)
            if type(value) is not type(example):
                errors.append("%s.%s must be %s" % (prefix, f.name, type(example).__name__))
    for key in ("primary", "standby", "source"):
        host = getattr(p, key)
        if not isinstance(host, HostCfg):
            continue
        default = HostCfg()
        for f in fields(default):
            if type(getattr(host, f.name)) is not type(getattr(default, f.name)):
                errors.append("%s.%s has an invalid type" % (key, f.name))
    for name in ("convert_db", "convert_log"):
        value = getattr(p, name)
        if isinstance(value, list) and any(not isinstance(pair, (list, tuple)) or len(pair) != 2
                                         or any(not isinstance(x, str) for x in pair) for pair in value):
            errors.append("%s must contain pairs of strings" % name)
    if p.version != 1:
        errors.append("Unsupported profile version")
    for obj, prefix, limits in [
        (p, "Profile", {"channels": (1, 64), "restore_batch": (1, 200), "inc_rounds": (0, 10), "net_mbps": (0, 1000000)}),
        *[(getattr(p, key), key, {"ssh_port": (1, 65535), "listener_port": (1, 65535)})
          for key in ("primary", "standby", "source") if isinstance(getattr(p, key), HostCfg)],
    ]:
        for name, (low, high) in limits.items():
            value = getattr(obj, name)
            if type(value) is int and not low <= value <= high:
                errors.append("%s.%s must be between %s and %s" % (prefix, name, low, high))
    choices = {"layout": LAYOUTS, "dup_method": DUP_METHODS, "transport": TRANSPORTS,
               "protection": PROTECTIONS, "build_method": ("duplicate", "restore_service", "backup_restore"),
               "source_kind": ("primary", "standby"), "tde_mode": ("auto", "manual"),
               "standby_kind": ("physical", "logical")}
    for name, options in choices.items():
        if getattr(p, name) not in options:
            errors.append("Unknown %s" % name)
    for key in ("primary", "standby", "source"):
        h = getattr(p, key)
        if isinstance(h, HostCfg) and h.auth not in AUTHS:
            errors.append("Unknown %s authentication method" % key)
    return errors


def _check_host(h: HostCfg, who: str, errs: list[str]) -> None:
    def bad(msg):
        errs.append("%s: %s" % (who, msg))

    if not util.HOST_RE.match(h.host or ""):
        bad("host name/IP is invalid")
    if not (1 <= int(h.ssh_port) <= 65535):
        bad("SSH port out of range")
    if not util.USER_RE.match(h.ssh_user or ""):
        bad("SSH user is invalid")
    if h.run_as and not util.USER_RE.match(h.run_as):
        bad("run-as user is invalid")
    if h.auth not in AUTHS:
        bad("auth must be password or key")
    if h.auth == "key" and not h.key_file:
        bad("key file is required for key authentication")
    if not util.is_fs_path(h.oracle_home or ""):
        bad("ORACLE_HOME must be an absolute path without spaces")
    if not util.SID_RE.match(h.oracle_sid or "") or h.oracle_sid.startswith("+"):
        bad("ORACLE_SID is invalid")
    if not util.DBUNIQ_RE.match(h.db_unique_name or ""):
        bad("DB_UNIQUE_NAME is invalid (letters, digits, underscore; max 30; must start with a letter)")
    if h.grid_home and not util.is_fs_path(h.grid_home):
        bad("GRID_HOME must be an absolute path without spaces")
    if h.grid_sid and not util.SID_RE.match(h.grid_sid):
        bad("grid SID is invalid")
    if h.tns_admin and not util.is_fs_path(h.tns_admin):
        bad("TNS_ADMIN must be an absolute path without spaces")
    if not util.LISTENER_RE.match(h.listener_name or ""):
        bad("listener name is invalid")
    if not (1 <= int(h.listener_port) <= 65535):
        bad("listener port out of range")
    for attr in ("listener_home", "listener_ora"):
        v = getattr(h, attr)
        if v and not util.is_fs_path(v):
            bad("%s must be an absolute path without spaces" % attr)


def validate(p: Profile) -> list[str]:
    """Return a list of human readable errors (empty list = profile is usable)."""
    errs = shape_errors(p)
    if errs:
        return errs
    if not util.CFGNAME_RE.match(p.config_name or ""):
        errs.append("Broker configuration name is invalid")
    _check_host(p.primary, "Primary", errs)
    _check_host(p.standby, "Standby", errs)
    if p.primary.db_unique_name and p.primary.db_unique_name.upper() == p.standby.db_unique_name.upper():
        errs.append("Primary and standby DB_UNIQUE_NAME must be different")
    if p.primary.host and p.primary.host == p.standby.host and p.primary.oracle_home == p.standby.oracle_home:
        errs.append("Primary and standby must not share host and ORACLE_HOME")
    if p.build_method not in ("duplicate", "restore_service", "backup_restore"):
        errs.append("Build method must be duplicate, restore_service or backup_restore")
    if p.build_method != "duplicate" and p.source_kind == "standby":
        errs.append("Build source = standby is only available with the duplicate method")
    if p.build_method == "backup_restore":
        if not util.is_fs_path(p.stage_dir or ""):
            errs.append("Backup staging directory must be an absolute path without spaces, visible on both servers")
        if p.dup_method == "image":
            pass
    if not (1 <= int(p.restore_batch) <= 200):
        errs.append("Restore batch must be between 1 and 200 datafiles")
    if not (0 <= int(p.inc_rounds) <= 10):
        errs.append("Incremental rounds must be between 0 and 10")
    if p.source_kind not in ("primary", "standby"):
        errs.append("Source kind must be primary or standby")
    if p.source_kind == "standby":
        _check_host(p.source, "Source standby", errs)
        names = {p.primary.db_unique_name.upper(), p.standby.db_unique_name.upper()}
        if p.source.db_unique_name and p.source.db_unique_name.upper() in names:
            errs.append("Source standby DB_UNIQUE_NAME must differ from the primary and the new standby")
        if p.source.host == p.standby.host and p.source.oracle_home == p.standby.oracle_home:
            errs.append("Source standby and new standby must not share host and ORACLE_HOME")
    if int(p.net_mbps or 0) < 0 or int(p.net_mbps or 0) > 1000000:
        errs.append("Throughput must be between 0 and 1000000 MB/s")
    if p.layout not in LAYOUTS:
        errs.append("Layout must be omf or convert")
    for attr, label in (("data_dest", "Data destination"), ("redo_dest", "Redo destination"),
                        ("fra_dest", "Recovery area destination")):
        v = getattr(p, attr)
        if v and not util.is_asm_or_fs(v):
            errs.append("%s must be an ASM path (+DG) or an absolute file system path" % label)
    if p.layout == "omf" and not p.data_dest:
        errs.append("Data destination is required for the OMF layout")
    if p.layout == "convert" and not p.convert_db:
        errs.append("At least one datafile convert pair is required for the convert layout")
    if p.fra_dest and not p.fra_size:
        errs.append("Recovery area size is required when a recovery area destination is set")
    if p.fra_size:
        try:
            if util.parse_size(p.fra_size) < 1024 ** 3:
                errs.append("Recovery area size must be at least 1G")
        except ValueError:
            errs.append("Recovery area size is invalid (example: 200G)")
    if p.flashback_standby and not p.fra_dest:
        errs.append("Flashback on the standby needs a recovery area destination")
    for attr, label in (("convert_db", "Datafile"), ("convert_log", "Logfile")):
        for pair in getattr(p, attr):
            if not (isinstance(pair, (list, tuple)) and len(pair) == 2
                    and all(util.is_asm_or_fs(x) for x in pair)):
                errs.append("%s convert pair is invalid: %r" % (label, pair))
    if p.control_files:
        for c in [x.strip() for x in p.control_files.split(",")]:
            if not util.is_asm_or_fs(c):
                errs.append("Control file location is invalid: %s" % c)
    if p.dup_method not in DUP_METHODS:
        errs.append("Duplicate method must be image, backupset or compressed")
    if p.section_size:
        try:
            util.parse_size(p.section_size)
        except ValueError:
            errs.append("Section size is invalid (example: 32G)")
        if p.dup_method == "image":
            errs.append("Section size needs the backupset or compressed method")
    if not (1 <= int(p.channels) <= 64):
        errs.append("Channels must be between 1 and 64")
    if p.transport not in TRANSPORTS:
        errs.append("Transport must be one of %s" % ", ".join(TRANSPORTS))
    if p.protection not in PROTECTIONS:
        errs.append("Protection mode must be one of %s" % ", ".join(PROTECTIONS))
    if p.protection == "MaxAvailability" and p.transport == "ASYNC":
        errs.append("MaxAvailability needs SYNC or FASTSYNC transport")
    if p.standby_kind not in ("physical", "logical"):
        errs.append("Standby kind must be physical or logical")
    if p.logical_name and not util.DBNAME_RE.match(p.logical_name):
        errs.append("Logical standby DB_NAME is invalid (1-8 letters, digits or underscore, starting with a letter)")
    if p.tde_mode not in ("auto", "manual"):
        errs.append("TDE mode must be auto or manual")
    if p.wallet_target and not util.is_fs_path(p.wallet_target):
        errs.append("Wallet target must be an absolute path without spaces")
    return errs


def parse_pairs(text: str) -> list[list[str]]:
    """Parse GUI text 'from = to' (one pair per line) into [[from, to], ...]."""
    out: list[list[str]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        a, _, b = line.partition("=")
        out.append([a.strip(), b.strip()])
    return out


def pairs_to_text(pairs) -> str:
    return "\n".join("%s = %s" % (a, b) for a, b in pairs)
