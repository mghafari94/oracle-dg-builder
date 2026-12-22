"""Read-only pre-flight checks.  Nothing here changes a server."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from . import facts as factsmod
from . import planner, rmangen, util, versions
from .facts import Facts
from .models import HostCfg, Profile, validate
from .remote import Ora

OK, INFO, WARN, FAIL = "OK", "INFO", "WARN", "FAIL"
GiB = 1024 ** 3


@dataclass
class Check:
    level: str
    title: str
    detail: str = ""


@dataclass
class Report:
    checks: List[Check] = field(default_factory=list)
    facts: Optional[Facts] = None
    suggestions: Dict[str, object] = field(default_factory=dict)
    hosts: Dict[str, Dict[str, str]] = field(default_factory=dict)

    def add(self, level: str, title: str, detail: str = "") -> None:
        self.checks.append(Check(level, title, detail))

    @property
    def blocked(self) -> bool:
        return any(c.level == FAIL for c in self.checks)

    def count(self, level: str) -> int:
        return sum(1 for c in self.checks if c.level == level)


# --------------------------------------------------------------------------- remote probes
def host_probe_script(h: HostCfg, other: HostCfg, fs_paths: List[str], compare_patches: bool,
                      tde_dir: str = "") -> str:
    s = [
        'nearest() { d="$1"; while [ ! -d "$d" ] && [ "$d" != "/" ]; do d=$(dirname "$d"); done; echo "$d"; }',
        'emit os "$(uname -s)" "$(uname -m)"',
        'emit user "$(id -un)" "$(id -Gn | tr \' \' \',\')"',
        'emit epoch "$(date +%s)"',
        'emit nproc "$(nproc 2>/dev/null || echo 0)"',
        "emit memkb \"$(awk '/^MemTotal:/{print $2}' /proc/meminfo)\"",
        'if [ -x "$ORACLE_HOME/bin/oracle" ]; then emit oh_ok 1; else emit oh_ok 0; fi',
        'emit sqlplus "$(sqlplus -V 2>&1 | tr \'\\n\' \' \' | tr \'|\' \' \')"',
        'emit pmon "$(ps -eo args 2>/dev/null | grep -c "^ora_pmon_${ORACLE_SID}\\$")"',
        "emit lsnr \"$(ps -eo args 2>/dev/null | grep -c '[t]nslsnr')\"",
        'emit resolve "$(getent hosts %s | head -1 | awk \'{print $1}\')"' % util.sh(other.host),
        # can this server open a TCP connection to the other server's listener? (/dev/tcp is a bash feature)
        "if timeout 5 bash -c %s 2>/dev/null; then emit tcp ok; else emit tcp fail; fi"
        % util.sh("exec 3<>/dev/tcp/%s/%d" % (other.host, int(other.listener_port))),
    ]
    for p in fs_paths:
        s.append('d=$(nearest %s); free=$(df -Pk "$d" 2>/dev/null | awk \'NR==2{print $4}\'); '
                 'w=0; [ -w "$d" ] && w=1; emit fs %s "$d" "${free:-0}" "$w"' % (util.sh(p), util.sh(p)))
    if compare_patches:
        s.append("emit opatch \"$(opatch lspatches 2>/dev/null | grep -E '^[0-9]+;' | cut -d';' -f1 | sort | tr '\\n' ',')\"")
    if tde_dir:
        for f in ("cwallet.sso", "ewallet.p12"):
            s.append('if [ -f %s ]; then emit tdefile %s 1; else emit tdefile %s 0; fi'
                     % (util.sh(tde_dir.rstrip("/") + "/" + f), f, f))
    return "\n".join(s) + "\n"


def pw_check_script(host: str, port: int, service: str) -> str:
    return (
        "{ printf 'connect sys/\"%%s\"@//%s:%d/%s as sysdba\\n' \"$DGB_PW\"; cat <<'DGBSQL'\n"
        "set heading off feedback off pagesize 0 define off\n"
        "select 'DGB|pwok|'||user from dual;\n"
        "exit\nDGBSQL\n} | sqlplus -s /nolog 2>&1\n") % (host, port, service)


def parse_lsdg(text: str) -> Dict[str, Dict[str, int]]:
    """Parse 'asmcmd lsdg' output by header names (columns differ between releases)."""
    lines = [l.rstrip() for l in text.splitlines() if l.strip()]
    hdr_i = next((i for i, l in enumerate(lines) if l.split()[:1] == ["State"]), None)
    if hdr_i is None:
        return {}
    cols = lines[hdr_i].split()
    res: Dict[str, Dict[str, int]] = {}
    for l in lines[hdr_i + 1:]:
        parts = l.split()
        if len(parts) < len(cols):
            continue
        row = dict(zip(cols, parts))
        name = row.get("Name", "").rstrip("/")
        if not name:
            continue
        def num(k):
            try:
                return int(row.get(k, "0"))
            except ValueError:
                return 0
        res[name] = {"total_mb": num("Total_MB"), "free_mb": num("Free_MB"),
                     "usable_mb": num("Usable_file_MB"), "type": row.get("Type", "")}
    return res


def _sqlplus_ver(info: str) -> str:
    m = re.findall(r"\d+\.\d+\.\d+\.\d+\.\d+", info or "")
    return m[-1] if m else ""


# --------------------------------------------------------------------------- suggestions
def build_suggestions(prof: Profile, facts: Facts, cpu_standby: int) -> Dict[str, object]:
    s: Dict[str, object] = {}
    ch = rmangen.suggest_channels(int(facts.p("cpu_count", "2") or 2), cpu_standby or 2)
    s["channels"] = ch
    if facts.supports_backupset_dup:
        sec = rmangen.suggest_section_size(facts.df_max, ch)
        s["section_size"] = sec
    size, note = rmangen.suggest_fra_size(facts)
    s["fra_size"] = size
    s["fra_note"] = note
    if facts.asm_primary:
        if facts.df_dgs:
            s["data_dest"] = facts.df_dgs[0]
        fra = facts.p("db_recovery_file_dest")
        if fra.startswith("+"):
            s["fra_dest"] = fra
    else:
        if facts.df_dirs:
            first = facts.df_dirs[0].rstrip("/")
            parent = first.rsplit("/", 1)[0] or "/"
            if first.rsplit("/", 1)[-1].upper() == facts.p("db_unique_name", prof.primary.db_unique_name).upper():
                s["data_dest"] = parent
            else:
                s["data_dest"] = first
        fra = facts.p("db_recovery_file_dest")
        if fra:
            s["fra_dest"] = fra
        s["convert_db"] = rmangen.suggest_convert(facts.df_dirs, prof.primary.db_unique_name,
                                                  prof.standby.db_unique_name)
        s["convert_log"] = rmangen.suggest_convert(facts.lf_dirs, prof.primary.db_unique_name,
                                                   prof.standby.db_unique_name)
    s["transport"] = "ASYNC"
    return s


def apply_suggestions(prof: Profile, s: Dict[str, object], override: bool = False) -> List[str]:
    """Copy the suggestions into the profile; returns what changed.  override=False only fills empty fields."""
    changed: List[str] = []
    if s.get("channels"):
        prof.channels = int(s["channels"])
        changed.append("channels=%s" % prof.channels)
    if s.get("section_size") is not None and prof.dup_method != "image":
        prof.section_size = str(s["section_size"])
        changed.append("section size=%s" % (prof.section_size or "none"))
    if s.get("fra_size") and (override or not prof.fra_size):
        prof.fra_size = str(s["fra_size"])
        changed.append("fra size=%s" % prof.fra_size)
    for k in ("data_dest", "fra_dest"):
        if override:
            setattr(prof, k, str(s.get(k, "")))
            changed.append("%s=%s" % (k, getattr(prof, k) or "none"))
        elif s.get(k) and not getattr(prof, k):
            setattr(prof, k, str(s[k]))
            changed.append("%s=%s" % (k, s[k]))
    if prof.layout == "convert":
        if s.get("convert_db") and (override or not prof.convert_db):
            prof.convert_db = s["convert_db"]
            changed.append("datafile convert pairs")
        if s.get("convert_log") and (override or not prof.convert_log):
            prof.convert_log = s["convert_log"]
    return changed


def _lag_seconds(text: str) -> Optional[int]:
    m = re.match(r"^\s*([+-])?(\d+) (\d+):(\d+):(\d+)", text or "")
    if not m:
        return None
    d, h, mi, se = (int(x) for x in m.groups()[1:])
    return d * 86400 + h * 3600 + mi * 60 + se


def check_source(ora: Ora, prof: Profile, pf: Facts, secret: Optional[str], rep: Report,
                 log: Callable[[str], None]) -> None:
    """Checks for 'duplicate from an existing standby'. Read-only."""
    X = prof.source
    log("Reading source standby facts ...")
    rep.add(WARN, "Duplicate FOR STANDBY from a standby is not confirmed by the Oracle documentation I checked",
            "The 11.1 Data Guard guide says you cannot connect RMAN to a standby to create another standby. Cloning a "
            "standby into a normal duplicate is documented by third parties for 11.2+, but the FOR STANDBY form from a "
            "standby target is not confirmed here. Test it in a lab on your release before relying on it.")
    try:
        sf = factsmod.gather(ora, X)
    except Exception as e:  # noqa: BLE001
        rep.add(FAIL, "Cannot read the source standby", str(e))
        return
    if sf.role != "PHYSICAL STANDBY":
        rep.add(FAIL, "Source database role is %s, expected PHYSICAL STANDBY" % sf.role)
    else:
        rep.add(OK, "Source is a physical standby", "open mode %s" % sf.open_mode)
    if sf.open_mode not in ("MOUNTED", "READ ONLY", "READ ONLY WITH APPLY"):
        rep.add(FAIL, "Source open mode is %s" % sf.open_mode, "RMAN needs the source mounted or open.")
    if sf.dbid != pf.dbid:
        rep.add(FAIL, "Source DBID %s differs from the primary DBID %s" % (sf.dbid, pf.dbid),
                "The source must belong to the same Data Guard configuration.")
    if sf.ver != pf.ver:
        rep.add(FAIL, "Source release %s differs from the primary %s" % (sf.version_str, pf.version_str))
    if sf.p("db_unique_name").lower() != X.db_unique_name.lower():
        rep.add(FAIL, "Source DB_UNIQUE_NAME is %s, profile says %s" % (sf.p("db_unique_name"), X.db_unique_name))
    if not sf.p("spfile"):
        rep.add(WARN, "Source standby does not use an SPFILE")
    if prof.layout == "convert":
        for d in sf.df_dirs:
            if rmangen.apply_convert(d + "/x", prof.convert_db) is None:
                rep.add(FAIL, "No datafile convert pair covers the source directory " + d,
                        "RMAN converts the file names of the SOURCE database.")
    lag = ora.sql(X, "select 'DGB|lag|'||value from v$dataguard_stats where name='apply lag';", check=False).val("lag")
    secs = _lag_seconds(lag)
    if secs is not None:
        rep.add(WARN if secs > 3600 else INFO, "Source apply lag: %s" % lag.strip(),
                "A large lag only means more redo to apply after the copy." if secs > 3600 else "")
    if secret:
        svc = pf.service_name(X.db_unique_name)
        o = ora.script(X, pw_check_script(X.host, int(X.listener_port), svc), secret=secret, timeout=60)
        if o.val("pwok"):
            rep.add(OK, "SYS password accepted through the source listener", "service %s port %s" % (svc, X.listener_port))
        else:
            rep.add(FAIL, "Cannot log in as SYS through the source listener",
                    (o.raw.strip().splitlines() or ["no output"])[-1][:200])
    rep.add(INFO, "The SYS password must be identical on primary, source standby and the new standby")
    rep.add(INFO, "The primary is still used lightly",
            "standby redo logs, broker registration and redo shipping are configured on the primary; the data copy is not.")


# --------------------------------------------------------------------------- main entry
def run_prechecks(ora: Ora, prof: Profile, secret: Optional[str] = None,
                  log: Callable[[str], None] = lambda s: None) -> Report:
    rep = Report()
    errs = validate(prof)
    for e in errs:
        rep.add(FAIL, "Profile: " + e)
    if errs:
        return rep
    P, S = prof.primary, prof.standby

    log("Reading primary database facts ...")
    try:
        f = factsmod.gather(ora, P)
    except Exception as e:  # noqa: BLE001
        rep.add(FAIL, "Cannot read the primary database", str(e))
        return rep
    rep.facts = f

    # ---- primary database ---------------------------------------------------
    rep.add(INFO, "Primary: %s %s" % (f.version_str, "CDB" if f.cdb else "non-CDB"),
            "%s | DBID %s | %d datafiles, %s total, largest %s" % (
                f.banner, f.dbid, f.df_count, util.fmt_bytes(f.df_total), util.fmt_bytes(f.df_max)))
    if f.ver < (11, 2):
        rep.add(FAIL, "Oracle version %s is not supported (11.2 or later)" % f.version_str)
    on = [w for act, w, _r in versions.release_notes(f.ver) if act]
    off = [w for act, w, _r in versions.release_notes(f.ver) if not act]
    rep.add(INFO, "Commands are built for release %d.%d" % f.ver,
            "Active: " + "; ".join(on) + ("\nNot available on this release: " + "; ".join(off) if off else ""))
    if not f.enterprise:
        rep.add(FAIL, "Primary is not Enterprise Edition", "Data Guard needs Enterprise Edition. Banner: " + f.banner)
    else:
        rep.add(OK, "Enterprise Edition")
    if f.role != "PRIMARY":
        rep.add(FAIL, "Database role is %s, expected PRIMARY" % f.role)
    if f.open_mode != "READ WRITE":
        rep.add(FAIL, "Primary open mode is %s, expected READ WRITE" % f.open_mode)
    if f.log_mode != "ARCHIVELOG":
        rep.add(FAIL, "Primary is in %s mode" % f.log_mode,
                "Enable ARCHIVELOG first (needs a restart to MOUNT): ALTER DATABASE ARCHIVELOG;")
    else:
        rep.add(OK, "ARCHIVELOG mode")
    if not f.p("spfile"):
        rep.add(FAIL, "Primary does not use an SPFILE", "RMAN DUPLICATE ... SPFILE needs one. CREATE SPFILE FROM PFILE; then restart.")
    if f.p("remote_login_passwordfile").upper() != "EXCLUSIVE":
        rep.add(FAIL, "remote_login_passwordfile is %s, expected EXCLUSIVE" % (f.p("remote_login_passwordfile") or "empty"))
    if f.p("db_unique_name").upper() != P.db_unique_name.upper():
        rep.add(FAIL, "DB_UNIQUE_NAME mismatch",
                "Profile says %s but the database says %s" % (P.db_unique_name, f.p("db_unique_name")))
        rep.suggestions["primary_db_unique_name"] = f.p("db_unique_name")
    if f.force_logging != "YES":
        rep.add(INFO, "FORCE LOGGING is off", "Build stage 1 will enable it (ALTER DATABASE FORCE LOGGING).")
    else:
        rep.add(OK, "FORCE LOGGING is on")
    if f.is_rac:
        if prof.allow_rac_primary:
            rep.add(WARN, "RAC primary - single-instance standby",
                    "Allowed by your setting. The standby is created as one instance; broker files must be on shared storage. Review the generated RMAN script.")
        else:
            rep.add(FAIL, "Primary is a RAC database",
                    "This version builds a single-instance standby. Tick 'Allow RAC primary' to continue at your own review.")
    if f.dests:
        remote = [d for d in f.dests if len(d) >= 4 and not d[3].startswith(("/", "+"))
                  and d[3].upper() != "USE_DB_RECOVERY_FILE_DEST"]
        if remote:
            rep.add(WARN, "Existing remote archive destinations on the primary",
                    "; ".join("dest_%s -> %s" % (d[0], d[3]) for d in remote))
    others = [n for n in f.dg_members() if n.upper() != P.db_unique_name.upper()]
    if S.db_unique_name.upper() in {n.upper() for n in others}:
        rep.add(WARN, "%s is already in the Data Guard configuration of the primary (DG_CONFIG)" % S.db_unique_name,
                "Fine when you rebuild that standby. For an additional standby choose another DB_UNIQUE_NAME.")
    elif others:
        rep.add(INFO, "The primary already has other Data Guard members: " + ", ".join(others),
                "%s is added next to them." % S.db_unique_name)
    if f.p("dg_broker_start").upper() == "TRUE":
        rep.add(INFO, "Data Guard broker already running on the primary",
                "If a configuration exists, the standby will be added to it.")
    if prof.layout == "omf" and (f.p("db_file_name_convert") or f.p("log_file_name_convert")):
        rep.add(FAIL, "Primary has DB_FILE_NAME_CONVERT / LOG_FILE_NAME_CONVERT set",
                "They would be copied to the standby and fight with OMF. Use the 'convert' layout or clear them.")
    if f.p("db_recovery_file_dest") and not prof.fra_dest:
        rep.add(FAIL, "Primary uses a recovery area but the standby recovery area is empty",
                "Set a standby recovery area destination (the copied parameter would point to the primary's path).")
    if prof.flashback_standby and f.flashback_on == "NO":
        rep.add(INFO, "Flashback Database is off on the primary",
                "Not required to build, but needed for REINSTATE after a failover.")
    if f.arch_week_bytes == 0:
        rep.add(INFO, "No archived-log history in the last 7 days", "FRA sizing suggestion is only a minimum.")

    # ---- options against version ------------------------------------------------
    _m, adj = versions.effective_dup_method(f.ver, prof.dup_method)
    if adj:
        rep.add(INFO, "Duplicate method adjusted to image copies for this release", adj)
    if prof.transport == "FASTSYNC" and not f.supports_fastsync:
        rep.add(FAIL, "FASTSYNC needs Oracle 12.1 or later")

    # ---- storage mapping ---------------------------------------------------------
    try:
        cfs = rmangen.standby_control_files(prof, f)
        rep.add(OK, "Standby control files: " + ", ".join(cfs))
    except ValueError as e:
        rep.add(FAIL, "Standby control file locations cannot be derived", str(e))
    if prof.layout == "convert":
        for d in f.df_dirs:
            if rmangen.apply_convert(d + "/x", prof.convert_db) is None:
                rep.add(FAIL, "No datafile convert pair covers " + d)
        if f.asm_primary:
            rep.add(FAIL, "Convert layout cannot map ASM file names", "Use the OMF layout when the primary is on ASM.")
        for d in f.lf_dirs:
            if rmangen.apply_convert(d + "/x", prof.convert_log or prof.convert_db) is None:
                rep.add(WARN, "No logfile convert pair covers " + d)

    # ---- TDE ------------------------------------------------------------------------
    tde_dir = ""
    row = f.tde_root_row()
    if f.tde_in_use() or (row and row[2] in ("OPEN", "OPEN_NO_MASTER_KEY")):
        wtype = row[3] if row and len(row) > 3 else "UNKNOWN"
        wrl = row[1] if row else ""
        status = row[2] if row else ""
        rep.add(INFO, "TDE is in use", "wallet type=%s, status=%s, location=%s (encrypted tablespaces: %d, encrypted columns: %d)"
                % (wtype, status, wrl or "?", f.tde_ts, f.tde_cols))
        if prof.tde_mode == "manual":
            rep.add(WARN, "TDE mode is manual", "You must place a working wallet on the standby before the duplicate.")
        else:
            if row and row[0] != "FILE":
                rep.add(FAIL, "TDE keystore type is %s" % row[0], "Only FILE keystores are copied automatically. Choose manual TDE mode.")
            elif not wrl:
                rep.add(FAIL, "TDE wallet location is unknown", "Choose manual TDE mode or open the wallet on the primary.")
            elif status not in ("OPEN", "OPEN_NO_MASTER_KEY"):
                rep.add(FAIL, "TDE wallet is %s on the primary" % status, "Open the wallet before building the standby.")
            elif wtype == "PASSWORD":
                rep.add(FAIL, "TDE wallet is password-based",
                        "The standby auxiliary instance must open it without a password. Create a (non-local) auto-login keystore first, or use manual TDE mode.")
            elif wtype == "LOCAL_AUTOLOGIN":
                rep.add(FAIL, "TDE wallet is a LOCAL auto-login wallet",
                        "A local auto-login wallet works only on the host that created it. Create a non-local AUTO_LOGIN keystore, or use manual TDE mode.")
            else:
                tde_dir = wrl
                rep.add(OK, "TDE wallet can be copied", "Directory %s" % wrl)
                if wtype == "UNKNOWN":
                    rep.add(WARN, "Wallet type cannot be read on this release", "cwallet.sso must exist and must not be a LOCAL auto-login file.")

    # ---- host probes -----------------------------------------------------------------
    fs_paths_s: List[str] = []
    try:
        fs_paths_s = rmangen.standby_dirs_to_create(prof, f)
    except ValueError:
        pass  # already reported as a control file failure
    # ASM-free checks for standby are separate (asmcmd).
    log("Probing the primary and the standby host ...")
    po, so = util.in_parallel(
        lambda: ora.script(P, host_probe_script(P, S, [], prof.compare_patches, tde_dir), timeout=300),
        lambda: ora.script(S, host_probe_script(S, P, fs_paths_s, prof.compare_patches), timeout=300))
    rep.hosts["primary"] = {"user": po.val("user"), "sqlplus": po.val("sqlplus")}
    rep.hosts["standby"] = {"user": so.val("user"), "sqlplus": so.val("sqlplus")}

    for who, o, h in (("Primary", po, P), ("Standby", so, S)):
        if o.val("oh_ok") != "1":
            rep.add(FAIL, "%s: %s/bin/oracle not found or not executable" % (who, h.oracle_home))
        else:
            rep.add(OK, "%s: Oracle home found" % who, "OS user %s" % o.val("user").split("|")[0])
        if o.val("resolve") == "":
            rep.add(FAIL, "%s: cannot resolve the other server's host name" % who,
                    "Add it to DNS or /etc/hosts; tnsnames.ora entries use host names.")
        if o.val("lsnr", "0") == "0":
            rep.add(WARN if who == "Standby" else FAIL, "%s: no listener process is running" % who,
                    "Build stage 2 starts it." if who == "Standby" and not h.grid_home else
                    "Start it first; a listener must be running on both servers.")
    for who, o, target, there in (("Primary", po, S, so), ("Standby", so, P, po)):
        if there.val("lsnr", "0") == "0" or not o.val("tcp"):
            continue                                     # nothing listens there; already reported above
        address = "%s:%d" % (target.host, int(target.listener_port))
        if o.val("tcp") == "ok":
            rep.add(OK, "%s: can connect to the other server's listener (%s)" % (who, address))
        else:
            rep.add(FAIL, "%s: cannot connect to the other server's listener (%s)" % (who, address),
                    "A listener process runs there, so check the listener port and the firewall. With firewalld, as root on %s:\n"
                    "firewall-cmd --permanent --add-port=%d/tcp && firewall-cmd --reload" % (target.host, int(target.listener_port)))

    pos, sos = po.val("os"), so.val("os")
    if pos and sos and pos != sos:
        rep.add(FAIL, "Operating system / architecture differ", "%s vs %s" % (pos, sos))
    vp, vs = _sqlplus_ver(po.val("sqlplus")), _sqlplus_ver(so.val("sqlplus"))
    if vp and vs:
        if util.parse_version(vp) != util.parse_version(vs):
            rep.add(FAIL, "Oracle home release differs", "primary %s, standby %s" % (vp, vs))
        elif vp != vs:
            rep.add(WARN, "Oracle home version differs", "primary %s, standby %s (different update level)" % (vp, vs))
        else:
            rep.add(OK, "Same Oracle release on both servers (%s)" % vp)
    if prof.compare_patches:
        pa, pb = po.val("opatch"), so.val("opatch")
        if pa and pb:
            if pa != pb:
                rep.add(WARN, "Installed patch lists differ",
                        "primary only: %s | standby only: %s" % (
                            ",".join(sorted(set(pa.split(",")) - set(pb.split(",")) - {""})) or "-",
                            ",".join(sorted(set(pb.split(",")) - set(pa.split(",")) - {""})) or "-"))
            else:
                rep.add(OK, "Installed patch lists are identical")
        else:
            rep.add(INFO, "Patch lists not compared", "opatch lspatches returned nothing on one server.")
    try:
        skew = abs(int(po.val("epoch", "0")) - int(so.val("epoch", "0")))
        if skew > 5:
            rep.add(WARN, "Clock difference between the servers is %d s" % skew, "Use NTP/chrony on both servers.")
    except ValueError:
        pass
    try:
        mem_kb = int(so.val("memkb", "0"))
        if f.sga_bytes and mem_kb and mem_kb * 1024 < f.sga_bytes:
            rep.add(WARN, "Standby has less RAM (%s) than the primary SGA (%s)" % (
                util.fmt_bytes(mem_kb * 1024), util.fmt_bytes(f.sga_bytes)))
    except ValueError:
        pass
    if so.val("pmon", "0") != "0":
        st = ora.sql(S, "select 'DGB|st|'||status from v$instance;", check=False).val("st")
        if st == "STARTED":
            rep.add(INFO, "Standby instance %s is already started (NOMOUNT)" % S.oracle_sid)
        else:
            rep.add(FAIL, "Standby instance %s is already running (%s)" % (S.oracle_sid, st or "unknown state"),
                    "Stop it first, or choose another ORACLE_SID. The build will not touch a running database.")

    # file system space on the standby
    total = f.df_total
    data_path = prof.data_dest.rstrip("/") if prof.layout == "omf" else (
        prof.convert_db[0][1].rstrip("/") if prof.convert_db else "")
    for r in so.all("fs"):
        if len(r) < 4:
            continue
        path, near, free_kb, writable = r[0], r[1], int(r[2] or 0), r[3]
        free = free_kb * 1024
        if writable != "1":
            rep.add(FAIL, "Standby: %s is not writable by the Oracle user" % near, "needed for %s" % path)
        elif data_path and path == data_path and not path.startswith("+"):
            if free < total:
                rep.add(FAIL, "Standby: only %s free under %s, datafiles need %s" % (
                    util.fmt_bytes(free), near, util.fmt_bytes(total)))
            else:
                rep.add(OK, "Standby: %s free under %s (need %s)" % (util.fmt_bytes(free), near, util.fmt_bytes(total)))

    # ASM space on the standby
    need_asm = [d for d in (prof.data_dest, prof.redo_dest, prof.fra_dest) if d.startswith("+")]
    if need_asm:
        if not S.grid_home:
            rep.add(WARN, "ASM space on the standby not checked", "Set GRID_HOME to enable the asmcmd check.")
        else:
            ao = ora.script(S, "asmcmd lsdg 2>&1\n", grid=True, timeout=120)
            dgs = parse_lsdg(ao.raw)
            if not dgs:
                rep.add(WARN, "Could not read ASM disk groups with asmcmd",
                        "The Oracle user needs the ASM group (asmdba). Output: " + ao.raw.strip()[:200])
            else:
                for d in sorted({rmangen.dg_of(x).lstrip("+") for x in need_asm}):
                    info = dgs.get(d)
                    if not info:
                        rep.add(FAIL, "ASM disk group +%s does not exist on the standby" % d)
                        continue
                    usable = (info["usable_mb"] or info["free_mb"]) * 1024 * 1024
                    if d == rmangen.dg_of(prof.data_dest).lstrip("+") and usable < total:
                        rep.add(FAIL, "+%s has %s usable, datafiles need %s" % (d, util.fmt_bytes(usable), util.fmt_bytes(total)))
                    else:
                        rep.add(OK, "+%s has %s usable" % (d, util.fmt_bytes(usable)))

    # SYS password through the primary listener (EZ connect, no tnsnames needed)
    if secret:
        perr = util.check_secret(secret)
        if perr:
            rep.add(FAIL, perr)
        else:
            svc = f.service_name(P.db_unique_name)
            o = ora.script(P, pw_check_script(P.host, int(P.listener_port), svc), secret=secret, timeout=60)
            if o.val("pwok"):
                rep.add(OK, "SYS password accepted through the primary listener", "service %s port %s" % (svc, P.listener_port))
            else:
                rep.add(FAIL, "Cannot log in as SYS through the primary listener",
                        (o.raw.strip().splitlines() or ["no output"])[-1][:200])
    else:
        rep.add(WARN, "SYS password not checked", "Enter it in the top bar to verify the login and listener service.")

    if tde_dir:
        for fn in ("cwallet.sso", "ewallet.p12"):
            if po.val("tdefile") and not any(r[0] == fn and r[1] == "1" for r in po.all("tdefile")):
                rep.add(FAIL if fn == "cwallet.sso" else WARN,
                        "%s not found in the wallet directory" % fn, tde_dir)


    # ---- build method ---------------------------------------------------------------
    if prof.build_method == "restore_service":
        if f.ver < (19, 0):
            rep.add(FAIL, "RESTORE FROM SERVICE method needs Oracle 19c or later (primary is %s)" % f.version_str,
                    "Choose the backup_restore method (level 0 + incremental) for older releases.")
        else:
            rep.add(OK, "Build method: RESTORE FROM SERVICE (resumable batches)",
                    "Not run against a real database by the authors of this tool - preview the RMAN steps first.")
            rep.add(INFO, "Archived redo must be kept on the primary until the standby has applied it",
                    "The datafiles are copied while the primary is open; redo from the start of the copy is needed.")
    elif prof.build_method == "backup_restore":
        rep.add(INFO, "Build method: backup + incremental through %s" % prof.stage_dir,
                "Needs free space for a level 0 backup plus archived logs in that directory.")
        if f.ver >= (19, 0):
            rep.add(INFO, "This release supports RESTORE FROM SERVICE", "It needs no staging directory; consider it instead.")
        probe = "%s/.dgb_probe_%s" % (prof.stage_dir.rstrip("/"), uuid.uuid4().hex[:8])
        po2 = ora.script(P, "test -d %s && test -w %s && touch %s && emit probe 1 && emit freekb \"$(df -Pk %s | awk 'NR==2{print $4}')\"\n"
                         % (util.sh(prof.stage_dir), util.sh(prof.stage_dir), util.sh(probe), util.sh(prof.stage_dir)), timeout=60)
        if po2.val("probe") != "1":
            rep.add(FAIL, "Staging directory %s is not a writable directory on the primary host" % prof.stage_dir)
        else:
            so2 = ora.script(S, "test -f %s && test -r %s && test -w %s && emit probe 1\n"
                             % (util.sh(probe), util.sh(probe), util.sh(prof.stage_dir)), timeout=60)
            if so2.val("probe") != "1":
                rep.add(FAIL, "Staging directory is not shared between the servers",
                        "A probe file written on the primary host is not visible (or the directory is not writable) on the "
                        "standby host. The directory must be the same NFS/shared path on both.")
            else:
                free = int(po2.val("freekb", "0") or 0) * 1024
                lvl = WARN if free < f.df_total and prof.dup_method != "compressed" else INFO
                rep.add(OK, "Staging directory is shared and writable on both servers",
                        "%s free; database size %s (a compressed backup is usually smaller)" % (util.fmt_bytes(free), util.fmt_bytes(f.df_total)))
                if lvl == WARN:
                    rep.add(WARN, "Free space in the staging directory is smaller than the database",
                            "Use the compressed method or a bigger directory.")
        ora.script(P, "rm -f %s\n" % util.sh(probe), timeout=60)

    # ---- source standby (optional) and big-database plan -------------------------------
    if prof.use_source:
        check_source(ora, prof, f, secret, rep, log)
    try:
        fra_bytes = util.parse_size(f.p("db_recovery_file_dest_size")) if f.p("db_recovery_file_dest_size") else 0
    except ValueError:
        fra_bytes = 0
    for it in planner.plan(f.df_total, f.df_max, f.daily_archive_bytes(), int(prof.net_mbps or 0), fra_bytes,
                           prof.use_source, int(prof.channels), prof.section_size):
        rep.add(it.level, "Plan: " + it.title, it.detail)

    rep.suggestions.update(build_suggestions(prof, f, int(so.val("nproc", "2") or 2)))
    plan = rmangen.srl_plan(f)
    if plan and prof.create_srl:
        rep.add(INFO, "Standby redo logs will be added on the primary",
                ", ".join("thread %d: %d x %s" % (t, n, util.fmt_bytes(sz)) for t, sz, n in plan))
    return rep
