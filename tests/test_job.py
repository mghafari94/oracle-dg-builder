"""Detached RMAN job, source standby and planner, against the fake Oracle tools."""
import json
import os
import subprocess
import time

import pytest

from dgb import job as jobmod
from dgb import planner, prechecks, workflow
from dgb.models import Profile, validate
from dgb.transport import Cancelled, TransportError
from dgb.workflow import Ctx, StageError, run_stage
from conftest import RecordingTransport, state_of


@pytest.fixture(autouse=True)
def jobbase(tmp_path, monkeypatch):
    base = tmp_path / "jobs"
    monkeypatch.setenv("DGB_JOB_BASE", str(base))
    return base


def mkctx(env, **kw):
    c = Ctx(prof=env["prof"], ora=env["ora"], tr=env["tr"], secret=env["pw"], log=env["logs"].append,
            confirm=lambda t, m: False, sleep=lambda s: time.sleep(0.05))
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def prep(ctx):
    for s in ("primary", "network", "standby"):
        run_stage(ctx, s)


def set_state(home, **kv):
    s = state_of(home)
    s.update(kv)
    json.dump(s, open(os.path.join(home, "fake_state.json"), "w"))


def test_detached_duplicate_runs_and_keeps_secret_out_of_files(env, jobbase):
    ctx = mkctx(env)
    prep(ctx)
    assert run_stage(ctx, "duplicate") == "RMAN DUPLICATE finished"
    assert any("detached job" in l for l in env["logs"])
    d = jobbase / "dup_stby"
    assert (d / "rc").read_text().strip() == "0"
    assert not (d / "pw").exists()
    run_sh = (d / "run.sh").read_text()
    assert "connect target" in run_sh and "@PRIM" in run_sh and "@STBY" in run_sh
    # no secret anywhere on disk (job dir, logs) or in any uploaded script
    for p in d.rglob("*"):
        if p.is_file():
            assert env["pw"] not in p.read_text(errors="replace"), p
    assert all(env["pw"] not in s for s in env["tr"].scripts)
    assert state_of(env["stby"])["db"]["role"] == "PHYSICAL STANDBY"


def test_cancel_then_reattach_finishes_same_job(env, jobbase):
    ctx = mkctx(env)
    prep(ctx)
    set_state(env["prim"], rman_sleep=4)
    calls = {"n": 0}

    def sl(s):
        calls["n"] += 1
        if calls["n"] == 1:
            env["tr"].cancel()
        time.sleep(0.05)

    ctx.sleep = sl
    with pytest.raises(Cancelled):
        run_stage(ctx, "duplicate")
    assert any("keeps running" in l for l in env["logs"])
    pid = int((jobbase / "dup_stby" / "pid").read_text())
    os.kill(pid, 0)                                   # still alive after the "application" lost it
    env["tr"].reset_cancel()
    ctx2 = mkctx(env)
    assert run_stage(ctx2, "duplicate") == "RMAN DUPLICATE finished"
    assert any("re-attaching" in l for l in env["logs"])
    assert len(list(jobbase.glob("dup_stby/log.*"))) == 0      # no second job was started


def test_connection_loss_during_polling_is_retried(env, jobbase):
    class Flaky(RecordingTransport):
        n = 0

        def run(self, h, script, secret=None, timeout=900, on_line=None):
            if "emit state running" in script:
                Flaky.n += 1
                if 3 <= Flaky.n <= 5:
                    raise TransportError("simulated network drop")
            return super().run(h, script, secret, timeout, on_line)

    env["tr"].__class__ = Flaky
    ctx = mkctx(env)
    prep(ctx)
    set_state(env["prim"], rman_sleep=2)
    assert run_stage(ctx, "duplicate") == "RMAN DUPLICATE finished"
    assert any("connection to localhost lost" in l for l in env["logs"])
    assert any("restored" in l for l in env["logs"])


def test_failed_job_reports_errors_and_can_be_started_again(env, jobbase):
    ctx = mkctx(env)
    prep(ctx)
    set_state(env["prim"], syspw="other")
    with pytest.raises(StageError, match="RMAN-00571"):
        run_stage(ctx, "duplicate")
    assert (jobbase / "dup_stby" / "rc").read_text().strip() != "0"
    set_state(env["prim"], syspw=env["pw"])
    # standby instance is still NOMOUNT (fake) -> a new run starts a fresh job and keeps the old log
    assert run_stage(ctx, "duplicate") == "RMAN DUPLICATE finished"
    assert len(list((jobbase / "dup_stby").glob("log.*"))) == 1


def test_killed_job_is_reported_dead(env, jobbase):
    ctx = mkctx(env)
    prep(ctx)
    set_state(env["prim"], rman_sleep=6)

    def sl(s):
        pidf = jobbase / "dup_stby" / "pid"
        if pidf.exists():
            pg = subprocess.run(["ps", "-o", "pgid=", "-p", pidf.read_text().strip()], capture_output=True, text=True).stdout.strip()
            if pg:
                subprocess.run(["kill", "-9", "--", "-" + pg])
        time.sleep(0.05)

    ctx.sleep = sl
    with pytest.raises(StageError, match="disappeared"):
        run_stage(ctx, "duplicate")


