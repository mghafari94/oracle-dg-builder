"""Auto-detect: fill the profile from the two servers.

Input: host, SSH user and password of the primary and the standby server (root works: the Oracle OS user is
found and used through ``sudo -n -u``).  Everything else is read from the servers:

* running instances (pmon processes) -> ORACLE_SID, ORACLE_HOME and the OS user that runs them
* /etc/oratab and the Oracle inventory -> Oracle homes on a server that has no instance yet (the standby)
* running listeners -> listener name, home and the port they really listen on
* the primary database (V$ views, OS authentication) -> DB_UNIQUE_NAME, file layout, ASM, sizes

Everything is read-only.  Values that cannot be read are PROPOSED (the standby SID and DB_UNIQUE_NAME) and are
reported as such, so the profile can be reviewed before any stage runs.
"""
from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from . import facts as factsmod
from . import prechecks, util, versions
from .models import HostCfg, Profile
from .remote import Ora, Out
from .transport import Transport

OK, INFO, WARN, FAIL = "OK", "INFO", "WARN", "FAIL"

# Read-only discovery script.  It needs no ORACLE_HOME.  DGB_ORATAB / DGB_ORAINST exist only so that the tests can
# point it at fake files; on a real server they are not set.
PROBE_SCRIPT = r'''#!/bin/bash
emit() { local IFS="|"; echo "DGB|$*"; }
ORATAB="${DGB_ORATAB:-/etc/oratab}"
ORAINST="${DGB_ORAINST:-/etc/oraInst.loc}"
homes=""
add_home() { case " $homes " in *" $1 "*) ;; *) homes="$homes $1";; esac; }
owner_of() { stat -c %U "$1" 2>/dev/null; }
listen_ports() {
  local pid="$1" inodes f
  inodes="$(ls -l /proc/$pid/fd 2>/dev/null | sed -n 's/.*socket:\[\([0-9]*\)\].*/\1/p' | tr '\n' ' ')"
  [ -n "$inodes" ] || return 0
  for f in /proc/net/tcp /proc/net/tcp6; do
    awk -v ids="$inodes" 'BEGIN { n = split(ids, a, " "); for (i = 1; i <= n; i++) s[a[i]] = 1 }
                          $4 == "0A" && ($10 in s) { split($2, p, ":"); print p[2] }' "$f" 2>/dev/null
  done | sort -u | while read -r hx; do echo $((16#$hx)); done
}

emit id "$(id -un)" "$(hostname)" "$(uname -m)"
emit os "$( (. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME") )"
emit cpu "$(nproc 2>/dev/null || echo 0)"
emit sudo "$(command -v sudo >/dev/null 2>&1 && echo yes || echo no)"

set -f
while read -r pid cmd; do
  case "$cmd" in ora_pmon_*|asm_pmon_*) ;; *) continue;; esac
  name="${cmd%% *}"
  kind="${name%%_pmon_*}"
  sid="${name#*_pmon_}"
  user="$(owner_of /proc/$pid)"
  exe="$(readlink /proc/$pid/exe 2>/dev/null)"; exe="${exe% (deleted)}"
  home=""
  case "$exe" in */bin/oracle) home="${exe%/bin/oracle}";; esac
  if [ -z "$home" ]; then
    home="$(tr '\0' '\n' < /proc/$pid/environ 2>/dev/null | sed -n 's/^ORACLE_HOME=//p' | head -1)"
  fi
  emit pmon "$user" "$kind" "$sid" "$home" "$pid"
  [ -n "$home" ] && add_home "$home"
done < <(ps -eo pid=,args= 2>/dev/null)

while read -r pid cmd; do
  first="${cmd%% *}"
  case "$first" in */tnslsnr|tnslsnr) ;; *) continue;; esac
  rest="${cmd#"$first"}"
  set -- $rest
  case "$1" in ""|-*) lname="LISTENER";; *) lname="$1";; esac
  home=""
  case "$first" in /*/bin/tnslsnr) home="${first%/bin/tnslsnr}";; esac
  if [ -z "$home" ]; then
    exe="$(readlink /proc/$pid/exe 2>/dev/null)"; exe="${exe% (deleted)}"
    case "$exe" in */bin/tnslsnr) home="${exe%/bin/tnslsnr}";; esac
  fi
  user="$(owner_of /proc/$pid)"
  tns="$(tr '\0' '\n' < /proc/$pid/environ 2>/dev/null | sed -n 's/^TNS_ADMIN=//p' | head -1)"
  ports="$(listen_ports $pid | paste -sd, -)"
  emit lsnr "$user" "$lname" "$home" "$pid" "$tns" "$ports"
  [ -n "$home" ] && add_home "$home"
done < <(ps -eo pid=,args= 2>/dev/null)
set +f

if [ -r "$ORATAB" ]; then
  while IFS=: read -r s h f; do
    case "$s" in ""|\#*) continue;; esac
    [ -n "$h" ] || continue
    emit oratab "$s" "$h" "$f"
    add_home "$h"
  done < "$ORATAB"
fi

inv=""
[ -r "$ORAINST" ] && inv="$(sed -n 's/^inventory_loc=//p' "$ORAINST" | head -1)"
if [ -n "$inv" ] && [ -r "$inv/ContentsXML/inventory.xml" ]; then
  while read -r line; do
    loc="$(printf '%s' "$line" | sed -n 's/.*LOC="\([^"]*\)".*/\1/p')"
    [ -n "$loc" ] || continue
    crs="no"; case "$line" in *'CRS="true"'*) crs="yes";; esac
    emit inv "$loc" "$crs"
    add_home "$loc"
  done < <(grep '<HOME ' "$inv/ContentsXML/inventory.xml" | grep -v 'REMOVED="T"')
fi

for h in $homes; do
  if [ ! -x "$h/bin/oracle" ]; then emit home "$h" no; continue; fi
  ver="$(ORACLE_HOME="$h" LD_LIBRARY_PATH="$h/lib" timeout 30 "$h/bin/sqlplus" -V 2>/dev/null | sed -n 's/.*Release \([0-9][0-9.]*\).*/\1/p' | head -1)"
  lp=""
  if [ -r "$h/network/admin/listener.ora" ]; then
    lp="$(grep -ioE 'PORT *= *[0-9]+' "$h/network/admin/listener.ora" | head -1 | grep -oE '[0-9]+')"
  fi
  emit home "$h" yes "$(owner_of "$h/bin/oracle")" "$ver" "$lp"
done
'''


