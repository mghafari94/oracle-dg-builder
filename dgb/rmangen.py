"""Pure functions: standby parameter derivation, RMAN DUPLICATE script, suggestions.

Nothing in this module talks to a server, so everything here is unit tested.
"""
from __future__ import annotations

import math
from typing import List, Optional, Tuple

from . import util, versions
from .facts import DG_CONFIG_RE, Facts
from .models import Profile

GiB = 1024 ** 3


# ----------------------------------------------------------------------------- helpers
def merge_dg_config(existing: str, *names: str) -> str:
    """Add DB_UNIQUE_NAMEs to a LOG_ARCHIVE_CONFIG value, keeping what is already there."""
    existing = (existing or "").strip()
    m = DG_CONFIG_RE.search(existing)
    cur = [x.strip() for x in m.group(1).split(",") if x.strip()] if m else []
    seen = {c.upper() for c in cur}
    for n in names:
        if n.upper() not in seen:
            cur.append(n)
            seen.add(n.upper())
    new = "DG_CONFIG=(%s)" % ",".join(cur)
    if m:
        return existing[:m.start()] + new + existing[m.end():]
    if existing:
        return existing.rstrip(", ") + "," + new
    return new


def apply_convert(name: str, pairs) -> Optional[str]:
    for a, b in pairs:
        if name.startswith(a):
            return b + name[len(a):]
    return None


def dg_of(path: str) -> str:
    """'+DATA/ORCL/x' -> '+DATA'."""
    return path.split("/", 1)[0]


def broker_files(unique: str, dest: str, oracle_home: str) -> Tuple[str, str]:
    """Broker configuration file names; in ASM they live under the database directory."""
    u = unique.upper()
    if dest.startswith("+"):
        base = "%s/%s" % (dg_of(dest), u)
        return ("%s/dr1%s.dat" % (base, unique.lower()), "%s/dr2%s.dat" % (base, unique.lower()))
    base = oracle_home.rstrip("/") + "/dbs"
    return ("%s/dr1%s.dat" % (base, unique.lower()), "%s/dr2%s.dat" % (base, unique.lower()))


def standby_control_files(prof: Profile, facts: Facts) -> List[str]:
    """Control file locations of the standby (explicit, or derived)."""
    if prof.control_files.strip():
        return [c.strip() for c in prof.control_files.split(",") if c.strip()]
    u = prof.standby.db_unique_name.upper()
    if prof.layout == "omf":
        if prof.data_dest.startswith("+"):
            out = [dg_of(prof.data_dest)]
            if prof.fra_dest:
                fdg = dg_of(prof.fra_dest) if prof.fra_dest.startswith("+") else None
                if fdg and fdg not in out:
                    out.append(fdg)
            return out
        out = ["%s/%s/controlfile/control01.ctl" % (prof.data_dest.rstrip("/"), u)]
        if prof.fra_dest and not prof.fra_dest.startswith("+"):
            out.append("%s/%s/controlfile/control02.ctl" % (prof.fra_dest.rstrip("/"), u))
        return out
    # convert layout: convert the primary names
    names = [c.strip() for c in facts.p("control_files").split(",") if c.strip()]
    out = []
    for n in names:
        c = apply_convert(n, prof.convert_db)
        if c is None:
            raise ValueError("control file %s matches no convert pair; set control file locations explicitly" % n)
        out.append(c)
    return out


def standby_dirs_to_create(prof: Profile, facts: Facts) -> List[str]:
    """File system directories that must exist on the standby before the duplicate."""
    dirs: List[str] = []

    def add(d: str) -> None:
        if d and not d.startswith("+") and d not in dirs:
            dirs.append(d)

    add(facts.p("audit_file_dest"))
    for c in standby_control_files(prof, facts):
        if not c.startswith("+") and "/" in c:
            add(c.rsplit("/", 1)[0])
    if prof.layout == "omf":
        add(prof.data_dest.rstrip("/") if prof.data_dest else "")
        add((prof.redo_dest or prof.data_dest).rstrip("/"))
    else:
        for _a, b in prof.convert_db + prof.convert_log:
            add(b.rstrip("/"))
    add(prof.fra_dest.rstrip("/") if prof.fra_dest else "")
    return [d for d in dirs if d]


