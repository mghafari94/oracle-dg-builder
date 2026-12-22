"""Collect facts about the primary database (read-only queries)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

from . import util, versions
from .models import HostCfg
from .remote import Ora, Out

PARAMS = (
    "db_unique_name", "db_domain", "compatible", "spfile", "control_files", "db_recovery_file_dest",
    "db_recovery_file_dest_size", "db_create_file_dest", "db_create_online_log_dest_1",
    "db_file_name_convert", "log_file_name_convert", "standby_file_management", "log_archive_config",
    "log_archive_dest_1", "log_archive_dest_2", "log_archive_dest_3", "fal_server", "fal_client",
    "dg_broker_start", "dg_broker_config_file1", "dg_broker_config_file2", "remote_login_passwordfile",
    "cluster_database", "local_listener", "remote_listener", "wallet_root", "tde_configuration",
    "audit_file_dest", "db_block_size", "cpu_count", "sga_target", "sga_max_size", "memory_target",
    "memory_max_target", "db_flashback_retention_target", "undo_tablespace", "db_files", "thread",
    "instance_number",
)

DG_CONFIG_RE = re.compile(r"DG_CONFIG\s*=\s*\(([^)]*)\)", re.I)

# Highest archived / applied log per thread.  Only the current incarnation counts: after a failover (RESETLOGS) the
# views still list the higher sequence numbers of the previous one.
_INCARNATION = "resetlogs_change#=(select resetlogs_change# from v$database)"
MAX_ARCHIVED_SQL = ("select 'DGB|%s|'||thread#||'|'||max(sequence#) from v$archived_log where dest_id=1 and "
                    "standby_dest='NO' and " + _INCARNATION + " group by thread#;")
MAX_APPLIED_SQL = ("select 'DGB|app|'||thread#||'|'||max(sequence#) from v$archived_log where applied='YES' and "
                   + _INCARNATION + " group by thread#;")


@dataclass
class Facts:
    version_str: str = ""
    ver: Tuple[int, int] = (0, 0)
    banner: str = ""
    instance_name: str = ""
    instance_host: str = ""
    instance_status: str = ""
    db_name: str = ""
    dbid: str = ""
    log_mode: str = ""
    force_logging: str = ""
    role: str = ""
    open_mode: str = ""
    protection_mode: str = ""
    flashback_on: str = ""
    cdb: bool = False
    params: Dict[str, str] = field(default_factory=dict)
    df_count: int = 0
    df_total: int = 0
    df_max: int = 0
    df_first: str = ""
    df_dirs: List[str] = field(default_factory=list)
    df_dgs: List[str] = field(default_factory=list)
    lf_first: str = ""
    lf_dirs: List[str] = field(default_factory=list)
    redo: Dict[int, Tuple[int, int, int]] = field(default_factory=dict)   # thread -> (groups, max bytes, max group#)
    srl: Dict[int, Tuple[int, int]] = field(default_factory=dict)        # thread -> (count, max bytes)
    max_group: int = 0
    tde_rows: List[List[str]] = field(default_factory=list)
    tde_ts: int = 0
    tde_cols: int = 0
    arch_week_bytes: int = 0
    fra_limit: int = 0
    fra_used: int = 0
    fb_est: int = 0
    pwusers: int = 0
    dests: List[List[str]] = field(default_factory=list)
    sga_bytes: int = 0

    # ---- helpers ----------------------------------------------------------
    def p(self, name: str, default: str = "") -> str:
        return self.params.get(name, default) or default

    @property
    def enterprise(self) -> bool:
        return "enterprise edition" in self.banner.lower()

    @property
    def asm_primary(self) -> bool:
        return self.df_first.startswith("+")

    @property
    def is_rac(self) -> bool:
        return self.p("cluster_database").upper() == "TRUE"

    @property
    def db_domain(self) -> str:
        return self.p("db_domain")

    @property
    def threads(self) -> List[int]:
        return sorted(self.redo)

    @property
    def supports_backupset_dup(self) -> bool:
        return versions.has(self.ver, "duplicate_backupset")

    @property
    def supports_fastsync(self) -> bool:
        return versions.has(self.ver, "fastsync")

    def tde_root_row(self):
        """The wallet row of the root container (or the only row on 11.2)."""
        rows = self.tde_rows
        if not rows:
            return None
        for r in rows:
            if len(r) >= 5 and r[4] in ("0", "1"):
                return r
        return rows[0]

    def tde_in_use(self) -> bool:
        return self.tde_ts > 0 or self.tde_cols > 0

    def service_name(self, db_unique_name: str) -> str:
        d = self.db_domain
        return db_unique_name + ("." + d if d else "")

    def dg_members(self) -> List[str]:
        """DB_UNIQUE_NAMEs in DG_CONFIG of LOG_ARCHIVE_CONFIG."""
        m = DG_CONFIG_RE.search(self.p("log_archive_config"))
        return [x.strip() for x in m.group(1).split(",") if x.strip()] if m else []

    def daily_archive_bytes(self) -> int:
        return self.arch_week_bytes // 7


def _int(s: str, default: int = 0) -> int:
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return default


def usable_srls(rows: List[List[str]], redo: Dict[int, Tuple[int, int, int]]) -> Dict[int, Tuple[int, int]]:
    """thread -> (count, bytes) from rows of (thread, count, bytes), one row per size.

    Only standby redo logs at least as large as the largest online log can be used, so smaller ones are not counted
    when both kinds exist."""
    out: Dict[int, Tuple[int, int]] = {}
    for thread in {_int(r[0]) for r in rows if len(r) >= 3}:
        sizes = [(_int(r[1]), _int(r[2])) for r in rows if len(r) >= 3 and _int(r[0]) == thread]
        need = redo.get(thread, (0, 0, 0))[1]
        good = [x for x in sizes if x[1] >= need] or sizes
        out[thread] = (sum(n for n, _b in good), max(b for _n, b in good))
    return out


def _parse_ver(f: Facts, out: Out) -> None:
    f.version_str = out.val("version")
    f.ver = util.parse_version(f.version_str)
    f.banner = out.val("banner")
    r = out.first("instance")
    if r and len(r) >= 3:
        f.instance_name, f.instance_host, f.instance_status = r[0], r[1], r[2]


def gather(ora: Ora, h: HostCfg) -> Facts:
    """Run the read-only fact queries on the primary host."""
    f = Facts()
    names = ",".join("'%s'" % n for n in PARAMS)
    # Everything that must be readable, in one SQL*Plus session (a login costs more than the queries).
    out = o = ora.sql(h, """
