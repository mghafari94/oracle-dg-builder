"""The build stages.

Every stage can be previewed (``preview``) without touching a server, and run
(``run``) against the real servers.  Stages are idempotent: they look at the
current state first and only change what is missing, so a failed build can be
continued by running the same stage again.
"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from . import facts as factsmod
from . import netconf, progress, rmangen, util, versions
from .facts import Facts
from .models import HostCfg, Profile, validate
from .remote import Ora, Out, sqlplus_block, sqlplus_remote_block
from . import job as jobmod
from . import methods
from .transport import Transport, TransportError


class StageError(Exception):
    pass


@dataclass
class Ctx:
    prof: Profile
    ora: Ora
    tr: Transport
    secret: str = ""
    log: Callable[[str], None] = lambda s: None
    confirm: Callable[[str, str], bool] = lambda title, msg: False
    facts: Optional[Facts] = None
    sleep: Callable[[float], None] = time.sleep
    on_progress: Callable[["progress.Progress"], None] = lambda p: None
    on_job: Callable[[str, str, str], None] = lambda host, name, state: None      # state: running | copied | failed
    attach_only: bool = False          # reconnect to a job of an earlier run; never start a new copy

    def need_facts(self, refresh: bool = False) -> Facts:
        if self.facts is None or refresh:
            self.log("Reading primary database facts ...")
            self.facts = factsmod.gather(self.ora, self.prof.primary)
        return self.facts

    def need_secret(self) -> str:
        err = util.check_secret(self.secret)
        if err:
            raise StageError(err)
        return self.secret


# ============================================================================ script builders
def rman_script(prim_alias: str, stby_alias: str, run_block: str) -> str:
    return ("{ printf 'connect target sys/\"%%s\"@%s\\n' \"$DGB_PW\"; "
            "printf 'connect auxiliary sys/\"%%s\"@%s\\n' \"$DGB_PW\"; "
            "cat <<'DGBRMAN'\n%s\nexit;\nDGBRMAN\n} | rman 2>&1\n"
            "rc=${PIPESTATUS[1]}\nemit rman_rc \"$rc\"\nexit \"$rc\"\n") % (prim_alias, stby_alias, run_block)


def dgmgrl_script(alias: str, commands: List[str]) -> str:
    return ("{ printf 'connect sys/\"%%s\"@%s\\n' \"$DGB_PW\"; cat <<'DGBDG'\n%s\nexit\nDGBDG\n} | dgmgrl -silent 2>&1\n"
            % (alias, "\n".join(commands)))


def broker_status(text: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Parse 'show configuration' output -> (status word, [(db name, role text)])."""
    m = re.search(r"Configuration Status:\s*\n\s*([A-Z_]+)", text)
    status = m.group(1) if m else ""
    members = []
    # the member list is headed "Members:" from 12.2 on and "Databases:" in older releases
    mem = re.search(r"(?:Members|Databases):\s*\n(.*?)(?:\n\s*\n|Fast-Start)", text, re.S)
    if mem:
        for name, role in re.findall(r"^\s+([A-Za-z0-9_]+)\s+-\s+(.+?)\s*$", mem.group(1), re.M):
            members.append((name, role))
    return status, members


def broker_missing(text: str) -> bool:
    return bool(re.search(r"(ORA|DGM)-16532", text))


# ============================================================================ stage 1: primary
def srl_statements(redo: Dict[int, Tuple[int, int, int]], have: Dict[int, Tuple[int, int]], max_group: int,
                   file_spec: Callable[[int, int], str]) -> List[str]:
    """Build ALTER DATABASE ADD STANDBY LOGFILE statements.  file_spec(thread, group) -> '' or "('...')"."""
    f = Facts()
    f.redo, f.srl = redo, have
    stmts = []
    grp = max_group
    for t, size, n in rmangen.srl_plan(f):
        for _ in range(n):
            grp += 1
            spec = file_spec(t, grp)
            stmts.append("alter database add standby logfile thread %d group %d %ssize %d;" % (
                t, grp, (spec + " ") if spec else "", size))
    return stmts


def primary_srl_spec(facts: Facts) -> Callable[[int, int], str]:
    omf = bool(facts.p("db_create_online_log_dest_1") or facts.p("db_create_file_dest"))
    first = facts.lf_first
    if first.startswith("+"):
        dg = rmangen.dg_of(first)
        return lambda t, g: "('%s')" % dg
    if omf:
        return lambda t, g: ""
    d = facts.lf_dirs[0] if facts.lf_dirs else (first.rsplit("/", 1)[0] if "/" in first else "")
    return lambda t, g: "('%s/srl%d_%d.log')" % (d, t, g)


def primary_statements(prof: Profile, facts: Facts) -> List[str]:
    P, S = prof.primary, prof.standby
    st: List[str] = []
    if facts.force_logging != "YES":
        st.append("alter database force logging;")
    if facts.p("standby_file_management").upper() != "AUTO":
        st.append("alter system set standby_file_management=AUTO scope=both;")
    merged = rmangen.merge_dg_config(facts.p("log_archive_config"), P.db_unique_name, S.db_unique_name)
    if merged != facts.p("log_archive_config"):
        st.append("alter system set log_archive_config='%s' scope=both;" % merged)
    broker_running = facts.p("dg_broker_start").upper() == "TRUE"
    f1 = facts.p("dg_broker_config_file1")
    needs_shared = facts.is_rac or facts.asm_primary
    if needs_shared and not broker_running and (not f1 or "/dbs/" in f1):
        dest = facts.df_dgs[0] if facts.df_dgs else "+DATA"
        b1, b2 = rmangen.broker_files(P.db_unique_name, dest, P.oracle_home)
        st.append("alter system set dg_broker_config_file1='%s' scope=both;" % b1)
        st.append("alter system set dg_broker_config_file2='%s' scope=both;" % b2)
    if not broker_running:
        st.append("alter system set dg_broker_start=TRUE scope=both;")
    if prof.create_srl:
        st += srl_statements(facts.redo, facts.srl, facts.max_group, primary_srl_spec(facts))
    return st


def stage_primary(ctx: Ctx, preview: bool = False) -> str:
    f = ctx.need_facts(refresh=not preview)
    st = primary_statements(ctx.prof, f)
    text = "-- on %s as SYSDBA (OS authentication)\n%s\n" % (ctx.prof.primary.host, "\n".join(st) or "-- nothing to change")
    if preview:
        return text
    if f.role != "PRIMARY" or f.open_mode != "READ WRITE":
        raise StageError("the configured primary must be a PRIMARY database open READ WRITE")
    if f.log_mode != "ARCHIVELOG":
        raise StageError("primary is not in ARCHIVELOG mode")
    if not st:
        ctx.log("Primary is already prepared - nothing to change.")
        return "primary already prepared"
    for s in st:
        ctx.log("  " + s)
    ctx.ora.sql(ctx.prof.primary, "\n".join(st), stop_on_error=True)
    ctx.log("Re-reading primary facts to confirm ...")
    f2 = ctx.need_facts(refresh=True)
    left = primary_statements(ctx.prof, f2)
    if left:
        raise StageError("primary still needs changes after the run: %s" % "; ".join(left))
    return "%d statement(s) applied on the primary" % len(st)


