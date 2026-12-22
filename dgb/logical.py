"""Logical standby: convert the physical standby built by DG Builder into a logical standby (SQL Apply).

Procedure (Oracle Data Guard Concepts and Administration, "Creating a Logical Standby Database"):
  1. stop Redo Apply on the physical standby,
  2. build the LogMiner dictionary in the redo of the primary (DBMS_LOGSTDBY.BUILD),
  3. ALTER DATABASE RECOVER TO LOGICAL STANDBY <new db_name> on the standby, restart it in MOUNT,
  4. ALTER DATABASE OPEN RESETLOGS and ALTER DATABASE START LOGICAL STANDBY APPLY IMMEDIATE.

The standby is NOT physical any more afterwards (DB_NAME and DBID change).  Redo transport to it keeps using the
destination that the broker created, which is preserved when the standby is removed from the broker.  The broker is
not used for the logical standby by this application.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Tuple

from . import util
from .models import Profile, validate
from .remote import Ora
from .workflow import Ctx, Stage, StageError, _check_dgmgrl, broker_status, dgmgrl_script

ORACLE_USERS = ("SYS", "SYSTEM", "OUTLN", "DBSNMP", "XDB", "MDSYS", "CTXSYS", "ORDSYS", "ORDDATA", "ORDPLUGINS",
                "SI_INFORMTN_SCHEMA", "WMSYS", "LBACSYS", "DVSYS", "DVF", "AUDSYS", "OJVMSYS", "APPQOSSYS", "GSMADMIN_INTERNAL",
                "DIP", "ANONYMOUS", "EXFSYS", "OLAPSYS", "SYSMAN", "TSMSYS", "DMSYS")


@dataclass
class LCheck:
    level: str       # OK INFO WARN FAIL
    title: str
    detail: str = ""


@dataclass
class LStatus:
    role: str = ""
    open_mode: str = ""
    state: str = ""
    realtime: str = ""
    applied_time: str = ""
    latest_time: str = ""
    applied_scn: str = ""
    latest_scn: str = ""
    lags: dict = field(default_factory=dict)
    events: List[List[str]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def _owner_filter(ver: Tuple[int, int]) -> str:
    if ver >= (12, 1):
        return "owner in (select username from dba_users where oracle_maintained='N')"
    return "owner not in (%s)" % ",".join("'%s'" % u for u in ORACLE_USERS)


def _dest_for(prof: Profile, text: str) -> bool:
    return prof.standby.db_unique_name.lower() in text.lower()


def readiness(ctx: Ctx) -> List[LCheck]:
    prof, ora = ctx.prof, ctx.ora
    P, S = prof.primary, prof.standby
    out: List[LCheck] = []

    def add(level: str, title: str, detail: str = "") -> None:
        out.append(LCheck(level, title, detail))

    errs = validate(prof)
    if errs:
        add("FAIL", "Profile is not valid", "; ".join(errs))
        return out
    if not prof.logical_name:
        add("FAIL", "Logical standby DB_NAME is empty", "Enter the new DB_NAME of the logical standby (it must differ from the primary DB_NAME).")
    if prof.standby_kind == "logical":
        add("INFO", "The profile already marks the standby as logical", "Use the status panel; the conversion stages are not needed.")
    secret_err = util.check_secret(ctx.secret)
    if secret_err:
        add("FAIL", "SYS password", secret_err)

    f = ctx.need_facts(refresh=True)
    if f.db_name and prof.logical_name and f.db_name.upper() == prof.logical_name.upper():
        add("FAIL", "Logical DB_NAME equals the primary DB_NAME", "ALTER DATABASE RECOVER TO LOGICAL STANDBY needs a different name.")
    if f.role != "PRIMARY":
        add("FAIL", "Primary role is %s" % f.role, "Expected PRIMARY.")
    if f.log_mode != "ARCHIVELOG":
        add("FAIL", "Primary is not in ARCHIVELOG mode")
    if not f.enterprise:
        add("INFO", "Not Enterprise Edition", "SQL Apply works on other editions, but this tool targets EE.")
    po = ora.sql(P, """