# ----------------------------------------------------------------------------- probe result
@dataclass
class Instance:
    user: str
    kind: str          # ora (database), asm, mdb, apx
    sid: str
    home: str
    pid: str


@dataclass
class ListenerProc:
    user: str
    name: str
    home: str
    pid: str
    tns_admin: str
    ports: List[int]


@dataclass
class HomeInfo:
    path: str
    exists: bool
    owner: str = ""
    version: str = ""
    listener_port: int = 0


@dataclass
class HostProbe:
    login: str = ""
    hostname: str = ""
    arch: str = ""
    os: str = ""
    cpu: int = 0
    sudo: bool = True
    instances: List[Instance] = field(default_factory=list)
    listeners: List[ListenerProc] = field(default_factory=list)
    oratab: List[Tuple[str, str, str]] = field(default_factory=list)
    crs_homes: set = field(default_factory=set)
    homes: Dict[str, HomeInfo] = field(default_factory=dict)

    @property
    def databases(self) -> List[Instance]:
        return sorted((i for i in self.instances if i.kind == "ora"), key=lambda i: i.sid)

    @property
    def asm(self) -> Optional[Instance]:
        for i in self.instances:
            if i.kind == "asm":
                return i
        return None

    def grid_homes(self) -> set:
        g = set(self.crs_homes)
        if self.asm and self.asm.home:
            g.add(self.asm.home)
        return g

    def db_homes(self) -> List[HomeInfo]:
        grid = self.grid_homes()
        return [h for p, h in sorted(self.homes.items()) if h.exists and p not in grid]


