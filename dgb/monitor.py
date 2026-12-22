"""Status snapshot and role changes (switchover / failover / reinstate) through DGMGRL."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List

from .models import Profile
from .facts import MAX_APPLIED_SQL, MAX_ARCHIVED_SQL
from .remote import Ora
from .transport import Cancelled
from .util import in_parallel
from .workflow import broker_status, dgmgrl_script, _check_dgmgrl, StageError

# Redo Apply process.  V$MANAGED_STANDBY is deprecated from 12.2 (V$DATAGUARD_PROCESS replaces it), so both are asked;
# the view that a release does not have only gives an ignored error.
MRP_SQL = """
select 'DGB|mrp|'||process||'|'||status||'|'||thread#||'|'||sequence# from v$managed_standby where process like 'MRP%';
select 'DGB|mrp2|'||name||'|'||action||'|'||thread#||'|'||sequence# from v$dataguard_process where name like 'MRP%';
"""


@dataclass
class Snapshot:
    cfg_status: str = ""
    members: List = field(default_factory=list)
    primary: Dict[str, str] = field(default_factory=dict)
    standby: Dict[str, str] = field(default_factory=dict)
    show_database: str = ""
    errors: List[str] = field(default_factory=list)


def take_snapshot(ora: Ora, prof: Profile, secret: str) -> Snapshot:
    """Broker, primary and standby are read at the same time; a part that fails is reported in ``errors``."""
    P, S = prof.primary, prof.standby
    snap = Snapshot()

    def broker() -> None:
        o = ora.script(P, dgmgrl_script(prof.prim_alias, [
            "show configuration;", "show database '%s';" % S.db_unique_name]), secret=secret, timeout=120)
        snap.cfg_status, snap.members = broker_status(o.raw)
        snap.show_database = o.raw[o.raw.find("Database - "):] if "Database - " in o.raw else o.raw

    def primary() -> None:
        o = ora.sql(P, """
select 'DGB|p|'||database_role||'|'||open_mode||'|'||protection_mode||'|'||switchover_status from v$database;
""" + MAX_ARCHIVED_SQL % "seq")
        r = o.first("p") or []
        if len(r) >= 4:
            snap.primary = {"role": r[0], "open_mode": r[1], "protection": r[2], "switchover": r[3],
                            "sequence": ", ".join("T%s=%s" % (x[0], x[1]) for x in o.all("seq") if len(x) >= 2)}

    def standby() -> None:
        o = ora.sql(S, """
select 'DGB|p|'||database_role||'|'||open_mode||'|'||switchover_status from v$database;
select 'DGB|dg|'||name||'|'||value from v$dataguard_stats where name in ('transport lag','apply lag','apply finish time');
select 'DGB|gap|'||count(*) from v$archive_gap;
""" + MAX_APPLIED_SQL + MRP_SQL, check=False)
        r = o.first("p") or []
        if len(r) >= 3:
            mrp = o.all("mrp") or o.all("mrp2")
            snap.standby = {"role": r[0], "open_mode": r[1], "switchover": r[2],
                            "applied": ", ".join("T%s=%s" % (x[0], x[1]) for x in o.all("app") if len(x) >= 2),
                            "mrp": ", ".join("%s %s seq %s" % (x[0], x[1], x[3]) for x in mrp if len(x) >= 4) or "not running",
                            "gap": o.val("gap", "0")}
            for x in o.all("dg"):
                if len(x) >= 2:
                    snap.standby[x[0]] = x[1]
        elif o.errors():
            raise RuntimeError("; ".join(o.errors()))

    def guarded(name: str, read: Callable[[], None]) -> Callable[[], str]:
        def job() -> str:
            try:
                read()
                return ""
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001 - shown on the Monitor page
                return "%s: %s" % (name, e)
        return job

    problems = in_parallel(guarded("broker", broker), guarded("primary", primary), guarded("standby", standby))
    snap.errors = [p for p in problems if p]
    return snap


def validate_switchover(ora: Ora, prof: Profile, secret: str) -> str:
    P, S = prof.primary, prof.standby
    cmd = "validate database '%s';" % S.db_unique_name
    o = ora.script(P, dgmgrl_script(prof.prim_alias, [cmd, "show configuration;"]), secret=secret, timeout=180)
    return o.raw


def switchover(ora: Ora, prof: Profile, secret: str, log: Callable[[str], None]) -> None:
    """Switch roles. On success the profile roles are swapped."""
    P, S = prof.primary, prof.standby
    log("DGMGRL: switchover to '%s' (run on %s) ..." % (S.db_unique_name, P.host))
    o = ora.script(P, dgmgrl_script(prof.prim_alias, ["switchover to '%s';" % S.db_unique_name]),
                   secret=secret, timeout=1800, stream=True)
    if not re.search(r"Switchover succeeded, new primary is", o.raw):
        _check_dgmgrl(o, "switchover")
        raise StageError("switchover did not report success:\n" + o.raw[-600:])
    prof.swap_roles()
    log("Switchover finished. Profile roles swapped: %s is now the primary." % prof.primary.db_unique_name)


def failover(ora: Ora, prof: Profile, secret: str, log: Callable[[str], None]) -> None:
    """Fail over to the standby (run on the standby host).  Roles are swapped in the profile."""
    S = prof.standby
    log("DGMGRL: failover to '%s' (run on %s) ..." % (S.db_unique_name, S.host))
    o = ora.script(S, dgmgrl_script(prof.stby_alias, ["failover to '%s';" % S.db_unique_name]),
                   secret=secret, timeout=1800, stream=True)
    if not re.search(r"Failover succeeded, new primary is", o.raw):
        _check_dgmgrl(o, "failover")
        raise StageError("failover did not report success:\n" + o.raw[-600:])
    prof.swap_roles()
    log("Failover finished. Profile roles swapped: %s is now the primary." % prof.primary.db_unique_name)


def reinstate(ora: Ora, prof: Profile, secret: str, log: Callable[[str], None]) -> None:
    """After a failover (and role swap in the profile) reinstate the old primary, now 'standby' in the profile.

    Needs Flashback Database on the old primary and the old primary mounted.
    """
    P, S = prof.primary, prof.standby
    log("DGMGRL: reinstate database '%s' (run on %s) ..." % (S.db_unique_name, P.host))
    o = ora.script(P, dgmgrl_script(prof.prim_alias, ["reinstate database '%s';" % S.db_unique_name]),
                   secret=secret, timeout=1800, stream=True)
    # DGMGRL prints: Reinstatement of database "<name>" succeeded
    if not re.search(r"Reinstatement of database .* succeeded", o.raw):
        _check_dgmgrl(o, "reinstate")
        raise StageError("reinstate did not report success:\n" + o.raw[-600:])
    log("Reinstate finished.")
