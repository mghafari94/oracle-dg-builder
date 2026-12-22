#!/usr/bin/env python3
"""Fake Oracle command line tools for tests (sqlplus, rman, dgmgrl, orapwd, lsnrctl, tnsping, asmcmd, opatch).

State of each fake Oracle home lives in $ORACLE_HOME/fake_state.json.
This is NOT an Oracle simulator - it only answers the exact statements DG Builder sends,
and it prints an SP2-9999 error for anything it does not know, so drift is noticed.
"""
import json
import os
import re
import sys

OH = os.environ.get("ORACLE_HOME", ".")
SID = os.environ.get("ORACLE_SID", "X")
STATE = os.path.join(OH, "fake_state.json")


_loaded = ""


def load():
    global _loaded
    with open(STATE) as f:
        s = json.load(f)
    _loaded = json.dumps(s, sort_keys=True)
    return s


def write_state(path, s):
    """Atomic: DG Builder reads both servers at the same time."""
    tmp = "%s.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, path)


def save(s):
    if json.dumps(s, sort_keys=True) != _loaded:       # a session that only reads must not overwrite a parallel change
        write_state(STATE, s)


def out(line):
    sys.stdout.write(line + "\n")


def peer():
    with open(STATE) as f:
        p = json.load(f).get("peer")
    if p and os.path.exists(os.path.join(p, "fake_state.json")):
        with open(os.path.join(p, "fake_state.json")) as f:
            return json.load(f)
    return {}


