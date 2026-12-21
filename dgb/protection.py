"""Change the Data Guard protection mode of a broker configuration.

Rules used here (Oracle Data Guard broker documentation):
  * MaxPerformance -> MaxProtection is not allowed directly; the path is MaxPerformance -> MaxAvailability ->
    MaxProtection.
  * MaxAvailability needs LogXptMode SYNC or FASTSYNC (FASTSYNC from 12.1) and standby redo logs.
  * MaxProtection needs LogXptMode SYNC and standby redo logs, and a synchronized standby when it is set on an
    open primary.  The primary shuts down if it cannot write redo to a synchronized standby.
  * A restart of the primary is not needed.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from . import util
from .models import PROTECTIONS, TRANSPORTS, Profile
from .remote import Ora
from .workflow import StageError, _check_dgmgrl, broker_status, dgmgrl_script

MODES = ("MaxPerformance", "MaxAvailability", "MaxProtection")
_DB_MODE = {"MAXIMUM PERFORMANCE": "MaxPerformance", "MAXIMUM AVAILABILITY": "MaxAvailability",
            "MAXIMUM PROTECTION": "MaxProtection"}


def norm_mode(text: str) -> str:
    t = (text or "").strip()
    for m in MODES:
        if m.lower() == t.lower():
            return m
    return _DB_MODE.get(t.upper(), "")


@dataclass
class ProtState:
    cfg_status: str = ""
    members: List[Tuple[str, str]] = field(default_factory=list)
    broker_mode: str = ""
    db_mode: str = ""
    level: str = ""
    xpt_standby: str = ""        # lower case: async / sync / fastsync
    xpt_primary: str = ""
    sync_status: str = ""
    srl_standby: int = -1
    srl_primary: int = -1
    ver: Tuple[int, int] = (0, 0)
    errors: List[str] = field(default_factory=list)

    @property
    def mode(self) -> str:
        return self.broker_mode or self.db_mode


@dataclass
class Step:
    title: str
    commands: List[str]
    wait_sync_before: bool = False


@dataclass
class Plan:
    target: str
    current: str
    steps: List[Step] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    noop: bool = False


def read_state(ora: Ora, prof: Profile, secret: str) -> ProtState:
    P, S = prof.primary, prof.standby
    st = ProtState()
    o = ora.script(P, dgmgrl_script(prof.prim_alias, [
        "show configuration;",
        "show database '%s' 'LogXptMode';" % S.db_unique_name,
        "show database '%s' 'LogXptMode';" % P.db_unique_name]), secret=secret, timeout=180)
    if "ORA-01017" in o.raw or "invalid username" in o.raw.lower():
        raise StageError("DGMGRL login as SYS failed: check the SYS password")
    st.cfg_status, st.members = broker_status(o.raw)
    m = re.search(r"Protection Mode:\s*(\w+)", o.raw)
    st.broker_mode = norm_mode(m.group(1)) if m else ""
    xs = re.findall(r"LogXptMode\s*=\s*'?(\w+)'?", o.raw, re.I)
    if len(xs) >= 1:
        st.xpt_standby = xs[0].lower()
    if len(xs) >= 2:
        st.xpt_primary = xs[1].lower()
    po = ora.sql(P, """