select 'DGB|prim|'||database_role||'|'||log_mode||'|'||protection_mode||'|'||supplemental_log_data_min||'|'||supplemental_log_data_pk||'|'||supplemental_log_data_ui from v$database;
select 'DGB|version|'||version from v$instance;
""", check=False)
    r = po.first("prim") or []
    ver = util.parse_version(po.val("version"))
    if len(r) >= 6:
        if r[2] != "MAXIMUM PERFORMANCE":
            add("FAIL", "Primary protection mode is %s" % r[2],
                "Removing the only standby from the broker needs MaxPerformance. Use the Role change tab, protection mode, first.")
        else:
            add("OK", "Primary protection mode is MAXIMUM PERFORMANCE")
        supp = "minimal=%s PK=%s UI=%s" % (r[3], r[4], r[5])
        add("INFO", "Supplemental logging on the primary: %s" % supp, "DBMS_LOGSTDBY.BUILD enables what SQL Apply needs.")
    else:
        add("FAIL", "Could not read V$DATABASE on the primary")

    flt = _owner_filter(ver)
    uo = ora.sql(P, "select 'DGB|unsup|'||owner||'|'||count(distinct table_name) from dba_logstdby_unsupported where %s group by owner;" % flt, check=False)
    rows = uo.all("unsup")
    if uo.errors():
        add("WARN", "Could not read DBA_LOGSTDBY_UNSUPPORTED", "; ".join(uo.errors()))
    elif rows:
        total = sum(int(x[1]) for x in rows if len(x) > 1)
        add("WARN", "%d table(s) in application schemas are not supported by SQL Apply" % total,
            "Not replicated: " + ", ".join("%s (%s)" % (x[0], x[1]) for x in rows[:10]) +
            ". Query DBA_LOGSTDBY_UNSUPPORTED for the columns.")
    else:
        add("OK", "No unsupported tables in application schemas")
    no = ora.sql(P, "select 'DGB|nouniq|'||owner||'|'||count(*) from dba_logstdby_not_unique where bad_column='Y' and (owner, table_name) not in "
                 "(select owner, table_name from dba_logstdby_unsupported) and %s group by owner;" % flt, check=False)
    rows = no.all("nouniq")
    if rows:
        total = sum(int(x[1]) for x in rows if len(x) > 1)
        add("WARN", "%d table(s) have no unique row identifier" % total,
            "SQL Apply must match whole rows, which is slow. Consider a disabled RELY primary key: " +
            ", ".join("%s (%s)" % (x[0], x[1]) for x in rows[:10]))
    if f.cdb:
        add("WARN", "The primary is a multitenant CDB", "Logical standby of a CDB has restrictions; verify the documentation for your release first.")

    so = ora.sql(S, """
select 'DGB|srole|'||database_role||'|'||open_mode from v$database;
select 'DGB|param|'||name||'|'||value from v$parameter where name in ('spfile','db_recovery_file_dest','dg_broker_start');
select 'DGB|ssrl|'||count(*) from v$standby_log;
""", check=False)
    r = so.first("srole") or []
    if not r:
        add("FAIL", "Could not read V$DATABASE on the standby", "; ".join(so.errors()) or "is the instance mounted?")
    elif r[0] == "LOGICAL STANDBY":
        add("INFO", "The standby is already a LOGICAL STANDBY", "Stages 1-3 are skipped automatically where possible.")
    elif r[0] != "PHYSICAL STANDBY":
        add("FAIL", "Standby role is %s" % r[0], "Expected PHYSICAL STANDBY.")
    else:
        add("OK", "Standby is a physical standby (%s)" % r[1])
    sp = {x[0]: x[1] if len(x) > 1 else "" for x in so.all("param")}
    if not sp.get("spfile"):
        add("FAIL", "The standby does not use an spfile", "DB_NAME must be updated by the conversion in the spfile.")
    if not sp.get("db_recovery_file_dest"):
        add("FAIL", "The standby has no recovery area (db_recovery_file_dest)",
            "This tool relies on the recovery area for archived logs of every kind. Configure the LOG_ARCHIVE_DEST_n of the logical standby by hand first.")
    else:
        add("OK", "Standby recovery area is %s" % sp["db_recovery_file_dest"])

    do = ora.sql(P, "select 'DGB|ldest|'||name||'|'||value from v$parameter where regexp_like(name,'^log_archive_dest_[0-9]+$') and value is not null;", check=False)
    local = [x for x in do.all("ldest") if len(x) > 1 and re.search(r"location\s*=", x[1], re.I) and "use_db_recovery_file_dest" not in x[1].lower()]
    if local:
        add("WARN", "Explicit local archive destination on the primary", "Make sure one local destination is valid for ALL log file types; found: " +
            "; ".join("%s=%s" % (x[0], x[1]) for x in local[:3]))
    if not f.p("db_recovery_file_dest"):
        add("FAIL", "The primary has no recovery area (db_recovery_file_dest)", "Configure LOG_ARCHIVE_DEST_n for STANDBY_LOGFILES by hand first.")

    if not util.check_secret(ctx.secret):
        o = ora.script(P, dgmgrl_script(prof.prim_alias, ["show configuration;"]), secret=ctx.secret, timeout=120)
        status, members = broker_status(o.raw)
        names = {m[0].upper() for m in members}
        if "ORA-01017" in o.raw:
            add("FAIL", "DGMGRL login as SYS failed", "Check the SYS password.")
        elif S.db_unique_name.upper() in names:
            if ver < (12, 1):
                add("FAIL", "Oracle %d.%d: REMOVE DATABASE ... PRESERVE DESTINATIONS is not verified" % ver,
                    "Remove the standby from the broker by hand and keep the redo transport destination, then continue with stage 2.")
            else:
                add("INFO", "The standby is a broker member", "Stage 1 removes it with PRESERVE DESTINATIONS and stops Redo Apply.")
        else:
            add("INFO", "The standby is not in a broker configuration", "Stage 1 only stops Redo Apply.")
    add("INFO", "The conversion is one-way",
        "The standby stops being physical: DB_NAME and DBID change. Going back means building a new physical standby. "
        "Take a full backup of the logical standby after SQL Apply has started.")
    return out


def blocked(checks: List[LCheck]) -> bool:
    return any(c.level == "FAIL" for c in checks)


# ============================================================================ helpers
def _role(ctx: Ctx) -> Tuple[str, str]:
    o = ctx.ora.sql(ctx.prof.standby, "select 'DGB|srole|'||database_role||'|'||open_mode from v$database;", check=False)
    r = o.first("srole") or []
    return (r[0] if r else ""), (r[1] if len(r) > 1 else "")


def _mrp_running(ctx: Ctx) -> int:
    # V$MANAGED_STANDBY is deprecated from 12.2; the releases that drop it have V$DATAGUARD_PROCESS
    o = ctx.ora.sql(ctx.prof.standby, """
