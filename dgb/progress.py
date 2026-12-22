"""How far a detached RMAN job is: percent, bytes and time left.

The job directory on the server holds a ``plan`` file with the bytes of every step, so a restarted application can work
out the progress of a job it did not start.  The bytes of the running step come from the detail rows that RMAN keeps in
V$SESSION_LONGOPS (SOFAR is in database blocks).  All numbers are estimates: blocks that were never used are not sent.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List

from . import util
from .job import JobState
from .models import HostCfg
from .planner import fmt_duration
from .remote import Ora

LONGOPS_SQL = ("select 'DGB|lo|'||nvl(sum(sofar),0) from v$session_longops where opname like 'RMAN%%datafile%%' "
               "and start_time >= sysdate-%d/86400;")


@dataclass
class Progress:
    job: str = ""
    percent: int = -1            # -1 = not known yet
    done: int = 0
    total: int = 0
    seconds_left: int = -1
    phase: str = ""

    def text(self) -> str:
        parts = ["%s: %s" % (self.job, self.phase)]
        if self.percent >= 0:
            parts.append("%d%%" % self.percent)
        if self.total and self.done:
            parts.append("%s of %s" % (util.fmt_bytes(self.done), util.fmt_bytes(self.total)))
        if self.seconds_left >= 0:
            parts.append("about %s left" % (fmt_duration(self.seconds_left) if self.seconds_left >= 60 else "1m"))
        return "   ".join(parts)


class Meter:
    """Measures one job.  ``databases`` are the servers whose RMAN sessions do the work; the higher number counts,
    because sender and receiver of the same block both report it."""

    def __init__(self, ora: Ora, job: str, databases: List[HostCfg], block_size: int) -> None:
        self.ora, self.job, self.databases, self.block_size = ora, job, databases, block_size or 8192
        self._best = 0

    def _running_bytes(self, age: int) -> int:
        def read(h: HostCfg) -> int:
            o = self.ora.sql(h, LONGOPS_SQL % (age + 5), check=False, timeout=60)
            v = o.val("lo")
            return int(v) if v.isdigit() else 0      # not mounted yet, restarting ...: nothing to report
        return max(util.in_parallel(*[lambda h=h: read(h) for h in self.databases])) * self.block_size

    def measure(self, st: JobState) -> Progress:
        p = Progress(self.job, total=sum(n for _s, n in st.plan), phase="running")
        todo = [(s, n) for s, n in st.plan if s not in st.steps]
        before = p.total - sum(n for _s, n in todo)
        if len(st.plan) > 1 and todo:
            p.phase = "step %d of %d (%s)" % (len(st.plan) - len(todo) + 1, len(st.plan), todo[0][0])
        if st.recovering:
            p.phase = "copy finished, applying archived redo"
            p.done, p.percent = p.total, 99
            return p
        if not p.total:
            return p
        now = min(self._running_bytes(st.age), todo[0][1]) if todo and todo[0][1] else 0
        p.done = self._best = max(self._best, before + now)
        p.percent = min(99, int(p.done * 100 / p.total))          # 100 only when the job says that it is finished
        if now and st.age >= 30:
            p.seconds_left = int((p.total - p.done) * st.age / now)
        return p
