"""End-to-end run of all stages against fake Oracle tools (local bash, no SSH)."""
import json
import os

import pytest

from dgb import facts as factsmod
from dgb import monitor, prechecks, workflow
from dgb.workflow import Ctx, StageError, run_stage, preview_stage
from conftest import state_of


def mkctx(env, **kw):
    c = Ctx(prof=env["prof"], ora=env["ora"], tr=env["tr"], secret=env["pw"], log=env["logs"].append,
            confirm=lambda t, m: False, sleep=lambda s: None)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_gather_facts(env):
    f = factsmod.gather(env["ora"], env["prof"].primary)
    assert f.ver == (19, 0) and f.enterprise and f.cdb and f.asm_primary
    assert f.db_name == "PRIM" and f.log_mode == "ARCHIVELOG"
    assert f.df_count == 2 and f.df_max == 100 * 1024 ** 3
    assert f.redo == {1: (3, 200 * 1024 ** 2, 3)}
    assert f.df_dgs == ["+DATA"]
    assert f.p("remote_login_passwordfile") == "EXCLUSIVE"
    assert f.daily_archive_bytes() == 10 * 1024 ** 3


def levels(rep):
    return {c.title: c.level for c in rep.checks}


def test_prechecks_happy_path(env):
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    fails = [c for c in rep.checks if c.level == "FAIL"]
    assert not fails, [(c.title, c.detail) for c in fails]
    assert any("SYS password accepted" in c.title for c in rep.checks)
    assert rep.suggestions["fra_size"] == "40G"
    assert rep.suggestions["section_size"] == "32G"      # 100G file / (2 channels * 2) = 25G -> next size 32G
    assert rep.suggestions["data_dest"] == "+DATA"


def test_prechecks_failures(env):
    s = state_of(env["prim"])
    s["db"]["log_mode"] = "NOARCHIVELOG"
    s["banner"] = "Oracle Database 19c Standard Edition 2 Release 19.0.0.0.0"
    s["params"]["spfile"] = ""
    json.dump(s, open(os.path.join(env["prim"], "fake_state.json"), "w"))
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    t = " | ".join(c.title for c in rep.checks if c.level == "FAIL")
    assert "NOARCHIVELOG" in t and "not Enterprise" in t and "SPFILE" in t
    assert rep.blocked


def test_prechecks_wrong_password_and_running_standby(env):
    s = state_of(env["stby"])
    s["instance"]["status"] = "OPEN"
    json.dump(s, open(os.path.join(env["stby"], "fake_state.json"), "w"))
    # standby "pmon" needs a process; emulate by profile sid matching a running fake process is not possible here,
    # so only the password path is asserted
    rep = prechecks.run_prechecks(env["ora"], env["prof"], "Wrong_pw9")
    assert any(c.level == "FAIL" and "Cannot log in as SYS" in c.title for c in rep.checks)


def test_prechecks_invalid_profile_stops_early(env):
    env["prof"].primary.oracle_sid = "bad sid"
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert rep.blocked and rep.facts is None


def test_prechecks_tde_local_autologin_blocks(env):
    s = state_of(env["prim"])
    s["tde"] = [["FILE", "/tmp/wallet/tde/", "OPEN", "LOCAL_AUTOLOGIN", "1"]]
    s["tde_ts"] = 2
    json.dump(s, open(os.path.join(env["prim"], "fake_state.json"), "w"))
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert any(c.level == "FAIL" and "LOCAL auto-login" in c.title for c in rep.checks)
    env["prof"].tde_mode = "manual"
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert not any("LOCAL auto-login" in c.title for c in rep.checks)


def test_previews_need_no_secret_and_touch_nothing(env):
    ctx = mkctx(env, secret="")
    before = state_of(env["prim"])
    for st in workflow.STAGES:
        text = preview_stage(ctx, st.id)
        assert text.strip()
    assert state_of(env["prim"])["db"]["force_logging"] == before["db"]["force_logging"]
    dup = preview_stage(ctx, "duplicate")
    assert "connect target sys/<password>@PRIM" in dup and "duplicate target database for standby" in dup