# ----------------------------------------------------------------------------- spfile SETs
def standby_sets(prof: Profile, facts: Facts) -> List[Tuple[str, List[str]]]:
    """Parameters for the DUPLICATE ... SPFILE SET clauses, as (name, [values])."""
    su = prof.standby.db_unique_name
    sets: List[Tuple[str, List[str]]] = []
    sets.append(("db_unique_name", [su]))
    sets.append(("control_files", standby_control_files(prof, facts)))
    if prof.layout == "omf":
        sets.append(("db_create_file_dest", [prof.data_dest]))
        sets.append(("db_create_online_log_dest_1", [prof.redo_dest or prof.data_dest]))
    else:
        flat: List[str] = []
        for a, b in prof.convert_db:
            flat += [a, b]
        sets.append(("db_file_name_convert", flat))
        flat = []
        for a, b in (prof.convert_log or prof.convert_db):
            flat += [a, b]
        sets.append(("log_file_name_convert", flat))
    if prof.fra_dest:
        sets.append(("db_recovery_file_dest", [prof.fra_dest]))
        sets.append(("db_recovery_file_dest_size", [prof.fra_size]))
    sets.append(("standby_file_management", ["AUTO"]))
    sets.append(("log_archive_config",
                 [merge_dg_config(facts.p("log_archive_config"), prof.primary.db_unique_name, su)]))
    bdest = prof.data_dest if prof.layout == "omf" else (prof.convert_db[0][1] if prof.convert_db else "/")
    b1, b2 = broker_files(su, bdest, prof.standby.oracle_home)
    sets.append(("dg_broker_config_file1", [b1]))
    sets.append(("dg_broker_config_file2", [b2]))
    sets.append(("dg_broker_start", ["FALSE"]))
    if facts.p("local_listener"):
        sets.append(("local_listener", ["(ADDRESS=(PROTOCOL=TCP)(HOST=%s)(PORT=%d))"
                                         % (prof.standby.host, int(prof.standby.listener_port))]))
    if facts.is_rac:
        sets.append(("cluster_database", ["FALSE"]))
        if facts.p("remote_listener"):
            sets.append(("remote_listener", [""]))
        if facts.p("undo_tablespace"):
            sets.append(("undo_tablespace", [facts.p("undo_tablespace")]))
    return sets


def _render_set(name: str, values: List[str]) -> str:
    return "set %s=%s" % (name, ",".join("'%s'" % v for v in values))


def build_duplicate(prof: Profile, facts: Facts) -> str:
    """The RMAN RUN block (without CONNECT lines)."""
    n = int(prof.channels)
    L = ["run {"]
    for i in range(1, n + 1):
        L.append("  allocate channel p%d device type disk;" % i)
    for i in range(1, n + 1):
        L.append("  allocate auxiliary channel a%d device type disk;" % i)
    method, _note = versions.effective_dup_method(facts.ver, prof.dup_method)
    L.append("  duplicate target database for standby from active database")
    if method == "backupset":
        L.append("    using backupset")
    elif method == "compressed":
        L.append("    using compressed backupset")
    if prof.section_size and method != "image":
        L.append("    section size %s" % prof.section_size.upper().replace(" ", ""))
    L.append("    dorecover")
    L.append("    spfile")
    for name, vals in standby_sets(prof, facts):
        L.append("      " + _render_set(name, vals))
    L.append("    nofilenamecheck;")
    L.append("}")
    return "\n".join(L)


# ----------------------------------------------------------------------------- suggestions
def suggest_section_size(max_bytes: int, channels: int) -> str:
    """Section size so that the biggest datafile is split over several channels ('' = not needed)."""
    if max_bytes < 16 * GiB:
        return ""
    target = max_bytes / float(max(1, channels) * 2)
    for g in (1, 2, 4, 8, 16, 32, 64):
        if g * GiB >= target:
            return "%dG" % g
    return "64G"


def suggest_channels(cpu_primary: int, cpu_standby: int) -> int:
    c = min(max(cpu_primary, 1), max(cpu_standby, 1))
    return max(2, min(8, c // 2 or 2))


def suggest_fra_size(facts: Facts) -> Tuple[str, str]:
    """Return (size literal, explanation). A starting point, not a sizing guarantee."""
    daily = facts.daily_archive_bytes()
    base = max(daily * 3, 5 * GiB)
    fb = facts.fb_est if facts.flashback_on == "YES" else 0
    total = int((base + fb) * 1.2)
    gb = max(20, int(math.ceil(total / GiB / 10.0)) * 10)
    note = ("3 days of archived redo (%s/day over the last 7 days) + flashback estimate (%s) + 20%%, "
            "rounded up to 10G" % (util.fmt_bytes(daily), util.fmt_bytes(fb)))
    return "%dG" % gb, note


def suggest_convert(dirs: List[str], prim_unique: str, stby_unique: str) -> List[List[str]]:
    """Suggest datafile directory pairs: swap the primary unique name for the standby one."""
    out: List[List[str]] = []
    for d in dirs:
        # a whole path component first (/u01/orcl_data/ORCL -> only the last part changes) ...
        new = "/".join((stby_unique.upper() if c == c.upper() else stby_unique.lower())
                       if c.lower() == prim_unique.lower() else c for c in d.split("/"))
        # ... and part of a component only when there is none
        for a, b in () if new != d else ((prim_unique.upper(), stby_unique.upper()), (prim_unique.lower(), stby_unique.lower()),
                     (prim_unique, stby_unique)):
            if a in new:
                new = new.replace(a, b)
                break
        pair = [d, new]
        if pair not in out:
            out.append(pair)
    return out


def srl_plan(facts: Facts) -> List[Tuple[int, int, int]]:
    """Standby redo logs to add on a database: [(thread, bytes, how_many)].

    Rule: per thread, (online groups + 1) standby groups of the largest online log size.
    Existing standby logs of sufficient size count towards that number.
    """
    plan = []
    for t, (groups, size, _mx) in sorted(facts.redo.items()):
        have_n, have_sz = facts.srl.get(t, (0, 0))
        have = have_n if have_sz >= size else 0
        need = groups + 1 - have
        if need > 0:
            plan.append((t, size, need))
    return plan