select 'DGB|mrpn|'||count(*) from v$managed_standby where process like 'MRP%';
select 'DGB|mrpn|'||count(*) from v$dataguard_process where name like 'MRP%';
""", check=False)
    counts = [int(r[0]) for r in o.all("mrpn") if r and r[0].isdigit()]
    if not counts:        # "unknown" must not be taken for "stopped"
        raise StageError("cannot tell whether Redo Apply is running on the standby: %s" % ("; ".join(o.errors()) or o.raw.strip()[-200:]))
    return max(counts)


def _need_name(ctx: Ctx) -> str:
    n = ctx.prof.logical_name
    if not n or not util.DBNAME_RE.match(n):
        raise StageError("set a valid DB_NAME for the logical standby first (1-8 letters, digits, underscore)")
    return n


# ============================================================================ stages
def lstage_detach(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    P, S = prof.primary, prof.standby
    text = ("-- DGMGRL on %s (only if the standby is a broker member):\nremove database '%s' preserve destinations;\n"
            "-- on %s as SYSDBA:\nalter system set dg_broker_start=FALSE scope=both;\n"
            "alter database recover managed standby database cancel;\n" % (P.host, S.db_unique_name, S.host))
    if preview:
        return text
    secret = ctx.need_secret()
    if not ctx.confirm("Stop Redo Apply",
                       "The standby %s is removed from the broker and Redo Apply is stopped. Redo keeps arriving but is not "
                       "applied until the conversion finishes. The standby stays a physical standby until stage 3.\n\nContinue?" % S.db_unique_name):
        raise StageError("stopped by the user")
    role, _om = _role(ctx)
    if role == "LOGICAL STANDBY":
        return "the standby is already a logical standby - nothing to detach"
    if role != "PHYSICAL STANDBY":
        raise StageError("standby role is %s, expected PHYSICAL STANDBY" % (role or "unknown"))
    o = ctx.ora.script(P, dgmgrl_script(prof.prim_alias, ["show configuration;"]), secret=secret, timeout=120)
    _status, members = broker_status(o.raw)
    if S.db_unique_name.upper() in {m[0].upper() for m in members}:
        r = ctx.ora.script(P, dgmgrl_script(prof.prim_alias, ["remove database '%s' preserve destinations;" % S.db_unique_name]),
                           secret=secret, timeout=300)
        _check_dgmgrl(r, "remove database")
        ctx.log("  removed %s from the broker configuration (destinations preserved)" % S.db_unique_name)
    else:
        ctx.log("  %s is not a broker member - skipping REMOVE DATABASE" % S.db_unique_name)
    ctx.ora.sql(S, "alter system set dg_broker_start=FALSE scope=both;", stop_on_error=True)
    res = ctx.ora.sql(S, "alter database recover managed standby database cancel;", check=False)
    if _mrp_running(ctx):
        raise StageError("Redo Apply (MRP) is still running on the standby" + ((": " + "; ".join(res.errors())) if res.errors() else ""))
    d = ctx.ora.sql(P, "select 'DGB|ldest|'||name||'|'||value from v$parameter where regexp_like(name,'^log_archive_dest_[0-9]+$') and value is not null;", check=False)
    if not any(len(x) > 1 and _dest_for(prof, x[1]) for x in d.all("ldest")):
        raise StageError("no redo transport destination for %s was found on the primary after the broker removal. Add one by hand, for example:\n"
                         "alter system set log_archive_dest_2='SERVICE=%s ASYNC VALID_FOR=(ONLINE_LOGFILES,PRIMARY_ROLE) DB_UNIQUE_NAME=%s' scope=both;"
                         % (S.db_unique_name, prof.stby_alias, S.db_unique_name))
    return "Redo Apply stopped, standby detached from the broker"


def lstage_build(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    P = prof.primary
    sql = "execute dbms_logstdby.build;\nalter system archive log current;\nalter system archive log current;"
    text = "-- on %s as SYSDBA\n%s\n-- BUILD waits for open transactions to finish.\n" % (P.host, sql)
    if preview:
        return text
    if not ctx.confirm("Build the LogMiner dictionary",
                       "DBMS_LOGSTDBY.BUILD waits for all open transactions on the primary, so a long-running transaction delays it. "
                       "It also enables supplemental logging.\n\nContinue?"):
        raise StageError("stopped by the user")
    role, _om = _role(ctx)
    if role == "PHYSICAL STANDBY" and _mrp_running(ctx):
        raise StageError("Redo Apply is still running on the standby: run stage 1 first (the dictionary must not be applied by Redo Apply)")
    ctx.ora.sql(P, sql, stop_on_error=True, timeout=7200)
    return "dictionary built and archived on the primary"


def lstage_convert(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    S = prof.standby
    name = prof.logical_name or "<logical_name>"
    text = ("-- on %s as SYSDBA\nalter database recover to logical standby %s;\nshutdown immediate;\nstartup mount;\n"
            "-- The statement waits until the dictionary is found in the redo. DB_NAME and DBID change.\n" % (S.host, name))
    if preview:
        return text
    new = _need_name(ctx)
    role, _om = _role(ctx)
    if role == "LOGICAL STANDBY":
        return "the standby is already a logical standby"
    if role != "PHYSICAL STANDBY":
        raise StageError("standby role is %s, expected PHYSICAL STANDBY" % (role or "unknown"))
    if _mrp_running(ctx):
        raise StageError("Redo Apply is still running: run stage 1 first")
    f = ctx.need_facts()
    if f.db_name.upper() == new.upper():
        raise StageError("the logical DB_NAME must differ from the primary DB_NAME (%s)" % f.db_name)
    if not ctx.confirm("Convert to a LOGICAL standby",
                       "%s will be converted to a logical standby named %s and restarted. DB_NAME and DBID change and the "
                       "standby can no longer be a physical standby.\n\nConvert now?" % (S.db_unique_name, new)):
        raise StageError("stopped by the user")
    ctx.log("  converting (this waits for the dictionary in the redo) ...")
    ctx.ora.sql(S, "alter database recover to logical standby %s;" % new, stop_on_error=True, timeout=7200)
    ctx.ora.sql(S, "shutdown immediate;\nstartup mount;", stop_on_error=True, timeout=1800)
    o = ctx.ora.sql(S, "select 'DGB|srole|'||database_role||'|'||open_mode from v$database;\nselect 'DGB|dbn|'||name from v$database;", check=False)
    r = o.first("srole") or []
    if not r or r[0] != "LOGICAL STANDBY":
        raise StageError("the standby role is %s after the conversion, expected LOGICAL STANDBY" % (r[0] if r else "unknown"))
    if o.val("dbn").upper() != new.upper():
        raise StageError("V$DATABASE.NAME is %s, expected %s. If the standby uses a text pfile, set DB_NAME in it and restart." % (o.val("dbn"), new))
    prof.standby_kind = "logical"
    return "converted to LOGICAL STANDBY %s (mounted)" % new


def lstage_open(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    S = prof.standby
    text = ("-- on %s as SYSDBA\nalter database open resetlogs;\nalter database start logical standby apply immediate;\n"
            "-- then SQL Apply loads the dictionary; this can take a long time on a large database.\n" % S.host)
    if preview:
        return text
    role, om = _role(ctx)
    if role != "LOGICAL STANDBY":
        raise StageError("standby role is %s, expected LOGICAL STANDBY - run the conversion first" % (role or "unknown"))
    if om == "MOUNTED":
        ctx.ora.sql(S, "alter database open resetlogs;", stop_on_error=True, timeout=1800)
        ctx.log("  opened with RESETLOGS")
    res = ctx.ora.sql(S, "alter database start logical standby apply immediate;", check=False, timeout=600)
    if res.errors() and not logical_status(ctx.ora, prof).state:
        raise StageError("START LOGICAL STANDBY APPLY failed: " + "; ".join(res.errors()))
    prof.standby_kind = "logical"
    last = ""
    for _ in range(40):
        st = logical_status(ctx.ora, prof)
        last = st.state
        ctx.log("  SQL Apply state: %s" % (last or "unknown"))
        if last in ("APPLYING", "IDLE"):
            return "SQL Apply is running (%s)" % last
        ctx.sleep(15)
    return "SQL Apply was started and is still starting (state %s); watch the status panel. Take a full backup of the logical standby when it is applying." % (last or "unknown")


LSTAGES: List[Stage] = [
    Stage("detach", "1. Detach and stop Redo Apply", lstage_detach,
          note="remove the standby from the broker (destinations preserved), stop Redo Apply"),
    Stage("build", "2. Build LogMiner dictionary", lstage_build,
          note="DBMS_LOGSTDBY.BUILD on the primary, log switches"),
    Stage("convert", "3. Convert to logical standby", lstage_convert,
          note="RECOVER TO LOGICAL STANDBY, restart in MOUNT (DB_NAME and DBID change)"),
    Stage("open", "4. Open and start SQL Apply", lstage_open,
          note="OPEN RESETLOGS, START LOGICAL STANDBY APPLY IMMEDIATE"),
]


def lstage_by_id(sid: str) -> Stage:
    for s in LSTAGES:
        if s.id == sid:
            return s
    raise KeyError(sid)


def run_lstage(ctx: Ctx, sid: str, preview: bool = False) -> str:
    errs = validate(ctx.prof)
    if errs:
        raise StageError("profile is not valid: " + "; ".join(errs))
    return lstage_by_id(sid).run(ctx, preview)


# ============================================================================ monitoring and control
def logical_status(ora: Ora, prof: Profile) -> LStatus:
    S = prof.standby
    st = LStatus()
    try:
        o = ora.sql(S, """