def test_full_build_asm_to_asm(env):
    ctx = mkctx(env)
    prof = env["prof"]
    # 1 primary
    r = run_stage(ctx, "primary")
    p = state_of(env["prim"])
    assert p["db"]["force_logging"] == "YES"
    assert p["params"]["standby_file_management"] == "AUTO"
    assert p["params"]["log_archive_config"] == "DG_CONFIG=(prim,stby)"
    assert p["params"]["dg_broker_start"] == "TRUE"
    assert p["params"]["dg_broker_config_file1"] == "+DATA/PRIM/dr1prim.dat"
    assert p["srl"]["1"] == [4, 200 * 1024 ** 2]
    # idempotent
    assert "already prepared" in run_stage(ctx, "primary")
    # 2 network
    run_stage(ctx, "network")
    for home in (env["prim"], env["stby"]):
        tns = open(os.path.join(home, "network/admin/tnsnames.ora")).read()
        assert "PRIM =" in tns and "STBY =" in tns and "(SERVICE_NAME = stby)" in tns
        assert os.path.exists(os.path.join(home, "network/admin/tnsnames.ora.dgb.bak.%s" % "x")) is False
    lst = open(os.path.join(env["stby"], "network/admin/listener.ora")).read()
    assert "(GLOBAL_DBNAME = stby)" in lst and "(GLOBAL_DBNAME = stby_DGMGRL)" in lst and "(SID_NAME = STBY)" in lst
    plst = open(os.path.join(env["prim"], "network/admin/listener.ora")).read()
    assert "(GLOBAL_DBNAME = prim_DGMGRL)" in plst
    run_stage(ctx, "network")   # idempotent
    assert open(os.path.join(env["stby"], "network/admin/listener.ora")).read().count("GLOBAL_DBNAME = stby)") == 1
    # 3 standby
    run_stage(ctx, "standby")
    assert os.path.exists(os.path.join(env["stby"], "dbs/orapwSTBY"))
    assert state_of(env["stby"])["instance"]["status"] == "STARTED"
    assert os.path.isdir(state_of(env["prim"])["params"]["audit_file_dest"])
    assert not os.path.exists("/tmp/dgb_init_STBY.ora")
    # 4 duplicate
    run_stage(ctx, "duplicate")
    s = state_of(env["stby"])
    assert s["db"]["role"] == "PHYSICAL STANDBY" and s["instance"]["status"] == "MOUNTED"
    assert s["params"]["db_unique_name"] == "stby"
    rman_text = open(os.path.join(env["stby"], "last_rman.txt")).read()
    assert "connect target sys/\"Sys_pw1\"@PRIM" in rman_text and "using backupset" in rman_text
    # 5 post
    run_stage(ctx, "post")
    s = state_of(env["stby"])
    assert s["srl"]["1"][0] == 4 and s["db"]["flashback"] == "YES" and s["params"]["dg_broker_start"] == "TRUE"
    # 6 broker
    run_stage(ctx, "broker")
    b = state_of(env["prim"])["broker"]
    assert b["exists"] and [m[0] for m in b["members"]] == ["prim", "stby"] and b["enabled"]
    # 7 verify
    msg = run_stage(ctx, "verify")
    assert "applying redo" in msg
    # monitor / role change
    snap = monitor.take_snapshot(env["ora"], prof, env["pw"])
    assert snap.cfg_status == "SUCCESS" and snap.primary["role"] == "PRIMARY" and snap.standby["role"] == "PHYSICAL STANDBY"
    assert not snap.errors, snap.errors
    monitor.switchover(env["ora"], prof, env["pw"], env["logs"].append)
    assert prof.primary.db_unique_name == "stby"
    # the SYS password never appears in any script and only travels as the first stdin line
    assert all(env["pw"] not in sc for sc in env["tr"].scripts)
    assert any(s_ == env["pw"] for s_ in env["tr"].secrets)
    assert not any(env["pw"] in l for l in env["logs"])


def test_duplicate_refuses_when_standby_not_nomount(env):
    with pytest.raises(StageError, match="NOMOUNT"):
        run_stage(mkctx(env), "duplicate")


def test_duplicate_failure_reports_rman_errors(env):
    ctx = mkctx(env)
    run_stage(ctx, "primary"); run_stage(ctx, "network"); run_stage(ctx, "standby")
    s = state_of(env["prim"]); s["syspw"] = "other"
    json.dump(s, open(os.path.join(env["prim"], "fake_state.json"), "w"))
    with pytest.raises(StageError, match="RMAN-00571|failed"):
        run_stage(ctx, "duplicate")