select 'DGB|version|'||version from v$instance;
select 'DGB|banner|'||banner from v$version where rownum=1;
select 'DGB|instance|'||instance_name||'|'||host_name||'|'||status from v$instance;
select 'DGB|db|'||name||'|'||dbid||'|'||log_mode||'|'||force_logging||'|'||database_role||'|'||open_mode||'|'||protection_mode||'|'||flashback_on from v$database;
select 'DGB|param|'||name||'|'||replace(replace(value,chr(10),' '),chr(13),' ') from v$parameter where name in (%s);
select 'DGB|df|'||count(*)||'|'||nvl(sum(bytes),0)||'|'||nvl(max(bytes),0) from v$datafile;
select 'DGB|df_first|'||name from (select name from v$datafile order by file#) where rownum=1;
select 'DGB|df_dir|'||d from (select distinct substr(name,1,instr(name,'/',-1)-1) d from v$datafile where name not like '+%%') where rownum<=60;
select 'DGB|df_dg|'||d from (select distinct substr(name,1,instr(name,'/')-1) d from v$datafile where name like '+%%');
select 'DGB|lf_first|'||member from (select member from v$logfile where type='ONLINE' order by group#, member) where rownum=1;
select 'DGB|lf_dir|'||d from (select distinct substr(member,1,instr(member,'/',-1)-1) d from v$logfile where member not like '+%%') where rownum<=60;
select 'DGB|redo|'||thread#||'|'||count(*)||'|'||max(bytes)||'|'||max(group#) from v$log group by thread#;
select 'DGB|srl|'||thread#||'|'||count(*)||'|'||max(bytes) from v$standby_log group by thread#, bytes;
select 'DGB|maxgrp|'||nvl(max(g),0) from (select group# g from v$log union all select group# from v$standby_log);
select 'DGB|pwusers|'||count(*) from v$pwfile_users;
select 'DGB|sga|'||nvl(sum(value),0) from v$sga;
""" % names)
    _parse_ver(f, out)
    r = out.first("db")
    if not r or len(r) < 8:
        raise RuntimeError("could not read V$DATABASE on the primary: %s" % out.raw[-400:])
    (f.db_name, f.dbid, f.log_mode, f.force_logging, f.role, f.open_mode,
     f.protection_mode, f.flashback_on) = r[:8]
    for r in o.all("param"):
        if r:
            f.params[r[0]] = "|".join(r[1:])
    r = o.first("df")
    if r and len(r) >= 3:
        f.df_count, f.df_total, f.df_max = _int(r[0]), _int(r[1]), _int(r[2])
    f.df_first = o.val("df_first")
    f.df_dirs = [r[0] for r in o.all("df_dir") if r and r[0]]
    f.df_dgs = [r[0] for r in o.all("df_dg") if r and r[0]]
    f.lf_first = o.val("lf_first")
    f.lf_dirs = [r[0] for r in o.all("lf_dir") if r and r[0]]
    for r in o.all("redo"):
        f.redo[_int(r[0])] = (_int(r[1]), _int(r[2]), _int(r[3]))
    f.srl = usable_srls(o.all("srl"), f.redo)
    f.max_group = _int(o.val("maxgrp"))
    f.pwusers = _int(o.val("pwusers"))
    f.sga_bytes = _int(o.val("sga"))

    # Optional facts, also one session: a statement that fails (views differ between releases) does not stop the next.
    multitenant = f.ver >= (12, 1)
    o = ora.sql(h, ("select 'DGB|cdb|'||cdb from v$database;\n" if multitenant else "") + """
select 'DGB|tde|'||wrl_type||'|'||wrl_parameter||'|'||status||'|'||%s from v$encryption_wallet;
select 'DGB|tde_ts|'||count(*) from v$encrypted_tablespaces;
select 'DGB|tde_cols|'||count(*) from dba_encrypted_columns;
select 'DGB|arch|'||nvl(sum(blocks*block_size),0) from v$archived_log where first_time > sysdate-7 and dest_id=1 and standby_dest='NO';
select 'DGB|fra|'||space_limit||'|'||space_used||'|'||space_reclaimable from v$recovery_file_dest;
select 'DGB|fb|'||estimated_flashback_size from v$flashback_database_log;
select 'DGB|dest|'||dest_id||'|'||status||'|'||target||'|'||destination from v$archive_dest where destination is not null and status<>'INACTIVE';
""" % ("wallet_type||'|'||con_id" if multitenant else "'UNKNOWN'||'|'||'0'"), check=False)
    f.cdb = o.val("cdb").upper() == "YES"
    f.tde_rows = [r for r in o.all("tde") if r]
    f.tde_ts = _int(o.val("tde_ts"))
    f.tde_cols = _int(o.val("tde_cols"))
    f.arch_week_bytes = _int(o.val("arch"))
    r = o.first("fra")
    if r and len(r) >= 2:
        f.fra_limit, f.fra_used = _int(r[0]), _int(r[1])
    f.fb_est = _int(o.val("fb"))
    f.dests = [r for r in o.all("dest") if r]
    return f
