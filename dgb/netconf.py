"""Text editing of tnsnames.ora, listener.ora and sqlnet.ora (pure functions).

All entries written by this program sit between ``# DGB BEGIN <tag>`` and
``# DGB END <tag>`` marker comments, so a second run replaces them instead of
duplicating them, and nothing outside the markers is ever touched.
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple


def _marker_re(tag: str) -> "re.Pattern[str]":
    return re.compile(r"^[ \t]*# DGB BEGIN %s[ \t]*\n.*?^[ \t]*# DGB END %s[ \t]*\n?" % (re.escape(tag), re.escape(tag)),
                      re.M | re.S)


def wrap(tag: str, body: str, indent: str = "") -> str:
    body = body.rstrip("\n")
    lines = ["%s# DGB BEGIN %s" % (indent, tag)] + body.splitlines() + ["%s# DGB END %s" % (indent, tag)]
    return "\n".join(lines) + "\n"


def upsert_marked(text: str, tag: str, block: str) -> str:
    """Replace the marked block for tag, or append it at the end."""
    pat = _marker_re(tag)
    if pat.search(text):
        return pat.sub(lambda _m: block, text, count=1)
    if text and not text.endswith("\n"):
        text += "\n"
    return text + ("\n" if text.strip() else "") + block


def remove_marked(text: str, tag: str) -> str:
    return _marker_re(tag).sub("", text)


# --------------------------------------------------------------------------- tnsnames
def tns_entry(alias: str, host: str, port: int, service: str) -> str:
    body = (
        "%s =\n"
        "  (DESCRIPTION =\n"
        "    (ADDRESS = (PROTOCOL = TCP)(HOST = %s)(PORT = %d))\n"
        "    (CONNECT_DATA =\n"
        "      (SERVER = DEDICATED)\n"
        "      (SERVICE_NAME = %s)\n"
        "    )\n"
        "  )\n" % (alias, host, port, service))
    return wrap("TNS " + alias, body)


def has_unmanaged_alias(text: str, alias: str) -> bool:
    """True if an alias with this name exists outside our marker block."""
    stripped = remove_marked(text, "TNS " + alias)
    return bool(re.search(r"(?mi)^[ \t]*%s(\.[A-Za-z0-9_.]+)?[ \t]*=" % re.escape(alias), stripped))


def upsert_tns(text: str, alias: str, host: str, port: int, service: str) -> Tuple[str, bool]:
    """Return (new text, changed). Does nothing if the alias is defined outside our markers."""
    if has_unmanaged_alias(text, alias):
        return text, False
    block = tns_entry(alias, host, port, service)
    new = upsert_marked(text, "TNS " + alias, block)
    return new, new != text


# --------------------------------------------------------------------------- listener.ora
def sid_desc(global_dbname: str, sid: str, oracle_home: str, indent: str = "    ") -> str:
    return (
        "%s(SID_DESC =\n"
        "%s  (GLOBAL_DBNAME = %s)\n"
        "%s  (ORACLE_HOME = %s)\n"
        "%s  (SID_NAME = %s)\n"
        "%s)\n" % (indent, indent, global_dbname, indent, oracle_home, indent, sid, indent))


def _find_block_end(text: str, start: int) -> Optional[Tuple[int, int]]:
    """From position start (after '='), find the first '(' and its matching ')'.

    Returns (open_index, close_index) or None.  Comment lines (# ...) are ignored.
    """
    i, n, depth, open_idx = start, len(text), 0, -1
    while i < n:
        c = text[i]
        if c == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "(":
            if depth == 0:
                open_idx = i
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0 and open_idx >= 0:
                return open_idx, i
            if depth < 0:
                return None
        i += 1
    return None


def listener_entries(tag: str, entries: List[Tuple[str, str, str]]) -> str:
    body = "".join(sid_desc(g, s, oh) for g, s, oh in entries)
    return wrap(tag, body, indent="    ")


def upsert_listener(text: str, listener: str, tag: str, entries: List[Tuple[str, str, str]]) -> str:
    """Insert static SID_DESC entries for the listener, inside SID_LIST_<listener>.

    entries: [(global_dbname, sid, oracle_home), ...]
    """
    text = remove_marked(text, tag)
    block = listener_entries(tag, entries)
    m = re.search(r"(?im)^[ \t]*SID_LIST_%s[ \t]*=" % re.escape(listener), text)
    if m:
        span = _find_block_end(text, m.end())
        if span is None:
            raise ValueError("cannot parse SID_LIST_%s in listener.ora (unbalanced parentheses)" % listener)
        _open, close = span
        # insert before the closing parenthesis of "(SID_LIST = ...)"
        line_start = text.rfind("\n", 0, close) + 1
        prefix_is_blank = text[line_start:close].strip() == ""
        if prefix_is_blank:
            return text[:line_start] + block + text[line_start:]
        return text[:close].rstrip() + "\n" + block + "  " + text[close:]
    if text and not text.endswith("\n"):
        text += "\n"
    return text + "\nSID_LIST_%s =\n  (SID_LIST =\n%s  )\n" % (listener, block)


# --------------------------------------------------------------------------- sqlnet.ora
def wallet_block(directory: str) -> str:
    body = (
        "ENCRYPTION_WALLET_LOCATION =\n"
        "  (SOURCE = (METHOD = FILE)\n"
        "    (METHOD_DATA = (DIRECTORY = %s)))\n" % directory)
    return wrap("wallet", body)


def has_unmanaged_wallet_location(text: str) -> bool:
    stripped = remove_marked(text, "wallet")
    return bool(re.search(r"(?mi)^[ \t]*(ENCRYPTION_WALLET_LOCATION|WALLET_LOCATION)[ \t]*=", stripped))


def upsert_wallet_location(text: str, directory: str) -> Tuple[str, bool]:
    if has_unmanaged_wallet_location(text):
        return text, False
    new = upsert_marked(text, "wallet", wallet_block(directory))
    return new, new != text