# ============================================================================ stage 2: network
def _services(ctx: Ctx, f: Facts):
    P, S = ctx.prof.primary, ctx.prof.standby
    return f.service_name(P.db_unique_name), f.service_name(S.db_unique_name)


def listener_entries_for(ctx: Ctx, f: Facts, which: str) -> List[Tuple[str, str, str]]:
    P, S = ctx.prof.primary, ctx.prof.standby
    dom = f.db_domain
    suffix = ("." + dom) if dom else ""
    if which == "standby":
        return [(f.service_name(S.db_unique_name), S.oracle_sid, S.oracle_home),
                ("%s_DGMGRL%s" % (S.db_unique_name, suffix), S.oracle_sid, S.oracle_home)]
    return [("%s_DGMGRL%s" % (P.db_unique_name, suffix), P.oracle_sid, P.oracle_home)]


def tns_path(h: HostCfg) -> str:
    return h.effective_tns_admin().rstrip("/") + "/tnsnames.ora"


def sqlnet_path(h: HostCfg) -> str:
    return h.effective_tns_admin().rstrip("/") + "/sqlnet.ora"


def _read_text(ctx: Ctx, h: HostCfg, path: str) -> Optional[str]:
    raw = ctx.tr.read_file(h, path)
    return None if raw is None else raw.decode("utf-8", "replace")


def _new_listener_ora(h: HostCfg) -> str:
    """A minimal listener.ora for a home that has none yet (software-only installation)."""
    return netconf.wrap("LISTENER " + h.listener_name,
                        "%s =\n  (DESCRIPTION_LIST =\n    (DESCRIPTION =\n"
                        "      (ADDRESS = (PROTOCOL = TCP)(HOST = %s)(PORT = %d))\n    )\n  )"
                        % (h.listener_name, h.host, int(h.listener_port)))


def _reload_listener(ctx: Ctx, h: HostCfg) -> None:
    """Reload the listener; start it when it is not running (not under Grid Infrastructure, which owns its listener)."""
    def lsnrctl(verb: str) -> Out:
        return ctx.ora.script(h, "lsnrctl %s %s 2>&1\n" % (verb, util.sh(h.listener_name)),
                              extra_home=h.effective_listener_home(), timeout=120)

    o = lsnrctl("reload")
    if not o.errors():
        ctx.log("  %s: listener %s reloaded" % (h.host, h.listener_name))
        return
    if "TNS-12541" not in o.errors():
        raise StageError("lsnrctl reload failed on %s: %s" % (h.host, "; ".join(o.errors())))
    if h.grid_home:
        raise StageError("listener %s is not running on %s. It belongs to Grid Infrastructure: start it with "
                         "'srvctl start listener' and run this stage again." % (h.listener_name, h.host))
    ctx.log("  %s: listener %s is not running - starting it" % (h.host, h.listener_name))
    o = lsnrctl("start")
    if o.errors():
        raise StageError("lsnrctl start failed on %s: %s\n%s" % (h.host, "; ".join(o.errors()), o.raw.strip()[-400:]))
    ctx.log("  %s: listener %s started" % (h.host, h.listener_name))


def _backup_and_write(ctx: Ctx, h: HostCfg, path: str, old: Optional[str], new: str) -> None:
    if old:
        ctx.tr.write_file(h, "%s.dgb.bak.%s" % (path, time.strftime("%Y%m%d%H%M%S")), old.encode(), None)
    ctx.tr.write_file(h, path, new.encode(), None)


def net_hosts(prof: Profile) -> List[HostCfg]:
    hs = [prof.primary, prof.standby]
    if prof.use_source:
        hs.append(prof.source)
    return hs


def _net_aliases(prof: Profile, f: Facts):
    out = [(prof.prim_alias, prof.primary, f.service_name(prof.primary.db_unique_name)),
           (prof.stby_alias, prof.standby, f.service_name(prof.standby.db_unique_name))]
    if prof.use_source:
        out.append((prof.source_alias, prof.source, f.service_name(prof.source.db_unique_name)))
    return out