def test_abort_stops_the_job(env, jobbase):
    ctx = mkctx(env)
    prep(ctx)
    set_state(env["prim"], rman_sleep=30)
    calls = {"n": 0}

    def sl(s):
        calls["n"] += 1
        if calls["n"] == 1:
            env["tr"].cancel()

    ctx.sleep = sl
    with pytest.raises(Cancelled):
        run_stage(ctx, "duplicate")
    env["tr"].reset_cancel()
    assert jobmod.abort(env["ora"], env["prof"].primary, "dup_stby") is True
    time.sleep(0.5)
    st = jobmod.poll(env["ora"], env["prof"].primary, "dup_stby", 0)
    assert st.state == "dead"
    assert subprocess.run(["pgrep", "-f", "dup_stby/run.sh"], capture_output=True).returncode != 0


def test_job_scripts_are_valid_bash():
    import shutil
    if not shutil.which("bash"):
        pytest.skip("bash is required for generated script syntax checks")
    run_sh = jobmod.run_script_text(Profile().primary, "dup_x", "PRIM", "STBY", "run {\n}\n")
    scripts = [jobmod.launch_script("dup_x", run_sh, True), jobmod.status_script("dup_x", -1), jobmod.abort_script("dup_x")]
    for s in scripts:
        r = subprocess.run(["bash", "-n"], input=s, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    with pytest.raises(jobmod.JobError):
        jobmod.status_script("bad name; rm", 0)


# ----------------------------------------------------------------------------- source standby
def test_source_standby_profile_validation(env_src):
    p = env_src["prof"]
    assert validate(p) == []
    p.source.db_unique_name = "prim"
    assert any("must differ" in e for e in validate(p))
    p.source.db_unique_name = "srcdb"
    p.source_kind = "x"
    assert any(("Source kind" in e) or ("Unknown source_kind" in e) for e in validate(p))
    p.source_kind = "standby"
    q = Profile.from_json(p.to_json())
    assert q.source.db_unique_name == "srcdb" and q.use_source and q.dup_alias == "SRCDB"


def test_source_standby_prechecks_ok_with_warning(env_src):
    rep = prechecks.run_prechecks(env_src["ora"], env_src["prof"], env_src["pw"])
    fails = [(c.title, c.detail) for c in rep.checks if c.level == "FAIL"]
    assert not fails, fails
    titles = " | ".join(c.title for c in rep.checks)
    assert "Source is a physical standby" in titles
    assert "not confirmed by the Oracle documentation" in titles
    assert "SYS password accepted through the source listener" in titles


def test_source_standby_prechecks_catch_wrong_role_and_dbid(env_src):
    set_state(env_src["src"], db={**state_of(env_src["src"])["db"], "role": "PRIMARY", "dbid": "999"})
    rep = prechecks.run_prechecks(env_src["ora"], env_src["prof"], env_src["pw"])
    t = " | ".join(c.title for c in rep.checks if c.level == "FAIL")
    assert "expected PHYSICAL STANDBY" in t and "DBID" in t


def test_source_standby_build_runs_rman_on_the_source(env_src, jobbase):
    ctx = mkctx(env_src)
    prep(ctx)
    tns = open(os.path.join(env_src["src"], "network/admin/tnsnames.ora")).read()
    assert "SRCDB" in tns and "PRIM" in tns and "STBY" in tns
    assert "SRCDB" in open(os.path.join(env_src["stby"], "network/admin/tnsnames.ora")).read()
    assert run_stage(ctx, "duplicate") == "RMAN DUPLICATE finished"
    run_sh = (jobbase / "dup_stby" / "run.sh").read_text()
    assert "@SRCDB" in run_sh and "ORACLE_HOME=" + env_src["src"] in run_sh
    assert "@PRIM" not in run_sh.split("connect target")[1].split("\\n")[0]
    preview = workflow.preview_stage(ctx, "duplicate")
    assert "connect target sys/<password>@SRCDB" in preview


# ----------------------------------------------------------------------------- planner
def test_planner_estimates_and_warnings():
    TiB = 1024 ** 4
    items = planner.plan(100 * TiB, 4 * TiB, 2 * TiB, 500, 8 * TiB, False, 8, "")
    t = " | ".join(i.title for i in items)
    assert "Estimated copy time: 2d" in t
    assert any(i.level == "WARN" and "longer than a day" in i.title for i in items)
    assert any("more than half" in i.title for i in items)
    assert any("standby as the source" in i.title for i in items)
    assert any("no section size" in i.title for i in items)
    assert any("restartable" in i.title for i in planner.plan(100 * TiB, 1, 1, 100, 0, True, 4, "32G"))
    unk = planner.plan(1 * TiB, 1, 1, 0, 0, True, 4, "32G")
    assert any("Throughput not entered" in i.title for i in unk)


def test_planner_in_prechecks(env):
    env["prof"].net_mbps = 100
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert any(c.title.startswith("Plan: Estimated copy time") for c in rep.checks)