def _int(s: str) -> int:
    try:
        return int(s)
    except (TypeError, ValueError):
        return 0


def parse_probe(out: Out) -> HostProbe:
    p = HostProbe()
    r = out.first("id")
    if r:
        p.login, p.hostname, p.arch = (r + ["", "", ""])[:3]
    p.os = out.val("os")
    p.cpu = _int(out.val("cpu"))
    p.sudo = out.val("sudo") != "no"
    for r in out.all("pmon"):
        if len(r) >= 5:
            p.instances.append(Instance(user=r[0], kind=r[1], sid=r[2], home=r[3], pid=r[4]))
    for r in out.all("lsnr"):
        if len(r) >= 6:
            p.listeners.append(ListenerProc(user=r[0], name=r[1], home=r[2], pid=r[3], tns_admin=r[4],
                                            ports=sorted(_int(x) for x in r[5].split(",") if _int(x))))
    for r in out.all("oratab"):
        if len(r) >= 2:
            p.oratab.append((r[0], r[1], r[2] if len(r) > 2 else ""))
    for r in out.all("inv"):
        if len(r) >= 2 and r[1] == "yes":
            p.crs_homes.add(r[0])
    for r in out.all("home"):
        if len(r) >= 2:
            if r[1] == "yes":
                p.homes[r[0]] = HomeInfo(r[0], True, r[2] if len(r) > 2 else "", r[3] if len(r) > 3 else "",
                                         _int(r[4]) if len(r) > 4 else 0)
            else:
                p.homes[r[0]] = HomeInfo(r[0], False)
    return p


def probe_host(tr: Transport, h: HostCfg) -> HostProbe:
    """Run the probe as the SSH login user (root sees every process); no sudo, no ORACLE_HOME needed."""
    login = dataclasses.replace(h, run_as="")
    res = tr.run(login, PROBE_SCRIPT, timeout=120)
    out = Out.parse(res)
    if not out.first("id"):
        raise RuntimeError("the discovery script returned nothing usable on %s: %s" % (h.host, res.out[-300:].strip()))
    return parse_probe(out)


# ----------------------------------------------------------------------------- decisions (pure functions)
def choose_run_as(login: str, owner: str) -> str:
    """'' when the login user already is the Oracle OS user; the owner for root; '' (and a warning) otherwise."""
    if not owner or owner == login:
        return ""
    return owner if login == "root" else ""


def propose_standby_sid(primary_sid: str, taken: List[str]) -> str:
    """orcl1 -> orcl2, PRIM -> PRIM2; never a SID that exists on the standby or equals the primary SID."""
    m = re.match(r"^(.*?)(\d+)$", primary_sid)
    prefix, n = (m.group(1), int(m.group(2))) if m else (primary_sid, 1)
    used = {t.lower() for t in taken} | {primary_sid.lower()}
    while True:
        n += 1
        cand = "%s%d" % (prefix, n)
        if cand.lower() not in used:
            return cand


def propose_standby_unique(standby_sid: str, primary_unique: str) -> str:
    u = standby_sid.lower() if primary_unique == primary_unique.lower() else standby_sid.upper()
    return u if u.lower() != primary_unique.lower() else u + "s"


def pick_port(ports: List[int]) -> int:
    return 1521 if 1521 in ports or not ports else sorted(ports)[0]


def pick_listener(cands: List[ListenerProc], owner: str, home: str) -> Optional[ListenerProc]:
    """The listener that most likely serves this database: has a TCP port, is called LISTENER, runs as the owner."""
    if not cands:
        return None

    def score(c: ListenerProc) -> Tuple[int, int, int, int]:
        return (1 if c.ports else 0, 1 if c.user == owner else 0, 1 if c.name.upper() == "LISTENER" else 0,
                1 if c.home == home else 0)
    return sorted(cands, key=score, reverse=True)[0]


