"""Detached remote jobs: a long RMAN run that survives SSH loss and application restarts.

The job runs on the server under ``setsid nohup`` so it is not tied to the SSH channel.
Its directory is ``$DGB_JOB_BASE`` (default ``$HOME/dgb_jobs``) ``/<name>/`` with the files:

    run.sh   the job script (contains NO secret)
    pw       a mkfifo (mode 600); the launcher writes the SYS password into it, run.sh reads it
             once into an unexported shell variable and removes the fifo
    pid      PID of run.sh
    log      RMAN output
    rc       exit code of RMAN; written last, atomically (rename)
    plan     one line "<step> <bytes>" per step, for the progress display

The password therefore never appears in argv, in the environment of any process, or in a file.
The application only polls the job directory; a lost connection or a closed application does
not stop RMAN, and running the stage again re-attaches to the running job.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from . import util
from .models import HostCfg
from .remote import Ora, env_header
from .transport import Cancelled, TransportError

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}\Z")
BASE_EXPR = '${DGB_JOB_BASE:-$HOME/dgb_jobs}'


class JobError(Exception):
    pass


@dataclass
class JobState:
    state: str = "none"          # none | running | done | dead
    rc: Optional[int] = None
    finished_marker: bool = False
    steps: List[str] = field(default_factory=list)      # ids of finished steps (state/*.done)
    lines: List[str] = field(default_factory=list)      # new complete log lines
    plan: List[Tuple[str, int]] = field(default_factory=list)      # (step id, bytes to copy); empty for old jobs
    age: int = 0                 # seconds since the current step started
    recovering: bool = False     # DUPLICATE has copied the files and applies archived redo
    start: int = 0               # first line number of `lines` (0-based)
    total: int = 0


def _check_name(name: str) -> str:
    if not NAME_RE.match(name or ""):
        raise JobError("invalid job name %r" % name)
    return name


def _alive_fn(name: str) -> str:
    # true when pid file names a live process that really is this job's run.sh (guards against PID reuse)
    return ('JOB="%s/%s"\n'
            'alive() { [ -s "$JOB/pid" ] || return 1; p=$(cat "$JOB/pid" 2>/dev/null); [ -n "$p" ] || return 1; '
            'kill -0 "$p" 2>/dev/null || return 1; '
            'tr "\\0" " " < "/proc/$p/cmdline" 2>/dev/null | grep -qF "$JOB/run.sh" ; }\n') % (BASE_EXPR, name)


def run_script_text(h: HostCfg, name: str, target_alias: str, aux_alias: str, rman_block: str) -> str:
    """The content of run.sh. Contains no secret."""
    _check_name(name)
    if not (util.DBUNIQ_RE.match(target_alias) and util.DBUNIQ_RE.match(aux_alias)):
        raise JobError("invalid alias")
    return (env_header(h)
            + 'JOB="%s/%s"\n' % (BASE_EXPR, name)
            + 'echo $$ > "$JOB/pid"\n'
            + 'exec 3< "$JOB/pw" || { echo 1 > "$JOB/rc"; exit 1; }\n'
            + 'IFS= read -r DGB_PW <&3 || DGB_PW=""\n'
            + 'exec 3<&-\n'
            + 'rm -f "$JOB/pw"\n'
            + ("{ printf 'connect target sys/\"%%s\"@%s\\n' \"$DGB_PW\"; "
               "printf 'connect auxiliary sys/\"%%s\"@%s\\n' \"$DGB_PW\"; "
               "cat <<'DGBRMAN'\n%s\nexit;\nDGBRMAN\n} | rman >> \"$JOB/log\" 2>&1\n") % (target_alias, aux_alias, rman_block)
            + 'rc=${PIPESTATUS[1]}\n'
            + 'echo "$rc" > "$JOB/rc.tmp" && mv "$JOB/rc.tmp" "$JOB/rc"\n')


def launch_script(name: str, run_sh: str, fresh: bool, reset: bool = False,
                  plan: Sequence[Tuple[str, int]] = ()) -> str:
    """Body for Ora.script(..., secret=...). Starts the job, or reports the one that already exists."""
    _check_name(name)
    return (
        _alive_fn(name)
        + 'mkdir -p "$JOB" && chmod 700 "$JOB" || { emit launch fail "cannot create $JOB"; exit 0; }\n'
        + 'if alive; then emit launch running; exit 0; fi\n'
        + ('' if fresh else 'if [ -f "$JOB/rc" ]; then emit launch "done"; exit 0; fi\n')
        + 'if [ -f "$JOB/log" ]; then mv "$JOB/log" "$JOB/log.$(date +%s)"; fi\n'
        + ('rm -rf "$JOB/state"\n' if reset else '')
        + 'rm -f "$JOB/rc" "$JOB/rc.tmp" "$JOB/pid" "$JOB/pw" "$JOB/run.sh"\n'
        + "cat > \"$JOB/run.sh\" <<'DGBRUNSH'\n" + run_sh + "DGBRUNSH\n"
        + "cat > \"$JOB/plan\" <<'DGBPLAN'\n" + "".join("%s %d\n" % (s, n) for s, n in plan) + "DGBPLAN\n"
        + 'chmod 700 "$JOB/run.sh"; mkfifo -m 600 "$JOB/pw" || { emit launch fail "mkfifo failed"; exit 0; }\n'
        + ': > "$JOB/log"\n'
        + 'setsid nohup bash "$JOB/run.sh" </dev/null >/dev/null 2>&1 &\n'
        + 'if printf "%s\\n" "$DGB_PW" | timeout 30 bash -c \'cat > "$1"\' _ "$JOB/pw"; then emit launch started; '
          'else emit launch fail "job did not read the password within 30 s"; rm -f "$JOB/pw"; fi\n'
    )


def status_script(name: str, start: int) -> str:
    _check_name(name)
    return (
        _alive_fn(name)
        + 'if [ ! -d "$JOB" ] || { [ ! -f "$JOB/log" ] && [ ! -f "$JOB/rc" ] && ! alive; }; then emit state none; exit 0; fi\n'
        + 'if [ -f "$JOB/rc" ]; then emit state "done"; emit rc "$(cat "$JOB/rc")"\n'
          'elif alive; then emit state running\n'
          'else sleep 2; if [ -f "$JOB/rc" ]; then emit state "done"; emit rc "$(cat "$JOB/rc")"; else emit state dead; fi; fi\n'
        + 'if grep -qE "Finished Duplicate Db|DGB-JOB-COMPLETE" "$JOB/log" 2>/dev/null; then emit finished 1; fi\n'
        + 'emit steps "$(ls "$JOB/state" 2>/dev/null | sed -n "s/\\.done$//p" | sort | tr "\\n" ",")"\n'
        + 'emit plan "$(tr "\\n" "," < "$JOB/plan" 2>/dev/null)"\n'
        + 'last=$(ls -t "$JOB/run.sh" "$JOB"/state/*.done 2>/dev/null | head -1)\n'
        + '[ -n "$last" ] && emit age "$(( $(date +%s) - $(stat -c %Y "$last") ))"\n'
        + 'if grep -qE "^Starting recover at|starting media recovery" "$JOB/log" 2>/dev/null; then emit recovering 1; fi\n'
        + 'total=$(wc -l < "$JOB/log" 2>/dev/null || echo 0); total=${total//[[:space:]]/}\n'
        + 'start=%d\n' % start
        + 'if [ "$start" -lt 0 ]; then start=$(( total > 100 ? total - 100 : 0 )); fi\n'
        + 'emit total "$total"; emit start "$start"\n'
        + 'if [ "$total" -gt "$start" ]; then sed -n "$((start+1)),$((start+3000))p;$((start+3001))q" "$JOB/log" '
          '| head -n 3000 | head -n "$(( total - start ))" | sed "s/^/DGBL|/"; fi\n'
    )


def abort_script(name: str) -> str:
    _check_name(name)
    return (
        _alive_fn(name)
        + 'if alive; then p=$(cat "$JOB/pid"); pg=$(ps -o pgid= -p "$p" | tr -d " "); '
          'if [ -n "$pg" ] && [ "$pg" != "0" ] && [ "$pg" != "1" ]; then kill -TERM -- "-$pg"; sleep 3; kill -KILL -- "-$pg" 2>/dev/null; fi; '
          'rm -f "$JOB/pw"; emit abort killed; else emit abort notrunning; fi\n'
    )


def parse_state(o) -> JobState:
    st = JobState(state=o.val("state", "none"))
    rc = o.val("rc")
    st.rc = int(rc) if rc.strip().lstrip("-").isdigit() else None
    st.finished_marker = o.val("finished") == "1"
    st.steps = [x for x in o.val("steps").split(",") if x]
    for item in o.val("plan").split(","):
        step, _, size = item.partition(" ")
        if size.isdigit():
            st.plan.append((step, int(size)))
    age = o.val("age")
    st.age = int(age) if age.isdigit() else 0
    st.recovering = o.val("recovering") == "1"
    try:
        st.total = int(o.val("total", "0") or 0)
        st.start = int(o.val("start", "0") or 0)
    except ValueError:
        pass
    st.lines = [l[5:] for l in o.raw.splitlines() if l.startswith("DGBL|")]
    return st


def poll(ora: Ora, h: HostCfg, name: str, start: int) -> JobState:
    return parse_state(ora.script(h, status_script(name, start), timeout=90))


def launch(ora: Ora, h: HostCfg, name: str, run_sh: str, secret: str, fresh: bool, reset: bool = False,
           plan: Sequence[Tuple[str, int]] = ()) -> str:
    o = ora.script(h, launch_script(name, run_sh, fresh, reset, plan), secret=secret, timeout=120)
    r = o.first("launch") or []
    if not r:
        raise JobError("job launcher gave no answer: %s" % o.raw.strip()[-300:])
    if r[0] == "fail":
        raise JobError("cannot start the job: %s" % (r[1] if len(r) > 1 else "unknown"))
    return r[0]


def abort(ora: Ora, h: HostCfg, name: str) -> bool:
    o = ora.script(h, abort_script(name), timeout=60)
    return o.val("abort") == "killed"


def follow(ora: Ora, h: HostCfg, name: str, start: int, log: Callable[[str], None],
           sleep: Callable[[float], None], interval: float = 30.0, max_lost: float = 7200.0,
           on_state: Callable[[JobState], None] = lambda st: None) -> JobState:
    """Poll until the job is done. Survives connection loss for ``max_lost`` seconds of retries.

    Returns the final JobState (state done/dead). A user cancel does NOT stop the remote job.  ``on_state`` is called
    after every successful poll of a running job.
    """
    try:
        return _follow(ora, h, name, start, log, sleep, interval, max_lost, on_state)
    except Cancelled:
        log("Cancelled in the application. The RMAN job keeps running on %s - use 'Reconnect' or run this stage again "
            "to re-attach, or 'Abort build job' to stop it." % h.host)
        raise


def _follow(ora: Ora, h: HostCfg, name: str, start: int, log: Callable[[str], None], sleep: Callable[[float], None],
            interval: float, max_lost: float, on_state: Callable[[JobState], None]) -> JobState:
    pos = start
    lost = 0.0
    fails = 0
    wait_running = min(5.0, interval)      # look often at first: a small database is copied in a minute
    while True:
        try:
            st = poll(ora, h, name, pos)
        except TransportError as e:
            fails += 1
            wait = min(60.0, 5.0 * fails)
            lost += wait
            log("  connection to %s lost (%s); retrying in %ds - the RMAN job is not affected" % (
                h.host, str(e)[:120], int(wait)))
            if lost > max_lost:
                raise JobError("no connection to %s for %d minutes. The RMAN job may still be running on the server; "
                               "run this stage again to re-attach." % (h.host, int(lost // 60)))
            sleep(wait)
            continue
        if fails:
            log("  connection to %s restored" % h.host)
        fails = 0
        lost = 0.0
        for line in st.lines:
            log("  " + line)
        pos = st.start + len(st.lines)
        if st.state in ("done", "dead", "none"):
            if pos < st.total:      # drain the rest of the log
                continue
            return st
        on_state(st)
        sleep(wait_running)
        wait_running = min(interval, wait_running * 1.5)


# ----------------------------------------------------------------------------- multi-step jobs
STEP_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


@dataclass
class Step:
    """One resumable unit of a job. A step that finished is never run again on a resume."""
    id: str
    kind: str                    # rman | sql | bash
    text: str
    connect: str = ""            # rman: net service name for CONNECT TARGET (sql: connect through it; "" = local OS auth)
    aux: str = ""                # rman: net service name for CONNECT AUXILIARY
    bytes: int = 0               # data this step copies (progress display)
    tolerate: tuple = ()         # error codes that do not fail the step (all codes of the step must be listed)


def _step_text(st: Step) -> str:
    if not STEP_ID_RE.match(st.id):
        raise JobError("invalid step id %r" % st.id)
    if st.kind not in ("rman", "sql", "bash"):
        raise JobError("invalid step kind %r" % st.kind)
    for a in (st.connect, st.aux):
        if a and not util.DBUNIQ_RE.match(a):
            raise JobError("invalid alias %r" % a)
    o = ['if [ ! -f "$ST/%s.done" ]; then' % st.id,
         '  echo "DGB-STEP %s start" >> "$JOB/log"' % st.id]
    if st.tolerate:
        o.append('  L0=$(wc -l < "$JOB/log")')
    if st.kind == "rman":
        pre = ""
        if st.connect:
            pre += "printf 'connect target sys/\"%%s\"@%s\\n' \"$DGB_PW\"; " % st.connect
        else:
            pre += "echo 'connect target /'; "
        if st.aux:
            pre += "printf 'connect auxiliary sys/\"%%s\"@%s\\n' \"$DGB_PW\"; " % st.aux
        o.append("  { %scat <<'DGBRMAN'\n%s\nexit;\nDGBRMAN\n  } | rman >> \"$JOB/log\" 2>&1" % (pre, st.text.rstrip("\n")))
        o.append('  rc=${PIPESTATUS[1]}')
    elif st.kind == "sql":
        conn = ("printf 'connect sys/\"%%s\"@%s as sysdba\\n' \"$DGB_PW\"; " % st.connect) if st.connect \
            else "echo 'connect / as sysdba'; "
        o.append("  { %scat <<'DGBSQL'\nset define off pagesize 0 linesize 4000 trimspool on feedback off heading off verify off echo off\n"
                 "whenever sqlerror exit failure\n%s\nexit\nDGBSQL\n  } | sqlplus -s /nolog >> \"$JOB/log\" 2>&1" % (conn, st.text.strip()))
        o.append('  rc=${PIPESTATUS[1]}')
    else:
        o.append("  ( %s\n  ) >> \"$JOB/log\" 2>&1" % st.text.strip())
        o.append("  rc=$?")
    if st.tolerate:
        allowed = "|".join(re.escape(c) for c in st.tolerate)
        o.append('  if [ "$rc" != 0 ]; then bad=$(sed -n "$((L0+1)),\\$p" "$JOB/log" | grep -oE "(RMAN|ORA)-[0-9]{5}" | sort -u | grep -vE "^(%s)$" | head -1)' % allowed)
        o.append('    if [ -z "$bad" ] && sed -n "$((L0+1)),\\$p" "$JOB/log" | grep -qE "(RMAN|ORA)-[0-9]{5}"; then echo "DGB-STEP %s tolerated errors, continuing" >> "$JOB/log"; rc=0; fi; fi' % st.id)
    o.append('  if [ "$rc" != 0 ]; then echo "DGB-STEP %s FAILED rc=$rc" >> "$JOB/log"; echo "$rc" > "$JOB/rc.tmp" && mv "$JOB/rc.tmp" "$JOB/rc"; exit "$rc"; fi' % st.id)
    o.append('  : > "$ST/%s.done"; echo "DGB-STEP %s done" >> "$JOB/log"' % (st.id, st.id))
    o.append("fi")
    return "\n".join(o) + "\n"


def steps_script_text(h: HostCfg, name: str, steps: List["Step"]) -> str:
    """run.sh for a multi-step job. Contains no secret; the SYS password comes through the fifo."""
    _check_name(name)
    ids = [s.id for s in steps]
    if len(set(ids)) != len(ids):
        raise JobError("duplicate step ids")
    return (env_header(h)
            + 'JOB="%s/%s"\nST="$JOB/state"\nmkdir -p "$ST"\n' % (BASE_EXPR, name)
            + 'echo $$ > "$JOB/pid"\n'
            + 'exec 3< "$JOB/pw" || { echo 1 > "$JOB/rc"; exit 1; }\n'
            + 'IFS= read -r DGB_PW <&3 || DGB_PW=""\nexec 3<&-\nrm -f "$JOB/pw"\n'
            + "".join(_step_text(s) for s in steps)
            + 'echo "DGB-JOB-COMPLETE" >> "$JOB/log"\n'
            + 'echo 0 > "$JOB/rc.tmp" && mv "$JOB/rc.tmp" "$JOB/rc"\n')
