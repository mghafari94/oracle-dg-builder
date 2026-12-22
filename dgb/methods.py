"""Step builders for the two non-DUPLICATE build methods.

restore_service  (Oracle 19c and later): RESTORE ... FROM SERVICE, run on the standby host, in resumable batches.
backup_restore   (any release, meant for releases before 19): level 0 backup + standby controlfile backup to a
                 directory that BOTH servers can read, restore on the standby, then optional incremental
                 roll-forward rounds (BACKUP INCREMENTAL FROM SCN) and archived-log backups.

Everything here is pure text generation (unit tested). The commands follow the procedures that Oracle and
community sources document for RESTORE FROM SERVICE and for rolling a standby forward with incremental backups;
they have NOT been run against a real database by this project. Preview them before running.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Sequence

from . import rmangen, util
from .facts import Facts
from .job import Step
from .models import Profile

METHODS = ("duplicate", "restore_service", "backup_restore")
TOLERATE_RECOVER = ("RMAN-00571", "RMAN-00569", "RMAN-03002", "RMAN-06054", "RMAN-06025")


@dataclass
class DataFile:
    num: int
    name: str
    bytes: int


def parse_files(o) -> List[DataFile]:
    out = []
    for r in o.all("dfl"):
        if len(r) >= 3 and r[0].isdigit():
            out.append(DataFile(int(r[0]), "|".join(r[2:]), int(r[1] or 0)))
    return out


FILES_SQL = "select 'DGB|dfl|'||file#||'|'||bytes||'|'||name from v$datafile order by file#;"


def jn(prefix: str, prof: Profile) -> str:
    """Preserve legacy short names; hash the full name when truncation is needed."""
    name = re.sub(r"[^a-z0-9_]", "_", (prefix + prof.standby.db_unique_name).lower())
    if len(name) <= 30:
        return name
    import hashlib
    return name[:21] + "_" + hashlib.sha256(name.encode()).hexdigest()[:8]


def batches(files: List[DataFile], n: int) -> List[List[int]]:
    """Datafile numbers in batches of n, biggest files first (so the long ones start early)."""
    order = sorted(files, key=lambda d: (-d.bytes, d.num))
    return [sorted(d.num for d in order[i:i + n]) for i in range(0, len(order), max(1, n))]


def _channels(prof: Profile) -> List[str]:
    return ["  allocate channel c%d device type disk;" % i for i in range(1, int(prof.channels) + 1)]


def _section(prof: Profile) -> str:
    return " section size %s" % prof.section_size.upper().replace(" ", "") if prof.section_size and prof.dup_method != "image" else ""


def datafile_dir(prof: Profile) -> str:
    """Where OMF datafiles of the standby live (for CATALOG START WITH after a controlfile refresh)."""
    u = prof.standby.db_unique_name.upper()
    base = prof.data_dest.rstrip("/")
    return "%s/%s/DATAFILE/" % (base, u) if base.startswith("+") else "%s/%s/datafile/" % (base, u)


# ----------------------------------------------------------------------------- standby spfile
def pfile_line(name: str, values: List[str]) -> str:
    return "%s=%s" % (name, ",".join("'%s'" % v for v in values))


def full_pfile(prof: Profile, f: Facts) -> str:
    """Complete init parameters for the standby (these methods do not copy the primary's spfile)."""
    sga = max(512 * 1024 ** 2, min(f.sga_bytes or 1024 ** 3, 1024 ** 3)) // (1024 ** 2)
    L = [pfile_line("db_name", [f.db_name]), "sga_target=%dM" % sga]
    for name in ("compatible", "db_block_size", "db_domain", "audit_file_dest"):
        if f.p(name):
            L.append(pfile_line(name, [f.p(name)]) if name not in ("db_block_size",) else "db_block_size=%s" % f.p(name))
    L.append("remote_login_passwordfile='EXCLUSIVE'")
    if f.cdb:
        L.append("enable_pluggable_database=TRUE")
    if f.p("wallet_root"):
        L.append(pfile_line("wallet_root", [f.p("wallet_root")]))
        L.append("tde_configuration='KEYSTORE_CONFIGURATION=FILE'")
    for name, vals in rmangen.standby_sets(prof, f):
        L.append(pfile_line(name, vals))
    return "\n".join(L) + "\n"


# ----------------------------------------------------------------------------- shared steps
def _redo_step(sid: str = "redo") -> Step:
    """Re-create the online and standby redo logs of the standby (a restored controlfile lists the primary's)."""
    text = r'''
LG=$(sqlplus -s / as sysdba <<'DGBQ'
set pagesize 0 feedback off heading off verify off
select group# from (select group# from v$log union select group# from v$standby_log) order by 1;
DGBQ
)
for g in $LG; do
  case "$g" in ''|*[!0-9]*) continue ;; esac
  sqlplus -s / as sysdba <<DGBQ2
whenever sqlerror exit failure
alter database clear logfile group $g;
DGBQ2
  if [ $? -ne 0 ]; then echo "DGB-WARN clear logfile group $g failed - fix the log file names or add the logs by hand"; fi
done
'''
    return Step(sid, "bash", text)


def _names_check(prof: Profile, files: List[DataFile]) -> List[Step]:
    """Convert layout: the restored controlfile must already hold the converted names."""
    if prof.layout != "convert" or not files:
        return []
    d = files[0]
    exp = rmangen.apply_convert(d.name, prof.convert_db)
    if exp is None or not util.is_fs_path(exp):
        return []
    text = ('N=$(sqlplus -s / as sysdba <<\'DGBQ\'\nset pagesize 0 feedback off heading off verify off\n'
            "select name from v$datafile where file# = %d;\nDGBQ\n)\n"
            'N=$(echo "$N" | tr -d "[:space:]")\n'
            'if [ "$N" != %s ]; then echo "DGB-ERROR datafile %d is named $N in the standby controlfile, expected %s '
            '(db_file_name_convert was not applied)"; exit 1; fi\n') % (d.num, util.sh(exp), d.num, exp)
    return [Step("chk", "bash", text)]


def _batch_steps(prof: Profile, files: List[DataFile], from_service: bool) -> List[Step]:
    steps = []
    omf = prof.layout == "omf"
    size = {d.num: d.bytes for d in files}
    for i, nums in enumerate(batches(files, int(prof.restore_batch)), 1):
        L = ["run {"] + _channels(prof)
        if omf:
            L += ["  set newname for datafile %d to new;" % n for n in nums]
        lst = ",".join(str(n) for n in nums)
        if from_service:
            tail = _section(prof) + (" using compressed backupset" if prof.dup_method == "compressed" else "")
            L.append("  restore datafile %s from service '%s'%s;" % (lst, prof.prim_alias, tail))
        else:
            L.append("  restore datafile %s;" % lst)
        if omf:
            L += ["  switch datafile %d;" % n for n in nums]
        L.append("}")
        steps.append(Step("b%03d" % i, "rman", "\n".join(L), prof.stby_alias, bytes=sum(size[n] for n in nums)))
    return steps


# ----------------------------------------------------------------------------- restore from service (19c+)
def restore_service_steps(prof: Profile, files: List[DataFile]) -> List[Step]:
    S = prof.stby_alias
    cf = Step("cf", "rman", "restore standby controlfile from service '%s';\nalter database mount;" % prof.prim_alias, S)
    return [cf] + _names_check(prof, files) + _batch_steps(prof, files, True) + [_redo_step()]


# ----------------------------------------------------------------------------- backup based (older releases)
def _backup_fmt(prof: Profile, tag: str) -> str:
    return "format '%s/dgb_%s' tag '%s'" % (prof.stage_dir.rstrip("/"), "%s", tag)


def primary_backup_steps(prof: Profile, files: Sequence[DataFile] = ()) -> List[Step]:
    D = prof.stage_dir.rstrip("/")
    P = prof.prim_alias
    comp = "as compressed backupset " if prof.dup_method == "compressed" else ""
    l0 = ["run {"] + _channels(prof) + [
        "  backup %sincremental level 0 database%s format '%s/dgb_db_%%U' tag 'DGB_L0';" % (comp, _section(prof), D), "}"]
    arc = ["sql 'alter system archive log current';", "run {"] + _channels(prof) + [
        "  backup archivelog all format '%s/dgb_arc_%%U' tag 'DGB_ARC';" % D, "}"]
    return [Step("l0", "rman", "\n".join(l0), P, bytes=sum(d.bytes for d in files)),
            Step("arc", "rman", "\n".join(arc), P),
            Step("cfrm", "bash", "rm -f %s" % util.sh(D + "/dgb_stby_cf.bkp")),
            Step("cf", "rman", "backup current controlfile for standby format '%s/dgb_stby_cf.bkp' tag 'DGB_CF';" % D, P)]


def standby_restore_steps(prof: Profile, files: List[DataFile]) -> List[Step]:
    D = prof.stage_dir.rstrip("/")
    S = prof.stby_alias
    steps = [Step("cf", "rman", "restore standby controlfile from '%s/dgb_stby_cf.bkp';\nalter database mount;" % D, S)]
    steps += _names_check(prof, files)
    steps.append(Step("cat", "rman", "catalog start with '%s/dgb_' noprompt;" % D, S))
    steps += _batch_steps(prof, files, False)
    steps.append(Step("rec", "rman", "recover database;", S, tolerate=TOLERATE_RECOVER))
    steps.append(_redo_step())
    return steps


def incremental_primary_steps(prof: Profile, k: int, scn: int) -> List[Step]:
    D = prof.stage_dir.rstrip("/")
    P = prof.prim_alias
    inc = ["run {"] + _channels(prof) + [
        "  backup incremental from scn %d database format '%s/dgb_inc%d_%%U' tag 'DGB_INC%d';" % (scn, D, k, k), "}"]
    arc = ["sql 'alter system archive log current';", "run {"] + _channels(prof) + [
        "  backup archivelog from scn %d format '%s/dgb_inc%da_%%U' tag 'DGB_INCA%d';" % (scn, D, k, k), "}"]
    cfp = "%s/dgb_stby_cf%d.bkp" % (D, k)
    return [Step("i%d" % k, "rman", "\n".join(inc), P),
            Step("a%d" % k, "rman", "\n".join(arc), P),
            Step("r%d" % k, "bash", "rm -f %s" % util.sh(cfp)),
            Step("c%d" % k, "rman", "backup current controlfile for standby format '%s' tag 'DGB_CFI%d';" % (cfp, k), P)]


def incremental_standby_steps(prof: Profile, k: int) -> List[Step]:
    D = prof.stage_dir.rstrip("/")
    S = prof.stby_alias
    cfp = "%s/dgb_stby_cf%d.bkp" % (D, k)
    steps = [Step("cat%d" % k, "rman", "catalog start with '%s/dgb_inc%d' noprompt;" % (D, k), S),
             Step("rec%d" % k, "rman", "recover database noredo;", S),
             Step("cfr%d" % k, "rman",
                  "shutdown immediate;\nstartup nomount;\nrestore standby controlfile from '%s';\nalter database mount;" % cfp, S)]
    if prof.layout == "omf":
        steps.append(Step("sw%d" % k, "rman", "catalog start with '%s' noprompt;\nswitch database to copy;" % datafile_dir(prof), S))
    steps.append(_redo_step("redo%d" % k))
    return steps


def describe(title: str, host: str, steps: List[Step]) -> str:
    out = ["-- job %s on %s" % (title, host)]
    for s in steps:
        out.append("-- step %s (%s%s)" % (s.id, s.kind, ", tolerates " + "/".join(s.tolerate) if s.tolerate else ""))
        out.append(s.text.strip())
    return "\n".join(out) + "\n"