# ----------------------------------------------------------------------------- result
@dataclass
class Finding:
    level: str
    text: str
    detail: str = ""


@dataclass
class Detection:
    findings: List[Finding] = field(default_factory=list)
    changes: List[str] = field(default_factory=list)
    facts: Optional[factsmod.Facts] = None

    def add(self, level: str, text: str, detail: str = "") -> None:
        self.findings.append(Finding(level, text, detail))

    @property
    def ok(self) -> bool:
        return not any(f.level == FAIL for f in self.findings)

    def text(self) -> str:
        lines = []
        for f in self.findings:
            lines.append("[%s] %s" % (f.level, f.text))
            if f.detail:
                lines.extend("      " + d for d in f.detail.splitlines())
        if self.changes:
            lines.append("")
            lines.append("Profile fields set:")
            lines.extend("  " + c for c in self.changes)
        return "\n".join(lines)


def _flat(prof: Profile) -> Dict[str, object]:
    d = dataclasses.asdict(prof)
    flat: Dict[str, object] = {}
    for k, v in d.items():
        if isinstance(v, dict):
            for k2, v2 in v.items():
                flat["%s.%s" % (k, k2)] = v2
        else:
            flat[k] = v
    return flat


def diff_profile(before: Dict[str, object], after: Dict[str, object]) -> List[str]:
    out = []
    for k in sorted(after):
        if before.get(k) != after[k]:
            old = before.get(k)
            out.append("%s = %s%s" % (k, after[k], "" if old in ("", None, [], False) else "   (was %s)" % (old,)))
    return out


# ----------------------------------------------------------------------------- the detection
def _listener_serves(ora: Ora, h: HostCfg, lst: ListenerProc, sid: str, unique: str) -> bool:
    """True when 'lsnrctl status' of that listener mentions the database (several listeners on one server)."""
    try:
        o = ora.script(h, "lsnrctl status %s 2>&1 | grep -iE '(instance|service) \"(%s|%s)\"' | head -1 | sed 's/^/DGB|svc|/'\n"
                       % (util.sh(lst.name), sid, unique or sid), extra_home=lst.home or "", timeout=60)
        return bool(o.first("svc"))
    except Exception:  # noqa: BLE001 - a hint only
        return False


def _apply_listener(det: Detection, ora: Ora, h: HostCfg, hp: HostProbe, inst_home: str, owner: str,
                    sid: str, unique: str, label: str) -> None:
    cands = hp.listeners
    with_ports = [c for c in cands if c.ports]
    best = pick_listener(cands, owner, inst_home)
    if len(with_ports) > 1:
        served = [c for c in with_ports if unique and _listener_serves(ora, h, c, sid, unique)]
        if len(served) >= 1:
            best = pick_listener(served, owner, inst_home)
        det.add(INFO, "%s: %d listeners are running (%s)" % (
            label, len(with_ports), ", ".join("%s:%s" % (c.name, ",".join(map(str, c.ports))) for c in with_ports)),
            "Selected %s. Change 'Listener name' / 'Listener port' in the %s box if another one is intended." % (
                best.name if best else "-", label.lower()))
    if best:
        h.listener_name = best.name
        if best.ports:
            h.listener_port = pick_port(best.ports)
        else:
            h.listener_port = hp.homes[best.home].listener_port if best.home in hp.homes and hp.homes[best.home].listener_port else 1521
        default_home = h.oracle_home
        h.listener_home = best.home if best.home and best.home != default_home else ""
        default_tns = (best.home or default_home).rstrip("/") + "/network/admin"
        if best.tns_admin and best.tns_admin.rstrip("/") != default_tns:
            h.tns_admin = best.tns_admin
        det.add(OK, "%s: listener %s on port %d" % (label, h.listener_name, h.listener_port),
                "runs as %s from %s%s" % (best.user, best.home or "?", ", TNS_ADMIN=" + best.tns_admin if best.tns_admin else ""))
        return
    # no running listener: the first listener.ora of a home on that server gives the port, else the default
    port = 0
    for hi in ([hp.homes.get(h.oracle_home)] if h.oracle_home in hp.homes else []) + list(hp.homes.values()):
        if hi and hi.listener_port:
            port = hi.listener_port
            break
    h.listener_name = h.listener_name or "LISTENER"
    h.listener_port = port or 1521
    det.add(WARN, "%s: no listener is running" % label,
            "Using %s on port %d%s. DG Builder adds the static entry it needs to listener.ora; build stage 2 starts a "
            "stopped listener unless it belongs to Grid Infrastructure." % (h.listener_name, h.listener_port, " (from listener.ora)" if port else " (default)"))


