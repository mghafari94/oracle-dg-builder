"""Small helpers: validation whitelists, size parsing, quoting, secret masking."""
from __future__ import annotations

import re
import shlex
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

SID_RE = re.compile(r"^\+?[A-Za-z0-9_]{1,30}\Z")
DBNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,7}\Z")
DBUNIQ_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,29}\Z")
CFGNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,29}\Z")
HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,253}\Z")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
FS_PATH_RE = re.compile(r"^/[A-Za-z0-9_./+=@-]*\Z")
ASM_PATH_RE = re.compile(r"^\+[A-Za-z0-9_]+(/[A-Za-z0-9_./-]*)?\Z")
LISTENER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}\Z")
SIZE_RE = re.compile(r"^[ \t]*(\d+(?:\.\d+)?)[ \t]*([KMGT]?)B?[ \t]*\Z", re.I)

_UNITS = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}


def is_asm_path(p: str) -> bool:
    return p.startswith("+")


def is_fs_path(p: str) -> bool:
    return bool(FS_PATH_RE.match(p)) and ".." not in p.split("/")


def is_asm_or_fs(p: str) -> bool:
    return bool(ASM_PATH_RE.match(p)) or is_fs_path(p)


def parse_size(text: str) -> int:
    """'64G' -> bytes. Raises ValueError."""
    m = SIZE_RE.match(text or "")
    if not m:
        raise ValueError("invalid size: %r" % text)
    result = int(Decimal(m.group(1)) * _UNITS[m.group(2).upper()])
    if not 0 < result <= 2**63 - 1:
        raise ValueError("size must be positive and fit in a signed 64-bit byte count")
    return result


def fmt_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f TB" % n


def size_to_rman(nbytes: int) -> str:
    """Render a byte count as an RMAN/Oracle size literal (whole K, M or G)."""
    for unit, mult in (("G", 1024 ** 3), ("M", 1024 ** 2), ("K", 1024)):
        if nbytes % mult == 0 and nbytes >= mult:
            return "%d%s" % (nbytes // mult, unit)
    return "%dK" % max(1, (nbytes + 1023) // 1024)


def sh(s: str) -> str:
    return shlex.quote(s)


def mask(text: str, secrets) -> str:
    """Replace every non-empty secret in text by ******."""
    for s in sorted(set(filter(None, secrets)), key=len, reverse=True):
        text = text.replace(s, "******")
    return text


def check_secret(pw: str) -> str | None:
    """Return an error text if the SYS password cannot be passed safely, else None."""
    if not pw:
        return "SYS password is empty"
    if any(c in pw for c in ('"', "\n", "\r", "\x00")):
        return 'SYS password must not contain double quotes or line breaks'
    try:
        pw.encode("ascii")
    except UnicodeEncodeError:
        return "SYS password must be ASCII"
    return None


def parse_version(v: str) -> tuple[int, int]:
    """'19.0.0.0.0' -> (19, 0); '11.2.0.4.0' -> (11, 2); '12.1.0.2.0' -> (12, 1)."""
    parts = (v or "0.0").split(".")
    try:
        return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return 0, 0


def ver_ge(v: tuple[int, int], major: int, minor: int = 0) -> bool:
    return v >= (major, minor)


def in_parallel(*jobs) -> list:
    """Run callables at the same time and return their results in order; waits for all, then raises the first error."""
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(j) for j in jobs]
    return [f.result() for f in futures]