# ------------------------------------------------------------------------------ sqlplus
def split_statements(text):
    stmts, cur = [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line and not cur:
            continue
        low = line.lower()
        if not cur and re.match(r"(set |whenever |exit|connect |startup|shutdown|spool)", low):
            stmts.append(line)
            continue
        cur.append(line)
        if line.endswith(";"):
            stmts.append(" ".join(cur))
            cur = []
    if cur:
        stmts.append(" ".join(cur))
    return stmts


def select(st, state):
    keys = re.findall(r"'DGB\|(\w+)\|'", st)
    k = keys[0] if keys else ""
    db = state["db"]
    inst = state["instance"]
    if k == "version":
        out("DGB|version|%s" % state["version"])
    elif k == "banner":
        out("DGB|banner|%s" % state["banner"])
    elif k == "instance":
        out("DGB|instance|%s|%s|%s" % (SID, "fakehost", inst["status"]))
    elif k == "db":
        out("DGB|db|%s|%s|%s|%s|%s|%s|%s|%s" % (db["name"], db["dbid"], db["log_mode"], db["force_logging"],
                                              db["role"], db["open_mode"], db["protection"], db["flashback"]))
    elif k == "cdb":
        out("DGB|cdb|%s" % db.get("cdb", "NO"))
    elif k == "param":
        names = re.findall(r"'([a-z_0-9]+)'", st.split(" in (")[-1])
        for n in names:
            if n in state["params"]:
                out("DGB|param|%s|%s" % (n, state["params"][n]))
    elif k == "df":
        dfs = state["datafiles"]
        out("DGB|df|%d|%d|%d" % (len(dfs), sum(d["bytes"] for d in dfs), max(d["bytes"] for d in dfs)))
    elif k == "df_first":
        out("DGB|df_first|%s" % state["datafiles"][0]["name"])
    elif k == "df_dir":
        for d in sorted({x["name"].rsplit("/", 1)[0] for x in state["datafiles"] if not x["name"].startswith("+")}):
            out("DGB|df_dir|%s" % d)
    elif k == "df_dg":
        for d in sorted({x["name"].split("/")[0] for x in state["datafiles"] if x["name"].startswith("+")}):
            out("DGB|df_dg|%s" % d)
    elif k == "lf_first":
        out("DGB|lf_first|%s" % state["redo_first"])
    elif k == "lf_dir":
        r = state["redo_first"]
        if not r.startswith("+"):
            out("DGB|lf_dir|%s" % r.rsplit("/", 1)[0])
    elif k == "redo":
        for t, v in sorted(state["redo"].items()):
            out("DGB|redo|%s|%d|%d|%d" % (t, v[0], v[1], v[2]))
    elif k == "srl":
        for t, v in sorted(state["srl"].items()):
            out("DGB|srl|%s|%d|%d" % (t, v[0], v[1]))
    elif k == "maxgrp":
        mg = max([v[2] for v in state["redo"].values()] + [g for g in state.get("srl_groups", [])] + [0])
        out("DGB|maxgrp|%d" % mg)
    elif k == "pwusers":
        out("DGB|pwusers|2")
    elif k == "sga":
        out("DGB|sga|%d" % state.get("sga", 4 * 1024 ** 3))
    elif k == "tde":
        for r in state.get("tde", []):
            out("DGB|tde|" + "|".join(r))
    elif k == "tde_ts":
        out("DGB|tde_ts|%d" % state.get("tde_ts", 0))
    elif k == "tde_cols":
        out("DGB|tde_cols|0")
    elif k == "arch":
        out("DGB|arch|%d" % state.get("arch_week", 70 * 1024 ** 3))
    elif k == "fra":
        out("DGB|fra|%d|%d|0" % (state.get("fra_limit", 200 * 1024 ** 3), 10 * 1024 ** 3))
    elif k == "fb":
        out("DGB|fb|%d" % state.get("fb_est", 0))
    elif k == "dest":
        pass
    elif k == "st":
        out("DGB|st|%s" % inst["status"])
    elif k == "s":
        out("DGB|s|%s|%s|%s" % (db["role"], db["open_mode"], db["flashback"]))
    elif k == "inst":
        out("DGB|inst|%s" % inst["status"])
    elif k == "p":
        if "protection_mode" in st:
            out("DGB|p|%s|%s|%s|%s" % (db["role"], db["open_mode"], db["protection"], "TO STANDBY"))
        else:
            out("DGB|p|%s|%s|%s" % (db["role"], db["open_mode"], "NOT ALLOWED"))
    elif k == "max":
        out("DGB|max|1|%d" % state["seq"])
    elif k == "seq":
        out("DGB|seq|1|%d" % state["seq"])
    elif k == "app":
        pe = peer()
        out("DGB|app|1|%d" % pe.get("seq", state["seq"]))
    elif k == "dg":
        out("DGB|dg|transport lag|+00 00:00:00")
        out("DGB|dg|apply lag|+00 00:00:01")
    elif k == "mrp" and state.get("no_managed_standby") or k == "mrpn" and "v$managed_standby" in st and state.get("no_managed_standby"):
        out("ORA-00942: table or view does not exist")
    elif k in ("mrp", "mrp2"):
        out("DGB|%s|MRP0|APPLYING_LOG|1|%d" % (k, state["seq"]))
    elif k == "lo":
        if inst["status"] == "DOWN":
            out("ORA-01034: ORACLE not available")
        else:
            out("DGB|lo|%d" % state.get("longops_blocks", 0))
    elif k == "sparam":
        for n, v in state["params"].items():
            if n == "dg_broker_start" or n.startswith("log_archive_dest") and "service" in v.lower():
                out("DGB|sparam|%s|%s" % (n, v))
    elif k == "gap":
        out("DGB|gap|0")
    elif k == "pwok":
        out("DGB|pwok|SYS")
    elif k == "prot":
        out("DGB|prot|%s|%s" % (db["protection"], db["protection"]))
    elif k == "sync":
        x = state.get("broker", {}).get("xpt", {})
        peer_name = state.get("peer_unique", "stby")
        out("DGB|sync|%s" % ("OK" if x.get(peer_name, "async") in ("sync", "fastsync") and state.get("sync_ok", True) else "CHECK CONFIGURATION"))
    elif k == "psrl" or k == "ssrl":
        out("DGB|%s|%d" % (k, sum(v[0] for v in state["srl"].values())))
    elif k == "prim":
        out("DGB|prim|%s|%s|%s|NO|NO|NO" % (db["role"], db["log_mode"], db["protection"]))
    elif k == "srole":
        out("DGB|srole|%s|%s" % (db["role"], db["open_mode"]))
    elif k == "dbn":
        out("DGB|dbn|%s" % db["name"])
    elif k in ("unsup", "nouniq", "ev"):
        for r in state.get("rows_" + k, []):
            out("DGB|%s|%s" % (k, r))
    elif k == "ldest":
        d = state["params"].get("log_archive_dest_2")
        if d:
            out("DGB|ldest|log_archive_dest_2|%s" % d)
    elif k == "mrpn":
        out("DGB|mrpn|%d" % (1 if db["role"] == "PHYSICAL STANDBY" and not state.get("mrp_stopped") else 0))
    elif k == "dfl":
        for i, d in enumerate(state["datafiles"], 1):
            out("DGB|dfl|%d|%d|%s" % (i, d["bytes"], d["name"]))
    elif k == "scn":
        out("DGB|scn|%d" % state.get("scn", 5000))
    elif k == "ls":
        if state.get("lsapply"):
            state["ls_polls"] = state.get("ls_polls", 0) + 1
            out("DGB|ls|%s|Y" % ("LOADING DICTIONARY" if state["ls_polls"] < 2 else "APPLYING"))
    elif k == "prog":
        if state.get("lsapply"):
            out("DGB|prog|2026-12-17 10:00:00|2026-12-17 10:00:03|1000|1010")
    elif "select group# from (select group# from v$log" in st:
        for g in range(1, 4):
            out(str(g))
    else:
        out("SP2-9999: fake sqlplus does not know this select: %s" % st[:120])


def command(st, state):
    low = st.lower().rstrip(";").strip()
    if low.startswith(("set ", "whenever ", "exit", "spool")):
        return
    m = re.match(r"create spfile from pfile='([^']+)'", low)
    if m:
        pf = st.split("pfile='")[1].split("'")[0]
        if not os.path.exists(pf):
            out("ORA-01078: failure in processing system parameters")
            return
        for line in open(pf).read().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                state["params"][k.strip().lower()] = v.strip().strip("'")
        state["spfile_ok"] = True
        return
    if low == "startup nomount":
        if not state.get("spfile_ok"):
            out("ORA-01078: failure in processing system parameters")
            return
        state["instance"]["status"] = "STARTED"
        state["db"]["name"] = state["params"].get("db_name", "")
        out("ORACLE instance started.")
        return
    if low.startswith("alter database clear logfile group"):
        state["cleared"] = state.get("cleared", 0) + 1
        return
    m = re.match(r"startup nomount pfile='([^']+)'", low)
    if m:
        pf = st.split("pfile='")[1].split("'")[0]
        if not os.path.exists(pf):
            out("ORA-01078: failure in processing system parameters")
            return
        state["instance"]["status"] = "STARTED"
        state["db"]["name"] = re.search(r"db_name='([^']+)'", open(pf).read()).group(1)
        out("ORACLE instance started.")
        return
    if low == "alter database force logging":
        state["db"]["force_logging"] = "YES"
    elif low == "alter database flashback on":
        state["db"]["flashback"] = "YES"
    elif low.startswith("alter system set "):
        m = re.match(r"alter system set (\w+)=('(.*)'|\w+) scope=both", st.rstrip(";"), re.I)
        if not m:
            out("ORA-00922: missing or invalid option (fake)")
        else:
            state["params"][m.group(1).lower()] = m.group(3) if m.group(3) is not None else m.group(2)
    elif low.startswith("alter database add standby logfile"):
        m = re.match(r"alter database add standby logfile thread (\d+) group (\d+) (\(.*\) )?size (\d+)", low)
        if not m:
            out("ORA-00933: SQL command not properly ended (fake): " + low)
        else:
            t = m.group(1)
            c, sz = state["srl"].get(t, [0, 0])
            state["srl"][t] = [c + 1, int(m.group(4))]
            state.setdefault("srl_groups", []).append(int(m.group(2)))
    elif low == "alter system archive log current":
        state["seq"] += 1
    elif low == "alter database open read only" and state.get("open_fails"):
        out("ORA-10458: standby database requires recovery")
    elif low == "alter database open read only":
        state["db"]["open_mode"] = "READ ONLY WITH APPLY"
    elif low == "alter pluggable database all open":
        pass
    elif low.startswith("execute dbms_logstdby.build"):
        state["built"] = True
    elif low == "alter database recover managed standby database cancel":
        state["mrp_stopped"] = True
    elif low.startswith("alter database recover to logical standby "):
        if not peer().get("built"):
            out("ORA-16239: fake: dictionary not found in the redo (BUILD was not run)")
        elif not state.get("mrp_stopped"):
            out("ORA-16136: fake: Managed Standby Recovery must be stopped first")
        else:
            state["db"]["role"] = "LOGICAL STANDBY"
            state["db"]["name"] = low.split()[-1].upper()
            state["db"]["open_mode"] = "MOUNTED"
    elif low == "shutdown immediate":
        state["instance"]["status"] = "DOWN"
    elif low == "startup mount":
        state["instance"]["status"] = "MOUNTED"
        state["db"]["open_mode"] = "MOUNTED"
    elif low == "alter database open resetlogs":
        state["instance"]["status"] = "OPEN"
        state["db"]["open_mode"] = "READ WRITE"
    elif low == "alter database start logical standby apply immediate":
        if state["db"]["role"] != "LOGICAL STANDBY":
            out("ORA-16109: fake: not a logical standby")
        else:
            state["lsapply"] = 1
    elif low == "alter database stop logical standby apply":
        state["lsapply"] = 0
    else:
        out("SP2-9999: fake sqlplus does not know this statement: %s" % st[:120])


def sqlplus():
    text = sys.stdin.read()
    args = " ".join(sys.argv[1:])
    state = load()
    stmts = split_statements(text)
    if "/nolog" in args:
        first = stmts[0] if stmts else ""
        m = re.match(r'connect sys/"([^"]*)"@(\S+)', first, re.I)
        if not m:
            out("SP2-0306: Invalid option.")
            return
        if m.group(1) != state.get("syspw", "oracle"):
            out("ORA-01017: invalid username/password; logon denied")
            return
        if state["instance"]["status"] not in ("OPEN", "MOUNTED", "STARTED"):
            out("ORA-12528: TNS:listener: all appropriate instances are blocking new connections")
            return
        stmts = stmts[1:]
    for st in stmts:
        if st.lower().startswith("connect"):
            continue
        if st.lower().startswith("select"):
            if state["instance"]["status"] == "DOWN":
                out("ORA-01034: ORACLE not available")
                continue
            select(st, state)
        else:
            command(st, state)
    save(state)


# ------------------------------------------------------------------------------ rman
def rman():
    text = sys.stdin.read()
    state = load()
    pw = state.get("syspw", "oracle")
    if 'connect target sys/"%s"@' % pw not in text:
        out("RMAN-00571: ORA-01017 invalid username/password")
        sys.exit(1)
    out("RMAN> connect target *")
    out("RMAN> connect auxiliary *")
    m = re.search(r"duplicate target database.*?;\n", text, re.S)
    if not m:
        return rman_generic(text, state)
    if not m:
        out("RMAN-00558: error encountered while parsing input commands")
        sys.exit(1)
    cmd = m.group(0)
    for need in ("for standby", "from active database", "dorecover", "spfile", "nofilenamecheck"):
        if need not in cmd:
            out("RMAN-01009: syntax error: found no '%s'" % need)
            sys.exit(1)
    if _ver(state) < (12, 1):
        # releases before 12.1 know image copies only
        for bad in ("using backupset", "using compressed backupset", "section size"):
            if bad in cmd:
                out("RMAN-00558: error encountered while parsing input commands\nRMAN-01009: syntax error: found \"%s\"" % bad)
                sys.exit(1)
    import time as _t
    _t.sleep(float(state.get("rman_sleep", 0)))
    pe = peer()
    if pe.get("instance", {}).get("status") != "STARTED":
        out("RMAN-06217: not connected to auxiliary database with a net service name")
        sys.exit(1)
    # write the log of the command to the peer dir for assertions
    with open(os.path.join(state["peer"], "last_rman.txt"), "w") as f:
        f.write(text)
    # simulate the duplicate: standby becomes mounted physical standby
    pst = pe
    pst["db"].update({"role": "PHYSICAL STANDBY", "open_mode": "MOUNTED", "force_logging": "YES", "log_mode": "ARCHIVELOG"})
    pst["instance"]["status"] = "MOUNTED"
    sets = dict(re.findall(r"set (\w+)='(.*?)'(?=\s|$)", cmd))
    pst["params"].update({k: v for k, v in sets.items()})
    # SPFILE copies every parameter that is not SET, also redo transport to an existing standby
    for k, v in state["params"].items():
        if k.startswith("log_archive_dest_"):
            pst["params"].setdefault(k, v)
    pst["params"].setdefault("spfile", "+DATA/%s/spfile.ora" % sets.get("db_unique_name", "stby"))
    write_state(os.path.join(state["peer"], "fake_state.json"), pst)
    out("Starting Duplicate Db")
    out("Finished Duplicate Db at 2026-12-17")


def rman_generic(text, state):
    """restore from service / backup based commands, one command per line."""
    import glob
    import uuid
    inst = state["instance"]
    fail = state.get("rman_fail")

    def die(*lines):
        for l in lines:
            out(l)
        save(state)
        sys.exit(1)

    recover_err = False
    for raw in text.splitlines():
        line = raw.strip().rstrip(";").strip()
        low = line.lower()
        if not line or low.startswith(("connect ", "run {", "}", "exit", "allocate channel", "set newname")):
            continue
        out("RMAN> " + line)
        if fail and fail in low:
            state.pop("rman_fail")
            die("RMAN-00571: ===========================================================",
                "RMAN-03002: failure of %s command (fake)" % low.split()[0], "ORA-19505: failed to identify file (fake)")
        m = re.match(r"restore standby controlfile from service '(\w+)'", low)
        if m:
            if inst["status"] != "STARTED":
                die("RMAN-06403: could not obtain a fully authorized session")
            state["cf"] = 1
            continue
        m = re.match(r"restore standby controlfile from '(.+)'", line, re.I)
        if m:
            if inst["status"] != "STARTED" or not os.path.exists(m.group(1)):
                die("RMAN-06172: no AUTOBACKUP found or specified handle is not a valid copy or piece")
            state["cf"] = 1
            continue
        if low == "alter database mount":
            if not state.get("cf"):
                die("ORA-00205: error in identifying control file")
            inst["status"] = "MOUNTED"
            state["db"].update({"role": "PHYSICAL STANDBY", "open_mode": "MOUNTED", "force_logging": "YES", "log_mode": "ARCHIVELOG"})
            continue
        if low == "shutdown immediate":
            inst["status"] = "DOWN"
            state["cf"] = 0
            continue
        if low == "startup nomount":
            inst["status"] = "STARTED"
            continue
        m = re.match(r"restore datafile ([\d,]+)( from service '(\w+)')?", low)
        if m:
            if inst["status"] != "MOUNTED":
                die("RMAN-06003: ORACLE error from target database: ORA-01507: database not mounted")
            if m.group(2) is None and not state.get("cataloged"):
                die("RMAN-06026: some targets not found - aborting restore")
            state.setdefault("restored", [])
            for n in m.group(1).split(","):
                if int(n) not in state["restored"]:
                    state["restored"].append(int(n))
            state["restore_cmds"] = state.get("restore_cmds", 0) + 1
            continue
        if low == "switch database to copy":
            continue
        m = re.match(r"switch datafile (\d+)", low)
        if m:
            if int(m.group(1)) not in state.get("restored", []):
                die("RMAN-06571: datafile %s does not have recoverable copy" % m.group(1))
            continue
        m = re.match(r"catalog start with '(.*)' noprompt", line, re.I)
        if m:
            pre = m.group(1)
            if inst["status"] != "MOUNTED":
                die("RMAN-06003: ORACLE error from target database: ORA-01507: database not mounted")
            if pre.startswith("+") or glob.glob(pre + "*"):
                state["cataloged"] = True
                continue
            out("RMAN-07517: Reason: The file header is corrupted (fake: nothing found for %s)" % pre)
            continue
        if low.startswith("recover database"):
            if inst["status"] != "MOUNTED":
                die("RMAN-06003: ORACLE error from target database: ORA-01507: database not mounted")
            if "noredo" in low:
                state["scn"] = state.get("scn", 5000) + 1000
            else:
                recover_err = True
            continue
        if low.startswith("sql 'alter system archive log current'"):
            continue
        if low.startswith("backup "):
            m = re.search(r"format '([^']+)'", line)
            if not m:
                die("RMAN-00558: error encountered while parsing input commands (fake: no format)")
            path = m.group(1).replace("%U", uuid.uuid4().hex[:8])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").write("piece")
            continue
        die("RMAN-00558: error encountered while parsing input commands (fake: %s)" % line[:80])
    if recover_err:
        save(state)
        out("RMAN-00571: ===========================================================")
        out("RMAN-00569: =============== ERROR MESSAGE STACK FOLLOWS ===============")
        out("RMAN-03002: failure of recover command at fake time")
        out("RMAN-06054: media recovery requesting unknown archived log for thread 1 with sequence 99")
        sys.exit(1)
    save(state)


# ------------------------------------------------------------------------------ dgmgrl
def _ver(state):
    p = state.get("version", "19.0.0.0.0").split(".")
    return int(p[0]), int(p[1])


def dgmgrl():
    text = sys.stdin.read()
    state = load()
    pw = state.get("syspw", "oracle")
    m = re.match(r'connect sys/"([^"]*)"@(\S+)', text)
    if not m:
        out("DGM-17001: not connected (fake)")
        return
    if m.group(1) != pw:
        out("ORA-01017: invalid username/password; logon denied")
        return
    br = state.setdefault("broker", {"exists": False, "members": [], "polls": 0, "protection": "MaxPerformance"})
    for line in text.splitlines()[1:]:
        low = line.strip().rstrip(";").lower()
        if not low or low == "exit":
            continue
        if low == "show configuration":
            if not br["exists"]:
                out("ORA-16532: Oracle Data Guard broker configuration does not exist")
                continue
            hdr = "Members:" if _ver(state) >= (12, 2) else "Databases:"
            out("Configuration - %s\n\n  Protection Mode: %s\n  %s" % (br["name"], br["protection"], hdr))
            for i, (n, r) in enumerate(br["members"]):
                out("  %s%s - %s" % ("" if i == 0 else "  ", n, r))
            out("\nFast-Start Failover:  Disabled\n\nConfiguration Status:")
            br["polls"] += 1
            if br.get("enabled") and br["polls"] >= 3:
                out("SUCCESS   (status updated 5 seconds ago)")
            else:
                out("WARNING   (status updated 5 seconds ago)")
        elif low.startswith("create configuration"):
            mm = re.match(r"create configuration '(\w+)' as primary database is '(\w+)' connect identifier is (\w+)", low)
            br.update({"exists": True, "name": mm.group(1), "members": [[mm.group(2), "Primary database"]], "polls": 0})
            out('Configuration "%s" created with primary database "%s"' % (mm.group(1), mm.group(2)))
        elif low.startswith("add database"):
            if "maintained" in low:
                out("%s\n^\nSyntax error before or at \"maintained\"" % line.strip())
                continue
            mm = re.match(r"add database '(\w+)' as connect identifier is (\w+)$", low)
            if not mm:
                out("DGM-16000: bad add database (fake)")
                continue
            if any(k.startswith("log_archive_dest_") and "service" in v.lower() for k, v in peer().get("params", {}).items()):
                out("Error: ORA-16698: member has a LOG_ARCHIVE_DEST_n parameter with SERVICE attribute set\n\nFailed.")
                continue
            br["members"].append([mm.group(1), "Physical standby database"])
            state["params"]["log_archive_dest_2"] = "service=%s async valid_for=(online_logfile,primary_role) db_unique_name=%s" % (mm.group(2), mm.group(1))
            state["peer_unique"] = mm.group(1)
            out('Database "%s" added' % mm.group(1))
        elif low in ("enable configuration",) or low.startswith("enable database"):
            br["enabled"] = True
            out("Enabled.")
        elif low.startswith("edit database"):
            mm = re.match(r"edit database '(\w+)' set property logxptmode='(\w+)'", low)
            if mm:
                br.setdefault("xpt", {})[mm.group(1)] = mm.group(2)
            mm = re.match(r"edit database '(\w+)' set state='apply-(on|off)'", low)
            if mm:
                br["apply"] = mm.group(2)
            out("Property \"logxptmode\" updated")
        elif low.startswith("show database") and "logxptmode" in low:
            mm = re.match(r"show database '(\w+)' 'logxptmode'", low)
            out("  LogXptMode = '%s'" % br.get("xpt", {}).get(mm.group(1), "async"))
        elif low.startswith("remove database"):
            mm = re.match(r"remove database '(\w+)'( preserve destinations)?", low)
            br["members"] = [m for m in br["members"] if m[0].lower() != mm.group(1)]
            if not mm.group(2):
                state["params"].pop("log_archive_dest_2", None)
            out('Removed database "%s" from the configuration' % mm.group(1))
        elif low.startswith("edit configuration set protection mode"):
            want = {"maxperformance": "MaxPerformance", "maxavailability": "MaxAvailability",
                    "maxprotection": "MaxProtection"}[low.split(" as ")[1]]
            cur = br["protection"]
            sname = [m[0] for m in br["members"][1:]]
            x = br.get("xpt", {}).get(sname[0] if sname else "", "async")
            nsrl = sum(v[0] for v in peer().get("srl", {}).values())
            if want == "MaxProtection" and cur == "MaxPerformance":
                out("Error: ORA-16627: fake: MaxPerformance cannot go directly to MaxProtection")
            elif want == "MaxProtection" and x != "sync":
                out("Error: ORA-16627: fake: no standby supports MaxProtection (LogXptMode must be SYNC)")
            elif want == "MaxAvailability" and x not in ("sync", "fastsync"):
                out("Error: ORA-16627: fake: no standby supports MaxAvailability (LogXptMode must be SYNC or FASTSYNC)")
            elif want != "MaxPerformance" and nsrl == 0:
                out("Error: ORA-16627: fake: standby has no standby redo logs")
            else:
                br["protection"] = want
                state["db"]["protection"] = {"MaxPerformance": "MAXIMUM PERFORMANCE", "MaxAvailability": "MAXIMUM AVAILABILITY",
                                             "MaxProtection": "MAXIMUM PROTECTION"}[want]
                out("Succeeded.")
        elif low.startswith("switchover to"):
            n = re.search(r"'(\w+)'", low).group(1)
            out("Performing switchover NOW, please wait...\nSwitchover succeeded, new primary is \"%s\"" % n)
        elif low.startswith("failover to"):
            n = re.search(r"'(\w+)'", low).group(1)
            out("Failover succeeded, new primary is \"%s\"" % n)
        elif low.startswith("reinstate database"):
            n = re.search(r"'(\w+)'", line).group(1)          # the text of the real DGMGRL (Data Guard Broker guide)
            out("Reinstating database \"%s\", please wait...\nReinstatement of database \"%s\" succeeded" % (n, n))
        elif low.startswith("show database"):
            out("Database - stby\n\n  Role:               PHYSICAL STANDBY\n  Intended State:     APPLY-ON\n  Transport Lag:      0 seconds\n  Apply Lag:          0 seconds\n\nDatabase Status:\nSUCCESS")
        elif low.startswith("validate database"):
            out("  Database Role:     Physical standby database\n  Ready for Switchover:  Yes")
        else:
            out("DGM-16000: fake dgmgrl does not know: %s" % low)
    save(state)


# ------------------------------------------------------------------------------ the rest
def orapwd():
    kv = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
    if "file" not in kv or "password" not in kv:
        out("OPW-00005: missing arguments")
        sys.exit(1)
    if not any(c.isdigit() for c in kv["password"]):
        out("OPW-00029: Password complexity failed for SYS user : Password must contain at least 1 digit.")
        sys.exit(1)
    os.makedirs(os.path.dirname(kv["file"]), exist_ok=True)
    open(kv["file"], "w").write("pw")


def main():
    tool = os.path.basename(sys.argv[1])
    sys.argv = [sys.argv[0]] + sys.argv[2:]
    if tool == "sqlplus":
        if "-V" in sys.argv:
            out("SQL*Plus: Release 19.0.0.0.0 - Production\nVersion %s" % load().get("sqlplus_version", "19.3.0.0.0"))
            return
        sqlplus()
    elif tool == "rman":
        rman()
    elif tool == "dgmgrl":
        dgmgrl()
    elif tool == "orapwd":
        orapwd()
    elif tool == "lsnrctl":
        s = load()
        if s.get("lsnr_down") and sys.argv[1] == "start":
            s["lsnr_down"] = False
            save(s)
        if s.get("lsnr_down"):
            out("TNS-12541: TNS:no listener\n TNS-12560: TNS:protocol adapter error")
        else:
            out("The command completed successfully")
    elif tool == "tnsping":
        out("Used TNSNAMES adapter to resolve the alias\nAttempting to contact (...)\nOK (10 msec)")
    elif tool == "asmcmd":
        out("State    Type    Rebal  Sector  Logical_Sector  Block       AU  Total_MB  Free_MB  Req_mir_free_MB  Usable_file_MB  Offline_disks  Voting_files  Name")
        out("MOUNTED  EXTERN  N         512             512   4096  1048576   1000000   900000                0          900000              0             N  DATA/")
        out("MOUNTED  EXTERN  N         512             512   4096  1048576    500000   400000                0          400000              0             N  FRA/")
    elif tool == "opatch":
        out("12345678;Database Release Update 19.16\n23456789;OJVM")
    else:
        out("fake: unknown tool " + tool)
        sys.exit(2)


if __name__ == "__main__":
    main()