def _detect_primary(det: Detection, ora: Ora, prof: Profile) -> Optional[HostProbe]:
    P = prof.primary
    try:
        pp = probe_host(ora.tr, P)
    except Exception as e:  # noqa: BLE001
        det.add(FAIL, "Cannot read the primary server %s" % P.host, str(e))
        return None
    det.add(OK, "Primary server %s: %s, %s, logged in as %s" % (P.host, pp.hostname or "?", pp.os or "Linux", pp.login))
    dbs = pp.databases
    if not dbs:
        listed = ", ".join("%s (%s)" % (s, h) for s, h, _f in pp.oratab if not s.startswith("+")) or "none"
        det.add(FAIL, "No running database instance on the primary %s" % P.host,
                "A primary must be open. /etc/oratab lists: %s. Start the database, then detect again." % listed)
        return pp
    wanted = P.oracle_sid.lower()
    inst = next((i for i in dbs if i.sid.lower() == wanted), dbs[0])      # an SID typed by the user decides
    if len(dbs) > 1:
        det.add(WARN, "%d database instances are running on the primary: %s" % (len(dbs), ", ".join(i.sid for i in dbs)),
                "Selected %s. Put another ORACLE_SID in the Primary server box and detect again if that is intended." % inst.sid)
    home = inst.home
    if not home:
        for s, h, _f in pp.oratab:
            if s == inst.sid:
                home = h
                break
    if not home:
        det.add(FAIL, "Cannot find ORACLE_HOME of instance %s" % inst.sid, "Set ORACLE_HOME in the Primary server box.")
        return pp
    P.oracle_sid, P.oracle_home = inst.sid, home
    run_as = choose_run_as(pp.login, inst.user)
    if run_as:
        P.run_as = run_as
        if not pp.sudo:
            det.add(FAIL, "sudo is not installed on the primary",
                    "DG Builder runs Oracle commands as %s through sudo. Install sudo or log in as %s." % (run_as, run_as))
        det.add(OK, "Primary: instance %s runs as OS user %s; commands run as %s through sudo" % (inst.sid, inst.user, run_as))
    else:
        if inst.user and inst.user != pp.login:
            det.add(WARN, "Instance %s runs as %s but the SSH user is %s" % (inst.sid, inst.user, pp.login),
                    "Set 'Run as' in the Primary server box if sudo -n -u %s is allowed, or log in as %s." % (inst.user, inst.user))
        else:
            P.run_as = ""
    det.add(OK, "Primary: instance %s, ORACLE_HOME %s" % (inst.sid, home))
    asm = pp.asm
    if asm and asm.home:
        P.grid_home, P.grid_sid = asm.home, asm.sid
        det.add(OK, "Primary: ASM instance %s, GRID_HOME %s" % (asm.sid, asm.home))
        if asm.user and asm.user != inst.user:
            det.add(WARN, "ASM runs as %s, the database as %s" % (asm.user, inst.user),
                    "asmcmd runs as the database user; make sure that user is in the asmadmin group.")
    else:
        P.grid_home = ""
    # unique name first (listener selection uses it), from the database itself
    try:
        f = factsmod.gather(ora, P)
    except Exception as e:  # noqa: BLE001
        det.add(FAIL, "Cannot read the primary database", "%s\nCheck that the OS user may connect as SYSDBA (group dba)." % e)
        _apply_listener(det, ora, P, pp, home, inst.user, inst.sid, "", "Primary")
        return pp
    det.facts = f
    P.db_unique_name = f.p("db_unique_name") or f.db_name
    _apply_listener(det, ora, P, pp, home, inst.user, inst.sid, P.db_unique_name, "Primary")
    mode = "CDB" if f.cdb else "non-CDB"
    det.add(OK, "Primary database %s (DB_UNIQUE_NAME %s): %s %s, %s, %s" % (
        f.db_name, P.db_unique_name, versions.release_label(f.ver), f.version_str, mode,
        "ASM" if f.asm_primary else "file system"))
    if f.role != "PRIMARY":
        det.add(FAIL, "The database on %s is a %s, not a primary" % (P.host, f.role))
    if f.log_mode != "ARCHIVELOG":
        det.add(WARN, "The primary is in %s mode" % f.log_mode, "Pre-flight will block until ARCHIVELOG is on.")
    if f.p("cluster_database").upper() == "TRUE":
        det.add(WARN, "The primary is a RAC database", "Only this instance (%s) was detected; the standby is single-instance." % inst.sid)
    return pp