def stage_network(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    P, S = prof.primary, prof.standby
    f = ctx.need_facts()
    aliases = _net_aliases(prof, f)
    lines = []
    for h in net_hosts(prof):
        lines.append("# %s: %s" % (h.host, tns_path(h)))
        for alias, ah, svc in aliases:
            lines.append(netconf.tns_entry(alias, ah.host, int(ah.listener_port), svc))
    for h, which in ((S, "standby"), (P, "primary")):
        lines.append("# %s: %s  (listener %s)" % (h.host, h.effective_listener_ora(), h.listener_name))
        lines.append(netconf.listener_entries("DGB %s" % h.db_unique_name, listener_entries_for(ctx, f, which)))
    text = "\n".join(lines)
    if preview:
        return text

    # tnsnames.ora on every server involved
    done_paths = set()
    for h in net_hosts(prof):
        path = tns_path(h)
        if (h.host, path) in done_paths:
            continue
        done_paths.add((h.host, path))
        old = _read_text(ctx, h, path)
        cur = old or ""
        changed_any = False
        for alias, ah, svc in aliases:
            cur, changed = netconf.upsert_tns(cur, alias, ah.host, int(ah.listener_port), svc)
            if not changed and netconf.has_unmanaged_alias(cur, alias):
                ctx.log("  %s: alias %s already defined outside DG Builder markers - left unchanged" % (h.host, alias))
            changed_any = changed_any or changed
        if changed_any:
            _backup_and_write(ctx, h, path, old, cur)
            ctx.log("  %s: tnsnames.ora updated (%s)" % (h.host, path))
        else:
            ctx.log("  %s: tnsnames.ora already correct" % h.host)

    # listener.ora static entries
    for h, which in ((S, "standby"), (P, "primary")):
        entries = listener_entries_for(ctx, f, which)
        path = h.effective_listener_ora()
        if not h.manage_listener:
            msg = ("Add these static entries to %s on %s (listener %s), then reload it:\n\n%s\n"
                   "Continue when this is done." % (path, h.host, h.listener_name,
                                                    netconf.listener_entries("DGB %s" % h.db_unique_name, entries)))
            ctx.log(msg)
            if not ctx.confirm("Manual listener step on %s" % h.host, msg):
                raise StageError("stopped: listener entries on %s were not confirmed" % h.host)
            continue
        old = _read_text(ctx, h, path)
        if old is None:
            if ctx.ora.script(h, "if [ -e %s ]; then emit exists 1; fi\n" % util.sh(path), timeout=60).val("exists"):
                raise StageError("%s on %s cannot be read by the Oracle user. Fix its permissions or choose manual "
                                 "listener handling." % (path, h.host))
            ctx.log("  %s: no listener.ora yet - creating %s" % (h.host, path))
        try:
            new = netconf.upsert_listener(_new_listener_ora(h) if old is None else old, h.listener_name, "DGB %s" % h.db_unique_name, entries)
        except ValueError as e:
            raise StageError("%s on %s: %s" % (path, h.host, e))
        if new != old:
            _backup_and_write(ctx, h, path, old, new)
            ctx.log("  %s: listener.ora updated (%s)" % (h.host, path))
        else:
            ctx.log("  %s: listener.ora already correct" % h.host)
        _reload_listener(ctx, h)

    # verify name resolution with tnsping from both servers
    for h in net_hosts(prof):
        for alias, _ah, _svc in aliases:
            o = ctx.ora.script(h, "tnsping %s 2>&1 | tail -3\n" % util.sh(alias), timeout=60)
            ok = "OK (" in o.raw
            ctx.log("  tnsping %s from %s: %s" % (alias, h.host, "OK" if ok else "FAILED"))
            if not ok:
                if alias == prof.stby_alias and h is P:
                    ctx.log("    (the standby listener must be running; details: %s)" % o.raw.strip().splitlines()[-1:])
                raise StageError("tnsping %s from %s failed: %s" % (alias, h.host, o.raw.strip()[-200:]))
    return "network configured on %d servers" % len(net_hosts(prof))


# ============================================================================ stage 3: standby prep
def standby_pfile(prof: Profile, f: Facts) -> str:
    sga = max(512 * 1024 ** 2, min(f.sga_bytes or 1024 ** 3, 1024 ** 3))
    sga_m = (sga // (1024 ** 2))
    lines = ["db_name='%s'" % f.db_name, "sga_target=%dM" % sga_m]
    if f.cdb:
        lines.append("enable_pluggable_database=TRUE")
    if f.p("wallet_root"):
        lines.append("wallet_root='%s'" % f.p("wallet_root"))
        lines.append("tde_configuration='KEYSTORE_CONFIGURATION=FILE'")
    return "\n".join(lines) + "\n"


def wallet_dir(prof: Profile, f: Facts) -> str:
    row = f.tde_root_row()
    return (row[1] if row else "").rstrip("/")


def need_tde_copy(prof: Profile, f: Facts) -> bool:
    row = f.tde_root_row()
    return bool(prof.tde_mode == "auto" and row and row[0] == "FILE"
                and (f.tde_in_use() or row[2] in ("OPEN", "OPEN_NO_MASTER_KEY")) and row[1])


def standby_prep_script(prof: Profile, f: Facts, pfile_path: str, start_instance: bool, have_pwfile: bool = False) -> str:
    dirs = rmangen.standby_dirs_to_create(prof, f)
    L = []
    for d in dirs:
        L.append("mkdir -p %s || { echo 'DGB|mkdir_failed|%s'; exit 1; }" % (util.sh(d), d))
    if have_pwfile:
        L.append('test -s "$ORACLE_HOME/dbs/orapw$ORACLE_SID" || { echo "DGB|pwfile_missing|1"; exit 1; }')
        L.append('chmod 640 "$ORACLE_HOME/dbs/orapw$ORACLE_SID" 2>/dev/null')
    else:
        L.append('orapwd file="$ORACLE_HOME/dbs/orapw$ORACLE_SID" password="$DGB_PW" force=y 2>&1 || exit 1')
        L.append('chmod 640 "$ORACLE_HOME/dbs/orapw$ORACLE_SID" 2>/dev/null')
    L.append("emit pwfile_ok 1")
    if start_instance and prof.build_method != "duplicate":
        L.append("cat > %s <<'DGBPFILE'\n%sDGBPFILE" % (util.sh(pfile_path), methods.full_pfile(prof, f)))
        L.append(sqlplus_block("create spfile from pfile='%s';\nstartup nomount\nselect 'DGB|st|'||status from v$instance;" % pfile_path,
                               stop_on_error=True).rstrip("\n"))
        L.append("rm -f %s" % util.sh(pfile_path))
    elif start_instance:
        L.append("cat > %s <<'DGBPFILE'\n%sDGBPFILE" % (util.sh(pfile_path), standby_pfile(prof, f)))
        L.append(sqlplus_block("startup nomount pfile='%s'\nselect 'DGB|st|'||status from v$instance;" % pfile_path,
                               stop_on_error=True).rstrip("\n"))
        L.append("rm -f %s" % util.sh(pfile_path))
    return "\n".join(L) + "\n"


def stage_standby(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    S = prof.standby
    f = ctx.need_facts()
    pfile_path = "/tmp/dgb_init_%s.ora" % S.oracle_sid
    text = ("-- password file: the primary's orapw file is copied to the standby when it exists as a file in\n"
            "-- $ORACLE_HOME/dbs (the Data Guard standard); otherwise orapwd creates it.\n"
            + standby_prep_script(prof, f, pfile_path, True, True))
    if need_tde_copy(prof, f):
        text += "\n-- TDE: copy cwallet.sso and ewallet.p12 from %s:%s to %s:%s (through this PC's memory)\n" % (
            prof.dup_host.host, wallet_dir(prof, f), S.host, prof.wallet_target or wallet_dir(prof, f))
    if preview:
        return text
    secret = ctx.need_secret()

    # state of the standby instance
    o = ctx.ora.script(S, 'echo "DGB|pmon|$(ps -eo args | grep -c "^ora_pmon_${ORACLE_SID}\\$")"\n')
    running = o.val("pmon", "0") != "0"
    if running:
        st = ctx.ora.sql(S, "select 'DGB|st|'||status from v$instance;", check=False).val("st")
        if st != "STARTED":
            raise StageError("standby instance %s is running in state %s - stop it first (this app never stops a running database)" % (S.oracle_sid, st or "unknown"))
        ctx.log("  standby instance is already in NOMOUNT")

    # TDE wallet
    if need_tde_copy(prof, f):
        src = wallet_dir(prof, f)
        dst = (prof.wallet_target or src).rstrip("/")
        if f.p("wallet_root") and dst != src:
            raise StageError("with WALLET_ROOT the wallet directory on the standby must equal the primary's (%s)" % src)
        ctx.log("  copying TDE wallet files %s -> %s" % (src, dst))
        o = ctx.ora.script(S, "umask 077; mkdir -p %s && chmod 700 %s && emit wdir_ok 1\n" % (util.sh(dst), util.sh(dst)))
        if o.val("wdir_ok") != "1":
            raise StageError("cannot create the wallet directory %s on the standby: %s" % (dst, o.raw.strip()[-200:]))
        copied = 0
        for fn in ("cwallet.sso", "ewallet.p12"):
            data = ctx.tr.read_file(prof.dup_host, "%s/%s" % (src, fn))
            if data is None:
                if fn == "cwallet.sso":
                    raise StageError("%s/%s not found on the %s" % (src, fn, "source standby" if prof.use_source else "primary"))
                continue
            ctx.tr.write_file(S, "%s/%s" % (dst, fn), data, "600")
            copied += 1
            ctx.log("    %s (%d bytes)" % (fn, len(data)))
            del data
        if not f.p("wallet_root"):
            sq = sqlnet_path(S)
            old = _read_text(ctx, S, sq)
            new, changed = netconf.upsert_wallet_location(old or "", dst)
            if changed:
                _backup_and_write(ctx, S, sq, old, new)
                ctx.log("  sqlnet.ora: ENCRYPTION_WALLET_LOCATION set to %s" % dst)
            elif old and netconf.has_unmanaged_wallet_location(old):
                ctx.log("  sqlnet.ora already has a wallet location - left unchanged, please verify it points to %s" % dst)
    elif f.tde_in_use() and prof.tde_mode == "manual":
        ctx.log("  TDE in use: manual mode - make sure the wallet is in place on the standby")

    # password file: copy the source database's file (identical SYS credentials, and no orapwd password
    # complexity rules); fall back to orapwd when the file is not a plain file in $ORACLE_HOME/dbs (ASM, RAC)
    have_pw = False
    src_pw = "%s/dbs/orapw%s" % (prof.dup_host.oracle_home.rstrip("/"), prof.dup_host.oracle_sid)
    dst_pw = "%s/dbs/orapw%s" % (S.oracle_home.rstrip("/"), S.oracle_sid)
    data = ctx.tr.read_file(prof.dup_host, src_pw)
    if data:
        ctx.tr.write_file(S, dst_pw, data, "640")
        have_pw = True
        ctx.log("  password file copied from %s:%s (%d bytes)" % (prof.dup_host.host, src_pw, len(data)))
    else:
        ctx.log("  no password file at %s:%s - creating one with orapwd" % (prof.dup_host.host, src_pw))
    del data

    ctx.log("  creating directories, password file and starting the auxiliary instance ...")
    o = ctx.ora.script(S, standby_prep_script(prof, f, pfile_path, not running, have_pw), secret=secret, timeout=300)
    if o.val("pwfile_ok") != "1" or o.errors():
        err = o.errors() or o.raw.strip()[-300:]
        if "OPW-00029" in str(err):
            err = ("%s\nOracle 23ai/26ai enforces password complexity in orapwd. Use a SYS password with a digit, "
                   "an upper-case and a lower-case letter and a special character, or make the primary's password "
                   "file a plain file in $ORACLE_HOME/dbs so it can be copied." % err)
        raise StageError("standby preparation failed: %s" % err)
    if not running and o.val("st") != "STARTED":
        raise StageError("auxiliary instance did not reach NOMOUNT: %s" % o.raw.strip()[-300:])
    ctx.log("  auxiliary instance %s is in NOMOUNT" % S.oracle_sid)

    # login checks through the net service names (from the primary host)
    Hd = prof.dup_host
    for alias in sorted({prof.prim_alias, prof.dup_alias, prof.stby_alias}):
        o = ctx.ora.script(Hd, sqlplus_remote_block("select 'DGB|inst|'||status from v$instance;", alias),
                           secret=secret, timeout=90)
        if not o.val("inst"):
            raise StageError("cannot log in as SYS through %s from the RMAN host %s: %s" % (
                alias, Hd.host, util.mask(o.raw.strip()[-300:], [secret])))
        ctx.log("  SYS login through %s works (instance status %s)" % (alias, o.val("inst")))
    return "standby instance %s is in NOMOUNT, password file created" % S.oracle_sid


# ============================================================================ stage 4: duplicate
def job_name(prof: Profile) -> str:
    return "dup_" + prof.standby.db_unique_name.lower()


def stage_duplicate(ctx: Ctx, preview: bool = False) -> str:
    m = ctx.prof.build_method
    if m == "restore_service":
        return stage_restore_service(ctx, preview)
    if m == "backup_restore":
        return stage_backup_restore(ctx, preview)
    return stage_duplicate_active(ctx, preview)


def stage_duplicate_active(ctx: Ctx, preview: bool = False) -> str:
    """RMAN DUPLICATE as a detached job on the source host (survives SSH loss and application restarts)."""
    prof = ctx.prof
    Hd = prof.dup_host
    S = prof.standby
    f = ctx.need_facts()
    block = rmangen.build_duplicate(prof, f)
    _m, adj = versions.effective_dup_method(f.ver, prof.dup_method)
    text = ("-- RMAN runs DETACHED on %s (%s) as job %s; this application only polls it.\n"
            "-- The SYS password is passed through a private fifo, never in a file, argv or environment.\n"
            "connect target sys/<password>@%s\nconnect auxiliary sys/<password>@%s\n%s\n"
            % (Hd.host, "source standby" if prof.use_source else "primary", job_name(prof),
               prof.dup_alias, prof.stby_alias, block))
    if adj:
        text = "-- NOTE: %s\n%s" % (adj, text)
    if preview:
        return text
    secret = ctx.need_secret()
    name = job_name(prof)
    st_inst = _inst_state(ctx, S)

    cur = jobmod.poll(ctx.ora, Hd, name, -1)
    if cur.state == "running":
        ctx.log("A duplicate job is already running on %s - re-attaching (last %d log lines):" % (Hd.host, len(cur.lines)))
        return _follow_job(ctx, Hd, name, cur)
    if cur.state in ("done", "dead") and st_inst not in ("STARTED", ""):
        # the previous job ended and the standby was not re-prepared: report its result instead of starting over
        ctx.log("A finished duplicate job exists on %s - reading its result." % Hd.host)
        for line in cur.lines:
            ctx.log("  " + line)
        return _job_result(ctx, Hd, name, _rman_errors(cur.lines))
    if ctx.attach_only:
        raise StageError("there is no running or finished copy job %s on %s to reconnect to. Run 'Prepare standby' and "
                         "stage 4 to start the copy." % (name, Hd.host))
    if st_inst != "STARTED":
        raise StageError("the standby instance must be in NOMOUNT before the duplicate (state: %s). "
                         "Run 'Prepare standby' first." % (st_inst or "not running"))
    if adj:
        ctx.log("  note: " + adj)
    for line in block.splitlines():
        ctx.log("  " + line)
    ctx.log("Starting RMAN DUPLICATE as a detached job on %s ..." % Hd.host)
    run_sh = jobmod.run_script_text(Hd, name, prof.dup_alias, prof.stby_alias, block)
    try:
        r = jobmod.launch(ctx.ora, Hd, name, run_sh, secret, fresh=True, plan=[("copy", f.df_total)])
    except jobmod.JobError as e:
        raise StageError(str(e))
    ctx.log("  job %s %s. It keeps running if this connection drops or the application is closed; "
            "run this stage again to re-attach." % (name, r))
    first = jobmod.poll(ctx.ora, Hd, name, 0)
    return _follow_job(ctx, Hd, name, first)


ERR_RE = r"\s*((RMAN|ORA)-\d{5}|DGB-ERROR|DGB-WARN|DGB-STEP \S+ FAILED)"


def _rman_errors(lines) -> List[str]:
    return [l.strip() for l in lines if re.match(ERR_RE, l)]


def _follow_job(ctx: Ctx, h: HostCfg, name: str, first: "jobmod.JobState", resumable: bool = False,
                what: str = "RMAN DUPLICATE") -> str:
    """Show the log of a detached job until it ends and turn its result into a message or a StageError."""
    errs: List[str] = list(_rman_errors(first.lines))
    for line in first.lines:
        ctx.log("  " + line)
    pos = first.start + len(first.lines)
    ctx.on_job(h.host, name, "running")
    P, S = ctx.prof.primary, ctx.prof.standby
    meter = progress.Meter(ctx.ora, name, [h] if h in (P, S) and name != job_name(ctx.prof) else [h, S],
                           int(ctx.need_facts().p("db_block_size", "0") or 0))

    def log(line: str) -> None:
        if re.match(ERR_RE, line):
            errs.append(line.strip())
        ctx.log(line)

    def on_state(st: "jobmod.JobState") -> None:
        try:
            ctx.on_progress(meter.measure(st))
        except TransportError:
            pass                      # only the display; the next poll deals with a lost connection

    try:
        if first.state == "running" or pos < first.total:
            jobmod.follow(ctx.ora, h, name, pos, log, ctx.sleep, on_state=on_state)
    except jobmod.JobError as e:
        raise StageError(str(e))
    return _job_result(ctx, h, name, errs, resumable, what)


def _job_result(ctx: Ctx, h: HostCfg, name: str, errs: List[str], resumable: bool = False, what: str = "RMAN DUPLICATE") -> str:
    final = jobmod.poll(ctx.ora, h, name, 10 ** 9)
    try:
        msg = _finish_duplicate(errs, final, resumable, what)
    except StageError:
        ctx.on_job(h.host, name, "failed")
        raise
    ctx.on_job(h.host, name, "copied")
    ctx.on_progress(progress.Progress(name, 100, phase="finished"))
    return msg


def _finish_duplicate(errs: List[str], final: "jobmod.JobState", resumable: bool = False, what: str = "RMAN DUPLICATE") -> str:
    if final.state == "done" and final.rc == 0 and final.finished_marker:
        return "%s finished" % what
    if resumable:
        if final.state == "dead":
            raise StageError("the job process disappeared without an exit code (server reboot, kill, or logout cleanup by "
                             "systemd?). Finished steps are kept: run this stage again and answer Yes to resume.")
        raise StageError("%s failed (rc=%s). Last errors:\n%s\n\nFinished steps are kept. Fix the cause and run this "
                         "stage again; answer Yes to resume (completed steps are skipped)." % (what, final.rc, "\n".join(errs[-12:]) or "(see the log above)"))
    if final.state == "dead":
        raise StageError("the RMAN process disappeared without an exit code (server reboot, kill, or logout cleanup "
                         "by systemd?). See the log above. Clean up leftovers, run 'Prepare standby' and start the "
                         "duplicate again.")
    raise StageError("RMAN DUPLICATE failed (rc=%s). Last errors:\n%s\n\nA failed active duplicate cannot be resumed: "
                     "fix the cause, remove leftover files of the failed attempt yourself, run 'Prepare standby' and "
                     "start the duplicate again." % (final.rc, "\n".join(errs[-12:]) or "(see the log above)"))


# ---- restore from service / backup based methods (multi-step detached jobs)
def build_jobs(prof: Profile) -> List[Tuple[HostCfg, str]]:
    """(host, job name) of every detached job that the build method of the profile can start."""
    if prof.build_method == "duplicate":
        return [(prof.dup_host, job_name(prof))]
    jobs = [(prof.standby, methods.jn("rs_", prof))]
    if prof.build_method == "backup_restore":
        jobs.insert(0, (prof.primary, methods.jn("bk_", prof)))
        for k in range(1, int(prof.inc_rounds) + 1):
            jobs += [(prof.primary, methods.jn("ib%d_" % k, prof)), (prof.standby, methods.jn("ir%d_" % k, prof))]
    return jobs


def require_job(ctx: Ctx) -> None:
    """For 'Reconnect': at least one job of this build must exist on the servers."""
    jobs = build_jobs(ctx.prof)
    for h, name in jobs:
        st = jobmod.poll(ctx.ora, h, name, 10 ** 9)
        if st.state != "none":
            ctx.log("  job %s on %s: %s" % (name, h.host, st.state))
            return
    raise StageError("no build job was found on %s. The copy has not been started, or its job directory was removed."
                     % ", ".join(dict.fromkeys(h.host for h, _n in jobs)))


def abort_jobs(ctx: Ctx) -> List[str]:
    """Stop every running job of this build; returns the names of the jobs that were stopped."""
    return [name for h, name in build_jobs(ctx.prof) if jobmod.abort(ctx.ora, h, name)]


def _inst_state(ctx: Ctx, h: HostCfg) -> str:
    return ctx.ora.sql(h, "select 'DGB|st|'||status from v$instance;", check=False).val("st")


def _list_files(ctx: Ctx):
    o = ctx.ora.sql(ctx.prof.primary, methods.FILES_SQL)
    files = methods.parse_files(o)
    if not files:
        raise StageError("could not read V$DATAFILE on the primary")
    return files


def _run_steps(ctx: Ctx, h: HostCfg, name: str, steps, on_standby: bool) -> None:
    """Start (or resume, or re-attach to) a multi-step detached job and wait until it finishes."""
    secret = ctx.need_secret()
    cur = jobmod.poll(ctx.ora, h, name, -1)
    if cur.state == "running":
        ctx.log("Job %s is already running on %s - re-attaching (last %d log lines):" % (name, h.host, len(cur.lines)))
        _follow_job(ctx, h, name, cur, resumable=True, what="job " + name)
        return
    if (on_standby and cur.state == "done" and cur.rc == 0 and cur.finished_marker
            and _inst_state(ctx, ctx.prof.standby) != "STARTED"):
        ctx.log("Job %s has already finished on %s." % (name, h.host))
        _job_result(ctx, h, name, [], resumable=True, what="job " + name)
        return
    reset = True
    if cur.steps:
        todo = [s.id for s in steps if s.id not in cur.steps]
        if on_standby and _inst_state(ctx, ctx.prof.standby) == "STARTED":
            ctx.log("  old step markers of job %s ignored: the standby instance is in NOMOUNT (fresh start)" % name)
        elif ctx.confirm("Resume job %s?" % name,
                         ("An earlier run of job %s on %s finished these steps: %s.\nRemaining: %s.\n\n"
                          "Yes = resume (finished steps are skipped).\nNo = start over (backup files are NOT deleted).")
                         % (name, h.host, ", ".join(cur.steps), ", ".join(todo) or "none")):
            reset = False
            ctx.log("  resuming job %s; finished steps are skipped: %s" % (name, ", ".join(cur.steps)))
    run_sh = jobmod.steps_script_text(h, name, steps)
    try:
        r = jobmod.launch(ctx.ora, h, name, run_sh, secret, fresh=True, reset=reset,
                          plan=[(s.id, s.bytes) for s in steps])
    except jobmod.JobError as e:
        raise StageError(str(e))
    ctx.log("  job %s %s on %s. It keeps running if this connection drops or the application is closed; run this "
            "stage again to re-attach." % (name, r, h.host))
    first = jobmod.poll(ctx.ora, h, name, 0)
    _follow_job(ctx, h, name, first, resumable=True, what="job " + name)


def _check_standby_for_restore(ctx: Ctx) -> None:
    st = _inst_state(ctx, ctx.prof.standby)
    if st not in ("STARTED", "MOUNTED"):
        raise StageError("the standby instance must be in NOMOUNT (or MOUNTED when resuming) - state: %s. "
                         "Run 'Prepare standby' first." % (st or "not running"))


def _standby_done(ctx: Ctx, what: str) -> str:
    o = ctx.ora.sql(ctx.prof.standby, "select 'DGB|s|'||database_role||'|'||open_mode from v$database;", check=False)
    r = o.first("s")
    if not r or r[0] != "PHYSICAL STANDBY":
        raise StageError("%s finished but the standby role is %s, expected PHYSICAL STANDBY" % (what, r[0] if r else "unknown"))
    return "%s finished; the standby is mounted" % what


def stage_restore_service(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    S = prof.standby
    f = ctx.need_facts()
    if f.ver < (19, 0):
        raise StageError("RESTORE FROM SERVICE is only offered for Oracle 19c and later (primary is %s). "
                         "Use the backup_restore method." % f.version_str)
    files = _list_files(ctx)
    steps = methods.restore_service_steps(prof, files)
    name = methods.jn("rs_", prof)
    text = ("-- RESTORE FROM SERVICE runs DETACHED on the STANDBY host as a resumable job. Each batch of datafiles is one\n"
            "-- step; finished steps are skipped when you resume. RMAN connects to the standby with the SYS password.\n"
            + methods.describe(name, S.host, steps))
    if preview:
        return text
    _check_standby_for_restore(ctx)
    ctx.log("Datafiles: %d, batches: %d" % (len(files), len(methods.batches(files, int(prof.restore_batch)))))
    _run_steps(ctx, S, name, steps, True)
    return _standby_done(ctx, "RESTORE FROM SERVICE")


def _stage_dir_check(ctx: Ctx) -> None:
    D = ctx.prof.stage_dir.rstrip("/")
    probe = "%s/.dgb_probe_%s" % (D, uuid.uuid4().hex[:8])
    o = ctx.ora.script(ctx.prof.primary, "test -d %s && test -w %s && touch %s && emit probe 1\n" % (util.sh(D), util.sh(D), util.sh(probe)))
    if o.val("probe") != "1":
        raise StageError("staging directory %s is not a writable directory on the primary host" % D)
    try:
        o2 = ctx.ora.script(ctx.prof.standby, "test -f %s && test -r %s && emit probe 1\n" % (util.sh(probe), util.sh(probe)))
        if o2.val("probe") != "1":
            raise StageError("staging directory %s is not shared: a file created on the primary host is not visible on the "
                             "standby host. Use a directory that is mounted (NFS) at the same path on both servers." % D)
    finally:
        ctx.ora.script(ctx.prof.primary, "rm -f %s\n" % util.sh(probe))


def stage_backup_restore(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    P, S = prof.primary, prof.standby
    files = _list_files(ctx)
    p1 = methods.primary_backup_steps(prof, files)
    p2 = methods.standby_restore_steps(prof, files)
    n1, n2 = methods.jn("bk_", prof), methods.jn("rs_", prof)
    text = ("-- Backup based build through the shared directory %s (must be readable and writable at the same path on both\n"
            "-- servers). All jobs run DETACHED and are resumable.\n" % prof.stage_dir
            + methods.describe(n1, P.host, p1) + "\n" + methods.describe(n2, S.host, p2))
    for k in range(1, int(prof.inc_rounds) + 1):
        text += "\n-- incremental round %d: SCN is read from the standby when the round starts\n" % k
        text += methods.describe(methods.jn("ib%d_" % k, prof), P.host, methods.incremental_primary_steps(prof, k, 0))
        text += "\n" + methods.describe(methods.jn("ir%d_" % k, prof), S.host, methods.incremental_standby_steps(prof, k))
    if preview:
        return text
    _check_standby_for_restore(ctx)
    _stage_dir_check(ctx)
    ctx.log("Step 1: level 0 backup, archived logs and standby controlfile on the primary host")
    _run_steps(ctx, P, n1, p1, False)
    ctx.log("Step 2: restore on the standby host")
    _run_steps(ctx, S, n2, p2, True)
    for k in range(1, int(prof.inc_rounds) + 1):
        o = ctx.ora.sql(S, "select 'DGB|scn|'||min(checkpoint_change#) from v$datafile_header where file# > 0;")
        scn = o.val("scn").strip()
        if not scn.isdigit():
            raise StageError("could not read the standby datafile checkpoint SCN (%r)" % scn)
        ctx.log("Incremental round %d from SCN %s" % (k, scn))
        _run_steps(ctx, P, methods.jn("ib%d_" % k, prof), methods.incremental_primary_steps(prof, k, int(scn)), False)
        _run_steps(ctx, S, methods.jn("ir%d_" % k, prof), methods.incremental_standby_steps(prof, k), False)
    return _standby_done(ctx, "Backup based build")


# ============================================================================ stage 5: after duplicate
def standby_srl_spec(prof: Profile, f: Facts) -> Callable[[int, int], str]:
    if prof.layout == "omf":
        if prof.data_dest.startswith("+"):
            dg = rmangen.dg_of(prof.data_dest)
            return lambda t, g: "('%s')" % dg
        return lambda t, g: ""
    pairs = prof.convert_log or prof.convert_db
    base = f.lf_dirs[0] if f.lf_dirs else (prof.convert_db[0][0] if prof.convert_db else "/")
    dst = rmangen.apply_convert(base + "/x", pairs) or (base + "/x")
    d = dst.rsplit("/", 1)[0]
    return lambda t, g: "('%s/srl%d_%d.log')" % (d, t, g)


def clear_copied_destinations(params: Dict[str, str]) -> List[str]:
    """Redo transport destinations that came with the primary's spfile (it already ships redo to another standby).
    The broker refuses to add a member that has one (ORA-16698) and creates the destinations it needs itself."""
    if params.get("dg_broker_start", "").upper() == "TRUE":
        return []                                   # already managed by the broker
    return ["alter system set %s='' scope=both;" % n for n, v in sorted(params.items())
            if re.match(r"log_archive_dest_\d+$", n) and re.search(r"\bservice\s*=", v, re.I)]


def stage_post(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    S = prof.standby
    f = ctx.need_facts()
    if preview:
        stm = srl_statements(f.redo, {}, f.max_group, standby_srl_spec(prof, f)) if prof.create_srl else []
        extra = ["alter database flashback on;"] if prof.flashback_standby else []
        return "-- on %s as SYSDBA\n%s\n" % (S.host, "\n".join(stm + extra + ["alter system set dg_broker_start=TRUE scope=both;"]))
    o = ctx.ora.sql(S, """
select 'DGB|s|'||database_role||'|'||open_mode||'|'||flashback_on from v$database;
select 'DGB|srl|'||thread#||'|'||count(*)||'|'||max(bytes) from v$standby_log group by thread#, bytes;
select 'DGB|maxgrp|'||nvl(max(g),0) from (select group# g from v$log union all select group# from v$standby_log);
select 'DGB|sparam|'||name||'|'||value from v$parameter where name='dg_broker_start' or (name like 'log_archive_dest%' and lower(value) like '%service%');
""")
    r = o.first("s")
    if not r or r[0] != "PHYSICAL STANDBY":
        raise StageError("the standby database role is %s, expected PHYSICAL STANDBY - did the duplicate finish?" % (r[0] if r else "unknown"))
    have = factsmod.usable_srls(o.all("srl"), f.redo)
    maxgrp = int(o.val("maxgrp", "0") or 0)
    st: List[str] = []
    if prof.create_srl:
        st += srl_statements(f.redo, have, maxgrp, standby_srl_spec(prof, f))
    if prof.flashback_standby and r[2] == "NO":
        st.append("alter database flashback on;")
    st += clear_copied_destinations({x[0]: "|".join(x[1:]) for x in o.all("sparam")})
    st.append("alter system set dg_broker_start=TRUE scope=both;")
    for s in st:
        ctx.log("  " + s)
    ctx.ora.sql(S, "\n".join(st), stop_on_error=True)
    ctx.log("  If this server uses Oracle Restart/Grid, register the standby yourself, for example:")
    ctx.log("    srvctl add database -db %s -oraclehome %s -role PHYSICAL_STANDBY -startoption MOUNT"
            % (S.db_unique_name, S.oracle_home))
    return "standby is mounted, %d statement(s) applied" % len(st)


# ============================================================================ stage 6: broker
def broker_commands_new(prof: Profile) -> List[str]:
    P, S = prof.primary, prof.standby
    return [
        "create configuration '%s' as primary database is '%s' connect identifier is %s;"
        % (prof.config_name, P.db_unique_name, prof.prim_alias),
        versions.add_database_command(S.db_unique_name, prof.stby_alias),
        "enable configuration;",
    ]


def broker_commands_props(prof: Profile) -> List[str]:
    P, S = prof.primary, prof.standby
    cmds = []
    if prof.transport != "ASYNC":
        cmds.append("edit database '%s' set property LogXptMode='%s';" % (S.db_unique_name, prof.transport))
        cmds.append("edit database '%s' set property LogXptMode='%s';" % (P.db_unique_name, prof.transport))
    return cmds


def stage_broker(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    P, S = prof.primary, prof.standby
    cmds = broker_commands_new(prof) + broker_commands_props(prof)
    if prof.protection != "MaxPerformance":
        cmds.append("edit configuration set protection mode as %s;" % prof.protection)
    if preview:
        return "-- DGMGRL, connected to %s on %s\n%s\n" % (prof.prim_alias, P.host, "\n".join(cmds))
    secret = ctx.need_secret()

    def dg(commands, timeout=300) -> Out:
        return ctx.ora.script(P, dgmgrl_script(prof.prim_alias, commands), secret=secret, timeout=timeout)

    o = dg(["show configuration;"])
    if "ORA-01017" in o.raw or "invalid username" in o.raw.lower():
        raise StageError("DGMGRL login as SYS failed: check the SYS password")
    if broker_missing(o.raw):
        ctx.log("  no broker configuration yet - creating '%s'" % prof.config_name)
        new = dg(broker_commands_new(prof))
        _log_dgmgrl(ctx, new)
        _check_dgmgrl(new, "create configuration")
    else:
        status, members = broker_status(o.raw)
        names = {m[0].upper() for m in members}
        ctx.log("  existing configuration found, members: %s" % (", ".join(sorted(names)) or "none"))
        if S.db_unique_name.upper() in names:
            ctx.log("  %s is already a member - skipping ADD DATABASE" % S.db_unique_name)
        else:
            new = dg([versions.add_database_command(S.db_unique_name, prof.stby_alias),
                      "enable database '%s';" % S.db_unique_name])
            _log_dgmgrl(ctx, new)
            _check_dgmgrl(new, "add database")
    _require_member(ctx, dg, S.db_unique_name)
    props = broker_commands_props(prof)
    if props:
        _check_dgmgrl(dg(props), "set LogXptMode")

    status = ""
    for wait in (5, 10, 15, 20) + (30,) * 18:        # 10 minutes; short waits first, most configurations settle quickly
        o = dg(["show configuration;"])
        status, _members = broker_status(o.raw)
        ctx.log("  configuration status: %s" % (status or "unknown"))
        if status == "SUCCESS":
            break
        ctx.sleep(wait)
    if status != "SUCCESS":
        raise StageError("broker configuration did not reach SUCCESS in 10 minutes (last status %s).\n%s"
                         % (status or "unknown", o.raw[-800:]))
    mm = re.search(r"Protection Mode:\s*(\w+)", o.raw)
    cur_mode = mm.group(1) if mm else "MaxPerformance"
    if prof.protection != "MaxPerformance":
        if cur_mode.lower() != "maxperformance":
            ctx.log("  protection mode is already %s - not changing it (use the Role change tab)" % cur_mode)
        else:
            _check_dgmgrl(dg(["edit configuration set protection mode as %s;" % prof.protection]), "set protection mode")
            ctx.log("  protection mode set to %s" % prof.protection)
    return "broker configuration is SUCCESS"


def _log_dgmgrl(ctx: Ctx, o: Out) -> None:
    for l in o.raw.splitlines():
        if l.strip():
            ctx.log("    dgmgrl: " + l.rstrip())


def _require_member(ctx: Ctx, dg, name: str) -> None:
    """A configuration with only the primary reports SUCCESS, so check that the standby really joined."""
    o = dg(["show configuration;"])
    _status, members = broker_status(o.raw)
    if name.upper() not in {m[0].upper() for m in members}:
        raise StageError("the standby '%s' is not a member of the broker configuration (a configuration with only the primary "
                         "still shows SUCCESS).\nADD DATABASE gave no usable result - run it by hand to see the error:\n"
                         "  dgmgrl sys@<primary alias>\n  %s\n\n%s"
                         % (name, versions.add_database_command(name, "<standby alias>"), o.raw[-800:]))


def _check_dgmgrl(o: Out, what: str) -> None:
    bad = [l for l in o.raw.splitlines()
           if re.match(r"\s*(Error:\s*)?(ORA|DGM)-\d{5}", l) or l.strip() == "Failed." or l.startswith(("Syntax error", "Unable to connect"))]
    if bad:
        raise StageError("DGMGRL %s failed:\n%s" % (what, "\n".join(bad[-8:])))
    if o.rc != 0:
        raise StageError("DGMGRL %s exited with code %s:\n%s" % (what, o.rc, o.raw[-800:]))


# ============================================================================ stage 7: verify
def stage_verify(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    P, S = prof.primary, prof.standby
    if preview:
        return ("-- primary: alter system archive log current (x3)\n"
                "-- compare max(sequence#) per thread on %s with the last applied sequence on %s\n"
                "-- read V$DATAGUARD_STATS (transport lag / apply lag) on the standby\n" % (P.host, S.host))
    ctx.need_secret()
    ctx.ora.sql(P, "alter system archive log current;\nalter system archive log current;\nalter system archive log current;",
                stop_on_error=True)
    ctx.log("  3 log switches done on the primary")
    last = ""
    for wait in (5,) * 6 + (10,) * 15:               # 3 minutes
        pm, sm = util.in_parallel(lambda: ctx.ora.sql(P, factsmod.MAX_ARCHIVED_SQL % "max", check=False),
                                  lambda: ctx.ora.sql(S, factsmod.MAX_APPLIED_SQL, check=False))
        pmax = {int(r[0]): int(r[1]) for r in pm.all("max") if len(r) >= 2}
        sapp = {int(r[0]): int(r[1]) for r in sm.all("app") if len(r) >= 2}
        lag = {t: pmax[t] - sapp.get(t, 0) for t in pmax}
        last = ", ".join("thread %d: primary %d / applied %d" % (t, pmax[t], sapp.get(t, 0)) for t in sorted(pmax))
        if lag and all(v <= 2 for v in lag.values()):
            ctx.log("  " + last)
            break
        ctx.log("  waiting for apply: " + last)
        ctx.sleep(wait)
    else:
        raise StageError("redo is not being applied on the standby after 3 minutes (%s). Check 'show database' in DGMGRL and the standby alert log." % last)
    ds = ctx.ora.sql(S, "select 'DGB|dg|'||name||'|'||value from v$dataguard_stats where name in ('transport lag','apply lag');", check=False)
    for r in ds.all("dg"):
        ctx.log("  %s = %s" % (r[0], r[1] if len(r) > 1 else ""))
    return "standby is applying redo (%s)" % last


# ============================================================================ stage 8: optional ADG
def stage_adg(ctx: Ctx, preview: bool = False) -> str:
    prof = ctx.prof
    S = prof.standby
    f = ctx.need_facts()
    pdb = "\nalter pluggable database all open;" if f.cdb else ""
    cmds = ["edit database '%s' set state='apply-off';" % S.db_unique_name]
    sql = "alter database open read only;%s" % pdb
    text = ("-- DGMGRL: %s\n-- on the standby: %s\n-- DGMGRL: edit database '%s' set state='apply-on';\n"
            "-- LICENSE: real-time query needs the Active Data Guard option.\n" % (cmds[0], sql.strip(), S.db_unique_name))
    if preview:
        return text
    secret = ctx.need_secret()
    mode = (ctx.ora.sql(S, "select 'DGB|s|'||database_role||'|'||open_mode from v$database;", check=False).first("s")
            or ["", ""])[1]
    if mode.startswith("READ ONLY WITH APPLY"):
        return "standby is already open read only with apply on"
    if not ctx.confirm("Active Data Guard licence",
                       "Opening the standby read-only while it applies redo (real-time query) requires the Oracle "
                       "Active Data Guard option licence.\n\nContinue?"):
        raise StageError("stopped: Active Data Guard not confirmed")
    P = prof.primary

    def dg(commands) -> Out:
        return ctx.ora.script(P, dgmgrl_script(prof.prim_alias, commands), secret=secret, timeout=300)

    _check_dgmgrl(dg(cmds), "apply-off")
    apply_on = "edit database '%s' set state='apply-on';" % S.db_unique_name
    todo = [] if mode == "READ ONLY" else ["alter database open read only;"]      # READ ONLY: open, apply was off
    if f.cdb:
        todo.append("alter pluggable database all open;")
    try:
        if todo:
            ctx.ora.sql(S, "\n".join(todo))
    except Exception:
        ctx.log("  opening failed - switching Redo Apply on again")
        _check_dgmgrl(dg([apply_on]), "apply-on")          # never leave the standby without Redo Apply
        raise
    _check_dgmgrl(dg([apply_on]), "apply-on")
    return "standby is open read only with apply on"


# ============================================================================ runner
@dataclass
class Stage:
    id: str
    title: str
    run: Callable[[Ctx, bool], str]
    optional: bool = False
    note: str = ""


STAGES: List[Stage] = [
    Stage("primary", "1. Prepare primary", stage_primary,
          note="force logging, standby_file_management, log_archive_config, broker start, standby redo logs"),
    Stage("network", "2. Network (tnsnames + listener)", stage_network,
          note="tnsnames.ora on both servers, static listener entries, tnsping"),
    Stage("standby", "3. Prepare standby", stage_standby,
          note="directories, password file, TDE wallet, start auxiliary instance in NOMOUNT"),
    Stage("duplicate", "4. Copy the database (RMAN)", stage_duplicate,
          note="method from the profile: DUPLICATE FROM ACTIVE DATABASE / RESTORE FROM SERVICE (19c+) / backup + incremental"),
    Stage("post", "5. After duplicate", stage_post,
          note="standby redo logs, flashback, start the broker on the standby"),
    Stage("broker", "6. Data Guard broker", stage_broker,
          note="create or extend the configuration, transport mode, protection mode"),
    Stage("verify", "7. Verify", stage_verify, note="log switches and apply check"),
    Stage("adg", "8. Open read only (Active Data Guard)", stage_adg, optional=True,
          note="needs the Active Data Guard licence"),
]


def stage_by_id(sid: str) -> Stage:
    for s in STAGES:
        if s.id == sid:
            return s
    raise KeyError(sid)


def run_stage(ctx: Ctx, sid: str) -> str:
    errs = validate(ctx.prof)
    if errs:
        raise StageError("profile is not valid: " + "; ".join(errs))
    if ctx.prof.standby_kind == "logical":
        raise StageError("Physical build stages cannot run on a profile marked as logical standby")
    return stage_by_id(sid).run(ctx, False)


def preview_stage(ctx: Ctx, sid: str) -> str:
    errs = validate(ctx.prof)
    if errs:
        raise StageError("profile is not valid: " + "; ".join(errs))
    return stage_by_id(sid).run(ctx, True)
