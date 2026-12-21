"""Big-database planner: rough time and redo estimates for the active duplicate.

These are estimates from numbers the user supplies (throughput) and numbers read from the
database (size, archived redo per day). They are not guarantees; real throughput varies.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List

from . import util

MiB = 1024 ** 2
GiB = 1024 ** 3
TiB = 1024 ** 4


@dataclass
class PlanItem:
    level: str      # INFO | WARN
    title: str
    detail: str = ""


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d:
        return "%dd %dh" % (d, h)
    if h:
        return "%dh %dm" % (h, m)
    return "%dm" % m


def build_estimate(df_total: int, net_mbps: int) -> float:
    """Seconds to copy df_total bytes at net_mbps MB/s (0 if unknown)."""
    if net_mbps <= 0:
        return 0.0
    return df_total / float(net_mbps * MiB)


def plan(df_total: int, df_max: int, daily_redo: int, net_mbps: int, primary_fra_bytes: int,
         use_source: bool, channels: int, section_size: str) -> List[PlanItem]:
    out: List[PlanItem] = []
    out.append(PlanItem("INFO", "Data to copy: %s" % util.fmt_bytes(df_total),
                        "%s per day of archived redo on the primary (last 7 days)" % util.fmt_bytes(daily_redo)))
    if net_mbps <= 0:
        out.append(PlanItem("INFO", "Throughput not entered",
                            "Enter the expected MB/s (measure it with a large file copy or iperf between the "
                            "RMAN host and the standby) to get a time and redo estimate."))
        secs = 0.0
    else:
        secs = build_estimate(df_total, net_mbps)
        out.append(PlanItem("INFO", "Estimated copy time: %s at %d MB/s" % (fmt_duration(secs), net_mbps),
                            "Estimate only: real throughput depends on storage, CPU, compression and channels."))
        redo = int(daily_redo * secs / 86400.0)
        out.append(PlanItem("INFO", "Redo generated during the copy: about %s" % util.fmt_bytes(redo),
                            "All of it must stay available (archived logs) until the standby has applied it."))
        if primary_fra_bytes > 0 and redo > primary_fra_bytes * 0.5:
            out.append(PlanItem("WARN", "Redo during the build (%s) is more than half of the primary recovery area (%s)"
                                % (util.fmt_bytes(redo), util.fmt_bytes(primary_fra_bytes)),
                                "Archived logs that the standby still needs must not be deleted or the build fails. "
                                "Enlarge the recovery area or the archive destination first."))
        if secs > 24 * 3600:
            out.append(PlanItem("WARN", "The build will run longer than a day",
                                "An active duplicate cannot be resumed. A failure after many hours means starting over. "
                                "The job runs detached on the server, so a lost connection or a closed application does "
                                "not stop it."))
        if secs > 72 * 3600:
            out.append(PlanItem("WARN", "More than 3 days: consider a restartable method",
                                "RESTORE DATABASE FROM SERVICE (12.1+) can skip files that are already restored when "
                            "re-run, or restore from an existing backup. This app offers restore_service for 19c+ "
                            "and backup_restore with shared staging; validate either method in a lab first."))
    if not use_source and df_total >= 10 * TiB:
        out.append(PlanItem("INFO", "Large database: consider a standby as the source",
                            "Duplicating from an existing standby keeps the read load off the primary "
                            "(Profile > Build source)."))
    if df_max >= 16 * GiB and not section_size:
        out.append(PlanItem("WARN", "Largest datafile is %s and no section size is set" % util.fmt_bytes(df_max),
                            "Without a section size one channel copies a whole file."))
    return out