def _detect_standby(det: Detection, ora: Ora, prof: Profile, pp: Optional[HostProbe]) -> Optional[HostProbe]:
    P, S = prof.primary, prof.standby
    try:
        sp = probe_host(ora.tr, S)
    except Exception as e:  # noqa: BLE001
        det.add(FAIL, "Cannot read the standby server %s" % S.host, str(e))
        return None
    det.add(OK, "Standby server %s: %s, %s, logged in as %s" % (S.host, sp.hostname or "?", sp.os or "Linux", sp.login))
    pver = util.parse_version(det.facts.version_str) if det.facts else (0, 0)
    cands = sp.db_homes()
    home: Optional[HomeInfo] = None
    for c in cands:
        if c.path == P.oracle_home:
            home = c
            break
    if home is None and pver != (0, 0):
        same = [c for c in cands if c.version and util.parse_version(c.version) == pver]
        if same:
            home = same[0]
    if home is None and len(cands) == 1:
        home = cands[0]
    if home is None:
        if cands:
            home = cands[0]
            det.add(WARN, "Several Oracle homes on the standby, none matches the primary release",
                    "Selected %s. Available: %s" % (home.path, ", ".join("%s (%s)" % (c.path, c.version or "?") for c in cands)))
        else:
            det.add(FAIL, "No Oracle database software found on the standby %s" % S.host,
                    "Install the same release as the primary (%s) there. Searched: processes, /etc/oratab, the Oracle inventory."
                    % (det.facts.version_str if det.facts else "?"))
            return sp
    S.oracle_home = home.path
    if pver != (0, 0) and home.version and util.parse_version(home.version) != pver:
        det.add(FAIL, "The Oracle home on the standby is release %s, the primary is %s" % (home.version, det.facts.version_str),
                "Both servers need the same release.")
    elif len(cands) > 1 and home.path != P.oracle_home:
        det.add(INFO, "Several Oracle homes on the standby: %s" % ", ".join(c.path for c in cands), "Selected %s." % home.path)
    det.add(OK, "Standby: ORACLE_HOME %s (%s)" % (home.path, home.version or "release unknown"))
    run_as = choose_run_as(sp.login, home.owner)
    S.run_as = run_as
    if run_as:
        det.add(OK, "Standby: the software is owned by %s; commands run as %s through sudo" % (home.owner, run_as))
        if not sp.sudo:
            det.add(FAIL, "sudo is not installed on the standby", "Install sudo or log in as %s." % run_as)
    elif home.owner and home.owner != sp.login:
        det.add(WARN, "The Oracle software on the standby is owned by %s but the SSH user is %s" % (home.owner, sp.login),
                "Set 'Run as' in the Standby server box if sudo -n -u %s is allowed, or log in as %s." % (home.owner, home.owner))
    taken = [i.sid for i in sp.databases]
    if taken:
        det.add(WARN, "Instances already running on the standby: %s" % ", ".join(taken),
                "The build needs an idle auxiliary instance. Stop them or build on another server.")
    members = det.facts.dg_members() if det.facts else []
    others = [m for m in members if m.lower() != P.db_unique_name.lower()]
    if others:
        det.add(INFO, "The primary already has other Data Guard members: %s" % ", ".join(others),
                "A new name is proposed for this standby. To rebuild one of them, put its names back in the Standby server box.")
    sid = propose_standby_sid(P.oracle_sid, taken + members)
    S.oracle_sid = sid
    S.db_unique_name = propose_standby_unique(sid, P.db_unique_name or P.oracle_sid)
    det.add(INFO, "Standby names are PROPOSED: ORACLE_SID %s, DB_UNIQUE_NAME %s" % (S.oracle_sid, S.db_unique_name),
            "A new standby has no names yet. Change them in the Standby server box if you use another convention.")
    asm = sp.asm
    if asm and asm.home:
        S.grid_home, S.grid_sid = asm.home, asm.sid
        det.add(OK, "Standby: ASM instance %s, GRID_HOME %s" % (asm.sid, asm.home))
    else:
        S.grid_home = ""
    _apply_listener(det, ora, S, sp, home.path, home.owner, sid, "", "Standby")
    return sp


