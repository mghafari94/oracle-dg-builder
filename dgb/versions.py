"""Release-dependent behaviour of the commands that DG Builder generates.

Every entry names the release where the behaviour changes and where that was taken from, so a change
for a new release is a one-line edit here.  Sources are the Oracle documentation set of the release
named in each note.
"""
from __future__ import annotations

from typing import List, Tuple

Ver = Tuple[int, int]

# (key, first release that has it, what the application does, reference)
RULES = [
    ("dgmgrl_add_database", (11, 1),
     "ADD DATABASE <db> AS CONNECT IDENTIFIER IS <alias>; the MAINTAINED AS clause is never sent",
     "Data Guard Broker 11.1 appendix A: MAINTAINED AS is deprecated, the broker detects the standby type; "
     "the 12.2 to 26ai command reference has no MAINTAINED AS (26ai rejects it with a syntax error)"),
    ("broker_members_header", (12, 2),
     "SHOW CONFIGURATION lists 'Members:'; older releases print 'Databases:' (both are parsed)",
     "Data Guard Broker reference 12.2 and later; 10g and 11g print 'Databases:'"),
    ("duplicate_backupset", (12, 1),
     "DUPLICATE ... FROM ACTIVE DATABASE USING [COMPRESSED] BACKUPSET and SECTION SIZE; 11.2 gets image copies automatically",
     "Backup and Recovery guide 12.1 to 26ai: active duplication with backup sets starts with 12.1; "
     "earlier releases send image copies"),
    ("fastsync", (12, 1),
     "LogXptMode FASTSYNC (MaxAvailability without waiting for the standby write)",
     "Data Guard Concepts 12.1"),
    ("multitenant", (12, 1),
     "CDB and PDB handling (ALTER PLUGGABLE DATABASE ALL OPEN, per-PDB files)",
     "Multitenant architecture starts with 12.1"),
    ("restore_from_service_native", (12, 1),
     "RESTORE / RECOVER ... FROM SERVICE exists in the RMAN of this release",
     "My Oracle Support note 2283978.1 and the Data Guard guide (RMAN over the network, 12.1)"),
    ("restore_from_service", (19, 0),
     "RESTORE ... FROM SERVICE build method (the application offers it from 19c)",
     "application policy: validated for 19c and later although RMAN has it from 12.1"),
    ("password_file_12_2", (12, 2),
     "password files are created in the 12.2 format by default; the application never passes FORMAT or IGNORECASE",
     "Database Security guide 12.2 (ORAPWD FORMAT defaults to 12.2); IGNORECASE is gone from the 12.2 syntax"),
    ("orapwd_password_prompted", (21, 0),
     "ORAPWD of this release lists no PASSWORD= argument and prompts for the SYS password; the application copies the "
     "primary password file first and uses ORAPWD only as a fallback",
     "orapwd -h of 21c: 'password - password for SYS will be prompted'"),
    ("wallet_root", (19, 0),
     "WALLET_ROOT based TDE wallet location is copied as is",
     "Oracle 19c Advanced Security guide"),
]

# Short names that people use for the release families.
_LABELS = [((23, 26), "26ai"), ((23, 0), "23ai"), ((21, 0), "21c"), ((19, 0), "19c"), ((18, 0), "18c"),
           ((12, 2), "12.2"), ((12, 1), "12.1"), ((11, 2), "11.2")]


def release_label(ver: Ver) -> str:
    """'19c', '26ai' ... for a (major, minor) tuple.  v$instance reports 26ai as 23.26."""
    for first, name in _LABELS:
        if ver >= first:
            return name
    return "%d.%d" % ver


def add_database_command(db_unique_name: str, alias: str) -> str:
    """The broker ADD DATABASE statement.  The same text is valid from 11.1 to 26ai (see RULES)."""
    return "add database '%s' as connect identifier is %s;" % (db_unique_name, alias)


def effective_dup_method(ver: Ver, method: str) -> Tuple[str, str]:
    """(method used, note).  Releases before 12.1 can only send image copies; the method is adjusted, not refused."""
    if method != "image" and not has(ver, "duplicate_backupset"):
        return "image", ("Release %s sends image copies in an active duplicate: USING BACKUPSET, COMPRESSED and "
                         "SECTION SIZE are left out" % release_label(ver))
    return method, ""


def release_notes(ver: Ver) -> List[Tuple[bool, str, str]]:
    """[(active for this release, what, reference)] in the order of RULES."""
    return [(ver >= first, what, ref) for _key, first, what, ref in RULES]


def has(ver: Ver, key: str) -> bool:
    for k, first, _what, _ref in RULES:
        if k == key:
            return ver >= first
    raise KeyError(key)