def _fake_pmon(sid):
    import subprocess
    return subprocess.Popen(["perl", "-e", '$0="ora_pmon_%s"; sleep 120' % sid])


def test_standby_refuses_running_instance_but_accepts_nomount(env):
    ctx = mkctx(env)
    run_stage(ctx, "primary"); run_stage(ctx, "network")
    s = state_of(env["stby"])
    s["instance"]["status"] = "OPEN"
    json.dump(s, open(os.path.join(env["stby"], "fake_state.json"), "w"))
    pm = _fake_pmon("STBY")
    try:
        import time; time.sleep(0.3)
        rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
        assert any(c.level == "FAIL" and "already running (OPEN)" in c.title for c in rep.checks)
        with pytest.raises(StageError, match="never stops a running database"):
            run_stage(ctx, "standby")
        s["instance"]["status"] = "STARTED"
        json.dump(s, open(os.path.join(env["stby"], "fake_state.json"), "w"))
        rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
        assert any(c.level == "INFO" and "already started" in c.title for c in rep.checks)
        run_stage(ctx, "standby")      # accepts NOMOUNT, does not restart
        assert state_of(env["stby"])["instance"]["status"] == "STARTED"
    finally:
        pm.kill(); pm.wait()


def test_manual_listener_requires_confirmation(env):
    env["prof"].standby.manage_listener = False
    ctx = mkctx(env)
    with pytest.raises(StageError, match="not confirmed"):
        run_stage(ctx, "network")
    ctx = mkctx(env, confirm=lambda t, m: True)
    run_stage(ctx, "network")


def test_secret_validation(env):
    ctx = mkctx(env, secret='bad"pw')
    with pytest.raises(StageError):
        run_stage(ctx, "standby")


def test_cancel(env):
    from dgb.transport import Cancelled
    env["tr"].cancel()
    with pytest.raises(Cancelled):
        env["ora"].sql(env["prof"].primary, "select 1 from dual;", check=False)


def test_all_generated_scripts_are_valid_bash(env, tmp_path):
    import subprocess
    ctx = mkctx(env)
    for sid in ("primary", "network", "standby", "duplicate", "post", "broker", "verify"):
        run_stage(ctx, sid)
    prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert len(env["tr"].scripts) > 40
    seen = set()
    for i, sc in enumerate(env["tr"].scripts):
        if sc in seen:
            continue
        seen.add(sc)
        f = tmp_path / ("s%d.sh" % i)
        f.write_text(sc)
        r = subprocess.run(["bash", "-n", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, (r.stderr, sc[:400])
        # shellcheck, when installed: errors only (warnings are expected for generated heredoc scripts)
        import shutil
        if shutil.which("shellcheck"):
            r = subprocess.run(["shellcheck", "-S", "error", "-s", "bash", str(f)], capture_output=True, text=True)
            assert r.returncode == 0, (r.stdout, sc[:400])


def test_standby_prep_copies_primary_password_file_when_orapwd_complexity_fails(env):
    """26ai orapwd rejects SYS passwords without a digit; the primary's password file is copied instead."""
    import os
    p = env["prof"]
    pw_src = os.path.join(p.primary.oracle_home, "dbs", "orapw" + p.primary.oracle_sid)
    os.makedirs(os.path.dirname(pw_src), exist_ok=True)
    open(pw_src, "wb").write(b"PRIMARY-PWFILE")
    for home in (env["prim"], env["stby"]):
        st = state_of(home)
        st["syspw"] = "NoDigitPassword"
        json.dump(st, open(os.path.join(home, "fake_state.json"), "w"))
    ctx = mkctx(env)
    ctx.secret = "NoDigitPassword"
    for sid in ("primary", "network", "standby"):
        run_stage(ctx, sid)
    pw_dst = os.path.join(p.standby.oracle_home, "dbs", "orapw" + p.standby.oracle_sid)
    assert open(pw_dst, "rb").read() == b"PRIMARY-PWFILE"
    assert any("password file copied" in l for l in env["logs"])


def test_standby_prep_explains_orapwd_complexity_error_without_primary_file(env):
    ctx = mkctx(env)
    ctx.secret = "NoDigitPassword"
    for sid in ("primary", "network"):
        run_stage(ctx, sid)
    with pytest.raises(StageError, match="complexity"):
        run_stage(ctx, "standby")