select 'DGB|prot|'||protection_mode||'|'||protection_level from v$database;
select 'DGB|sync|'||synchronization_status from v$archive_dest_status where upper(db_unique_name)=upper('%s') and rownum=1;
select 'DGB|psrl|'||count(*) from v$standby_log;
select 'DGB|version|'||version from v$instance;
""" % S.db_unique_name, check=False)
    r = po.first("prot")
    if r and len(r) >= 2:
        st.db_mode, st.level = norm_mode(r[0]), r[1]
    else:
        st.errors.append("could not read V$DATABASE on the primary")
    st.sync_status = po.val("sync")
    if po.first("psrl"):
        st.srl_primary = int(po.val("psrl") or 0)
    st.ver = util.parse_version(po.val("version"))
    so = ora.sql(S, "select 'DGB|ssrl|'||count(*) from v$standby_log;", check=False)
    if so.first("ssrl"):
        st.srl_standby = int(so.val("ssrl") or 0)
    else:
        st.errors.append("could not count standby redo logs on the standby")
    return st


def _set_xpt(prof: Profile, value: str) -> List[str]:
    P, S = prof.primary, prof.standby
    return ["edit database '%s' set property LogXptMode='%s';" % (S.db_unique_name, value),
            "edit database '%s' set property LogXptMode='%s';" % (P.db_unique_name, value)]


def _set_mode(mode: str) -> str:
    return "edit configuration set protection mode as %s;" % mode


def make_plan(prof: Profile, st: ProtState, target: str, xpt: Optional[str] = None) -> Plan:
    S = prof.standby
    cur = st.mode
    plan = Plan(target=target, current=cur)
    if target not in MODES:
        plan.problems.append("unknown protection mode %s" % target)
        return plan
    if cur == target:
        plan.noop = True
        return plan
    if st.errors:
        plan.problems.extend(st.errors)
    if not cur:
        plan.problems.append("could not read the current protection mode")
    if st.cfg_status != "SUCCESS":
        plan.problems.append("broker configuration status is '%s', not SUCCESS - fix it first" % (st.cfg_status or "unknown"))
    if S.db_unique_name.upper() not in {m[0].upper() for m in st.members}:
        plan.problems.append("%s is not a member of the broker configuration" % S.db_unique_name)
    if target != "MaxPerformance":
        if st.srl_standby == 0:
            plan.problems.append("the standby has no standby redo logs (required for %s)" % target)
        if st.srl_primary == 0:
            plan.warnings.append("the primary has no standby redo logs; after a switchover the old primary could not "
                                 "run in %s" % target)
    cur_x = st.xpt_standby.lower()
    if xpt is not None and xpt not in ("SYNC", "FASTSYNC"):
        plan.problems.append("transport for %s must be SYNC or FASTSYNC" % target)
    sync_ok = cur_x in ("sync", "fastsync")

    def avail_steps(want: str) -> List[Step]:
        if want == "FASTSYNC" and st.ver < (12, 1):
            plan.problems.append("FASTSYNC needs Oracle 12.1 or later")
        cmds: List[str] = []
        if cur_x != want.lower() or st.xpt_primary != want.lower():
            cmds += _set_xpt(prof, want)
        return [Step("Set LogXptMode=%s and protection mode MaxAvailability" % want, cmds + [_set_mode("MaxAvailability")])]

    if target == "MaxAvailability":
        plan.steps = avail_steps(xpt or (cur_x.upper() if sync_ok else "SYNC"))
        plan.warnings.append("SYNC transport adds a network round trip to every commit on the primary.")
    elif target == "MaxProtection":
        if xpt == "FASTSYNC":
            plan.problems.append("MaxProtection needs SYNC, not FASTSYNC")
        if cur == "MaxPerformance":
            plan.steps = avail_steps("SYNC")
            plan.warnings.append("MaxPerformance cannot go directly to MaxProtection: the plan goes through "
                                 "MaxAvailability first.")
        elif cur_x != "sync" or st.xpt_primary != "sync":
            plan.steps.append(Step("Set LogXptMode=SYNC", _set_xpt(prof, "SYNC")))
        plan.steps.append(Step("Set protection mode MaxProtection", [_set_mode("MaxProtection")], wait_sync_before=True))
        plan.warnings.append("MaxProtection: the primary SHUTS DOWN if it cannot write redo to a synchronized "
                             "standby. Oracle recommends at least two standby databases; with one standby, a "
                             "standby outage stops the primary.")
        if len([m for m in st.members if m[0].upper() != prof.primary.db_unique_name.upper()]) < 2:
            plan.warnings.append("Only one standby is configured.")
    else:  # MaxPerformance
        plan.steps.append(Step("Set protection mode MaxPerformance", [_set_mode("MaxPerformance")]))
        if cur_x != "async" or st.xpt_primary not in ("async", ""):
            plan.steps.append(Step("Set LogXptMode=ASYNC", _set_xpt(prof, "ASYNC")))
        plan.warnings.append("MaxPerformance can lose the last transactions if the primary fails.")
    return plan


def plan_text(prof: Profile, plan: Plan) -> str:
    lines = ["-- DGMGRL, connected to %s on %s" % (prof.prim_alias, prof.primary.host),
             "-- current protection mode: %s   target: %s" % (plan.current or "unknown", plan.target)]
    if plan.noop:
        lines.append("-- nothing to do: already in %s" % plan.target)
    for i, s in enumerate(plan.steps, 1):
        lines.append("-- step %d: %s" % (i, s.title))
        if s.wait_sync_before:
            lines.append("--   (first waits until V$ARCHIVE_DEST_STATUS shows the standby as synchronized)")
        lines += s.commands
    for p in plan.problems:
        lines.append("-- PROBLEM: %s" % p)
    for w in plan.warnings:
        lines.append("-- WARNING: %s" % w)
    return "\n".join(lines) + "\n"


def wait_synchronized(ora: Ora, prof: Profile, log: Callable[[str], None], sleep: Callable[[float], None],
                      tries: int = 30) -> None:
    S = prof.standby
    last = ""
    for _ in range(tries):
        o = ora.sql(prof.primary, "select 'DGB|sync|'||synchronization_status from v$archive_dest_status "
                    "where upper(db_unique_name)=upper('%s') and rownum=1;" % S.db_unique_name, check=False)
        last = o.val("sync")
        log("  synchronization status of %s: %s" % (S.db_unique_name, last or "unknown"))
        if last == "OK":
            return
        sleep(10)
    raise StageError("the standby is not synchronized after %d s (status: %s). MaxProtection needs a synchronized "
                     "standby; check redo transport and try again." % (tries * 10, last or "unknown"))


def apply_mode(ora: Ora, prof: Profile, secret: str, target: str, log: Callable[[str], None],
               sleep: Callable[[float], None] = time.sleep, xpt: Optional[str] = None) -> ProtState:
    """Run the plan.  On success the profile transport / protection fields follow the new state."""
    st = read_state(ora, prof, secret)
    plan = make_plan(prof, st, target, xpt)
    if plan.problems:
        raise StageError("cannot change the protection mode:\n- " + "\n- ".join(plan.problems))
    if plan.noop:
        log("Protection mode is already %s - nothing to do." % target)
        return st
    for w in plan.warnings:
        log("WARNING: " + w)
    for step in plan.steps:
        log("== %s" % step.title)
        if step.wait_sync_before:
            wait_synchronized(ora, prof, log, sleep)
        o = ora.script(prof.primary, dgmgrl_script(prof.prim_alias, step.commands), secret=secret, timeout=300)
        _check_dgmgrl(o, step.title)
        for c in step.commands:
            log("  ok: " + c)
    after = read_state(ora, prof, secret)
    if after.mode != target:
        raise StageError("the broker reports protection mode '%s' after the change, expected %s" % (after.mode or "?", target))
    if after.db_mode and after.db_mode != target:
        raise StageError("V$DATABASE reports %s, the broker reports %s - check 'show configuration' and the alert logs"
                         % (after.db_mode, target))
    if after.level and _DB_MODE.get(after.level.upper(), after.level) != target:
        log("NOTE: PROTECTION_LEVEL is %s; it reaches %s once the standby is synchronized." % (after.level, target.upper()))
    x = after.xpt_standby.upper()
    if x in TRANSPORTS:
        prof.transport = x
    if target in PROTECTIONS:
        prof.protection = target
    log("Protection mode is now %s (LogXptMode %s)." % (after.mode, after.xpt_standby or "?"))
    return after