select 'DGB|srole|'||database_role||'|'||open_mode from v$database;
select 'DGB|ls|'||state||'|'||realtime_apply from v$logstdby_state;
select 'DGB|prog|'||to_char(applied_time,'YYYY-MM-DD HH24:MI:SS')||'|'||to_char(latest_time,'YYYY-MM-DD HH24:MI:SS')||'|'||applied_scn||'|'||latest_scn from dba_logstdby_progress;
select 'DGB|dg|'||name||'|'||value from v$dataguard_stats where name in ('transport lag','apply lag');
select 'DGB|ev|'||to_char(event_time,'YYYY-MM-DD HH24:MI:SS')||'|'||status_code||'|'||substr(replace(replace(status,chr(10),' '),'|','/'),1,160) from (select event_time, status_code, status from dba_logstdby_events order by event_time desc) where rownum<=15;
""", check=False)
    except Exception as e:  # noqa: BLE001
        st.errors.append(str(e))
        return st
    r = o.first("srole") or []
    if len(r) >= 2:
        st.role, st.open_mode = r[0], r[1]
    r = o.first("ls") or []
    if r:
        st.state = r[0]
        st.realtime = r[1] if len(r) > 1 else ""
    r = o.first("prog") or []
    if len(r) >= 4:
        st.applied_time, st.latest_time, st.applied_scn, st.latest_scn = r[:4]
    for x in o.all("dg"):
        if len(x) >= 2:
            st.lags[x[0]] = x[1]
    st.events = o.all("ev")
    if not st.role:
        st.errors.extend(o.errors() or ["could not read V$DATABASE on the standby"])
    return st


def set_apply(ora: Ora, prof: Profile, start: bool, log: Callable[[str], None]) -> str:
    """Start or stop SQL Apply.  An error is ignored when the state afterwards is what was asked for."""
    S = prof.standby
    sql = "alter database start logical standby apply immediate;" if start else "alter database stop logical standby apply;"
    res = ora.sql(S, sql, check=False, timeout=600)
    running = bool(logical_status(ora, prof).state)
    if res.errors() and running != start:
        raise StageError("%s failed: %s" % ("start" if start else "stop", "; ".join(res.errors())))
    msg = "SQL Apply %s" % ("started" if start else "stopped")
    log(msg)
    return msg