def _detect_options(det: Detection, prof: Profile, pp: Optional[HostProbe], sp: Optional[HostProbe]) -> None:
    f = det.facts
    if f is None:
        return
    prof.layout = "omf" if f.asm_primary else "convert"
    sug = prechecks.build_suggestions(prof, f, sp.cpu if sp else 2)
    prechecks.apply_suggestions(prof, sug, override=True)
    method, note = versions.effective_dup_method(f.ver, prof.dup_method)
    prof.dup_method = method
    if method == "image":
        prof.section_size = ""
    prof.flashback_standby = bool(prof.fra_dest)
    if f.asm_primary and sp and not sp.asm:
        det.add(WARN, "The primary uses ASM but no ASM instance was found on the standby",
                "Set 'Data destination' (a file system path) in the Standby storage box.")
        prof.data_dest = ""
    if f.asm_primary:
        det.add(OK, "Storage: OMF layout, data destination %s%s" % (prof.data_dest or "-",
                                                                   ", recovery area %s" % prof.fra_dest if prof.fra_dest else ""))
    else:
        det.add(OK, "Storage: file system, %d convert pair(s) for datafiles, %d for redo logs" % (
            len(prof.convert_db), len(prof.convert_log)),
            "\n".join("%s -> %s" % tuple(p) for p in prof.convert_db))
        if not prof.fra_dest:
            det.add(INFO, "The primary has no recovery area; Flashback Database on the standby is switched off")
    det.add(INFO, "RMAN: %s, %d channel(s)%s" % (method, prof.channels, ", section size %s" % prof.section_size if prof.section_size else ""),
            note)


def detect_profile(ora: Ora, prof: Profile, log: Callable[[str], None] = lambda s: None) -> Detection:
    """Read both servers and fill ``prof`` in place.  Never changes anything on the servers."""
    det = Detection()
    P, S = prof.primary, prof.standby
    if not P.host.strip() or not S.host.strip():
        det.add(FAIL, "Enter the primary and the standby server address first")
        return det
    before = _flat(prof)
    log("Reading the primary server %s ..." % P.host)
    pp = _detect_primary(det, ora, prof)
    log("Reading the standby server %s ..." % S.host)
    sp = _detect_standby(det, ora, prof, pp) if pp is not None else None
    if det.facts is not None and sp is not None:
        _detect_options(det, prof, pp, sp)
    det.changes = diff_profile(before, _flat(prof))
    return det
