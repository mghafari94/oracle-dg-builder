"""Remote script building blocks and the thin Oracle command layer.

Every script starts with an environment header for one Oracle home.  Machine
readable output uses lines of the form ``DGB|key|value|...``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from .models import HostCfg
from .transport import RunResult, Transport
from .util import sh, mask, check_secret

SQL_PRE = ("set define off pagesize 0 linesize 4000 trimspool on feedback off heading off "
           "verify off echo off termout on long 100000 sqlblanklines on")

_ERR_RE = re.compile(r"^(ORA-\d{5}|SP2-\d{4}|TNS-\d{5}|RMAN-\d{5}|DGM-\d{5})", re.M)


class OraError(Exception):
    def __init__(self, msg: str, out: str = ""):
        super().__init__(msg)
        self.out = out


def env_header(h: HostCfg, grid: bool = False, extra_home: str = "") -> str:
    oh = extra_home or (h.grid_home if grid else h.oracle_home)
    sid = h.grid_sid if grid else h.oracle_sid
    lines = [
        "#!/bin/bash",
        "umask 022",
        "export ORACLE_HOME=%s" % sh(oh),
        "export ORACLE_SID=%s" % sh(sid),
        'export PATH="$ORACLE_HOME/bin:$ORACLE_HOME/OPatch:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"',
        'export LD_LIBRARY_PATH="$ORACLE_HOME/lib"',
        "export NLS_LANG=AMERICAN_AMERICA.AL32UTF8",
        "export NLS_DATE_FORMAT='YYYY-MM-DD HH24:MI:SS'",
        "unset TWO_TASK LOCAL ORACLE_PATH SQLPATH ORACLE_BASE_HOME",
    ]
    if h.tns_admin and not grid:
        lines.append("export TNS_ADMIN=%s" % sh(h.tns_admin))
    else:
        lines.append("unset TNS_ADMIN")
    lines.append('emit() { local IFS="|"; echo "DGB|$*"; }')
    return "\n".join(lines) + "\n"


READ_SECRET = 'IFS= read -r DGB_PW || DGB_PW=""\n'


def sqlplus_block(sql: str, as_: str = "sysdba", stop_on_error: bool = False) -> str:
    pre = SQL_PRE + ("\nwhenever sqlerror exit failure\nwhenever oserror exit failure" if stop_on_error else "")
    return "sqlplus -s / as %s <<'DGBSQL' 2>&1\n%s\n%s\nexit\nDGBSQL\n" % (as_, pre, sql.strip())


def sqlplus_remote_block(sql: str, alias: str, as_: str = "sysdba", stop_on_error: bool = True) -> str:
    """sqlplus through a net service name; the password comes from $DGB_PW (printf is a builtin)."""
    pre = SQL_PRE + ("\nwhenever sqlerror exit failure" if stop_on_error else "")
    return ("{ printf 'connect sys/\"%%s\"@%s as %s\\n' \"$DGB_PW\"; cat <<'DGBSQL'\n%s\n%s\nexit\nDGBSQL\n} "
            "| sqlplus -s /nolog 2>&1\n") % (alias, as_, pre, sql.strip())


@dataclass
class Out:
    raw: str
    rc: int = 0
    rows: List[List[str]] = field(default_factory=list)

    @staticmethod
    def parse(res: RunResult) -> "Out":
        rows = []
        for line in res.out.splitlines():
            if line.startswith("DGB|"):
                rows.append(line.split("|"))
        return Out(res.out, res.rc, rows)

    def all(self, key: str) -> List[List[str]]:
        return [r[2:] for r in self.rows if len(r) > 1 and r[1] == key]

    def first(self, key: str, default: Optional[List[str]] = None) -> Optional[List[str]]:
        for r in self.rows:
            if len(r) > 1 and r[1] == key:
                return r[2:]
        return default

    def val(self, key: str, default: str = "") -> str:
        r = self.first(key)
        return "|".join(r) if r else default

    def errors(self) -> List[str]:
        return [m.group(0) for m in _ERR_RE.finditer(self.raw)]


class Ora:
    """Runs scripts / SQL on a host through a Transport."""

    def __init__(self, tr: Transport, log: Callable[[str], None] = lambda s: None) -> None:
        self.tr = tr
        self.log = log

    def script(self, h: HostCfg, body: str, secret: Optional[str] = None, grid: bool = False,
               timeout: int = 900, stream: bool = False, extra_home: str = "") -> Out:
        text = env_header(h, grid=grid, extra_home=extra_home)
        if secret is not None:
            error = check_secret(secret)
            if error:
                raise OraError(error)
            text += READ_SECRET
        text += body
        res = self.tr.run(h, text, secret=secret, timeout=timeout,
                          on_line=(lambda line: self.log(mask(line, [secret]))) if stream else None)
        res.out = mask(res.out, [secret])
        return Out.parse(res)

    def sql(self, h: HostCfg, sql: str, as_: str = "sysdba", check: bool = True,
            timeout: int = 300, stop_on_error: bool = False, grid: bool = False) -> Out:
        out = self.script(h, sqlplus_block(sql, as_=as_, stop_on_error=stop_on_error),
                          timeout=timeout, grid=grid)
        if check and (out.errors() or out.rc != 0):
            raise OraError("SQL failed on %s: %s" % (h.host, "; ".join(out.errors()) or "rc=%d" % out.rc), out.raw)
        return out
