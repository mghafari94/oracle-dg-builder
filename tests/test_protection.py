"""Protection mode changes: pure planning rules and runs against the fake tools."""
import json
import os

import pytest

from dgb import protection
from dgb.models import HostCfg, Profile
from dgb.protection import ProtState, make_plan, apply_mode, read_state, plan_text
from dgb.workflow import Ctx, StageError, run_stage
from conftest import state_of


def prof():
    return Profile(primary=HostCfg(label="Primary", db_unique_name="prim"), standby=HostCfg(label="Standby", db_unique_name="stby"))


def st(mode="MaxPerformance", xs="async", xp="async", srl_s=3, srl_p=3, cfg="SUCCESS", ver=(19, 0)):
    return ProtState(cfg_status=cfg, members=[("prim", "Primary database"), ("stby", "Physical standby database")],
                     broker_mode=mode, db_mode=mode, xpt_standby=xs, xpt_primary=xp, srl_standby=srl_s,
                     srl_primary=srl_p, ver=ver)


def cmds(plan):
    return [c for s in plan.steps for c in s.commands]


def test_noop_when_same_mode():
    assert make_plan(prof(), st("MaxAvailability", "sync", "sync"), "MaxAvailability").noop


def test_perf_to_avail_sets_sync_on_both_databases_then_mode():
    p = make_plan(prof(), st(), "MaxAvailability")
    assert not p.problems
    assert cmds(p) == ["edit database 'stby' set property LogXptMode='SYNC';",
                       "edit database 'prim' set property LogXptMode='SYNC';",
                       "edit configuration set protection mode as MaxAvailability;"]


def test_avail_keeps_existing_fastsync_and_accepts_explicit_choice():
    p = make_plan(prof(), st("MaxPerformance", "fastsync", "fastsync"), "MaxAvailability")
    assert cmds(p) == ["edit configuration set protection mode as MaxAvailability;"]
    p = make_plan(prof(), st(), "MaxAvailability", xpt="FASTSYNC")
    assert "LogXptMode='FASTSYNC'" in cmds(p)[0]
    p = make_plan(prof(), st(ver=(11, 2)), "MaxAvailability", xpt="FASTSYNC")
    assert any("12.1" in x for x in p.problems)


def test_perf_to_protection_goes_through_availability():
    p = make_plan(prof(), st(), "MaxProtection")
    c = cmds(p)
    assert c.index("edit configuration set protection mode as MaxAvailability;") < c.index("edit configuration set protection mode as MaxProtection;")
    assert p.steps[-1].wait_sync_before
    assert any("SHUTS DOWN" in w for w in p.warnings) and any("Only one standby" in w for w in p.warnings)


def test_avail_to_protection_requires_sync_not_fastsync():
    p = make_plan(prof(), st("MaxAvailability", "fastsync", "fastsync"), "MaxProtection")
    assert cmds(p)[0].endswith("LogXptMode='SYNC';")
    p = make_plan(prof(), st("MaxAvailability", "sync", "sync"), "MaxProtection", xpt="FASTSYNC")
    assert any("SYNC, not FASTSYNC" in x for x in p.problems)


def test_downgrade_to_performance_sets_mode_first_then_async():
    p = make_plan(prof(), st("MaxAvailability", "sync", "sync"), "MaxPerformance")
    assert cmds(p) == ["edit configuration set protection mode as MaxPerformance;",
                       "edit database 'stby' set property LogXptMode='ASYNC';",
                       "edit database 'prim' set property LogXptMode='ASYNC';"]
    # protection -> availability keeps SYNC and only changes the mode
    p = make_plan(prof(), st("MaxProtection", "sync", "sync"), "MaxAvailability")
    assert cmds(p) == ["edit configuration set protection mode as MaxAvailability;"]


def test_problems_block_the_plan():
    assert any("no standby redo logs" in x for x in make_plan(prof(), st(srl_s=0), "MaxAvailability").problems)
    assert any("not SUCCESS" in x for x in make_plan(prof(), st(cfg="WARNING"), "MaxAvailability").problems)
    s = st()
    s.members = [("prim", "Primary database")]
    assert any("not a member" in x for x in make_plan(prof(), s, "MaxAvailability").problems)
    s = st()
    s.errors = ["could not read V$DATABASE on the primary"]
    assert make_plan(prof(), s, "MaxAvailability").problems
    # no SRL needed to go down to MaxPerformance
    assert not make_plan(prof(), st("MaxAvailability", "sync", "sync", srl_s=0), "MaxPerformance").problems
    assert any("primary has no standby redo logs" in w for w in make_plan(prof(), st(srl_p=0), "MaxAvailability").warnings)


def test_plan_text_lists_steps_and_warnings():
    pf = prof()
    t = plan_text(pf, make_plan(pf, st(), "MaxProtection"))
    assert "step 1" in t and "WARNING" in t and "synchronized" in t


# ------------------------------------------------------------------ against the fake tools
@pytest.fixture
def built(env):
    ctx = Ctx(prof=env["prof"], ora=env["ora"], tr=env["tr"], secret=env["pw"], log=env["logs"].append,
              confirm=lambda t, m: True, sleep=lambda s: None)
    for sid in ("primary", "network", "standby", "duplicate", "post", "broker", "verify"):
        run_stage(ctx, sid)
    env["ctx"] = ctx
    return env


def run(env, target, **kw):
    return apply_mode(env["ora"], env["prof"], env["pw"], target, env["logs"].append, sleep=lambda s: None, **kw)


def test_read_state_after_build(built):
    s = read_state(built["ora"], built["prof"], built["pw"])
    assert s.cfg_status == "SUCCESS" and s.mode == "MaxPerformance" and s.srl_standby > 0 and s.xpt_standby == "async"
    assert s.ver == (19, 0) and s.db_mode == "MaxPerformance"


def test_perf_to_protection_in_one_go_and_back(built):
    after = run(built, "MaxProtection")
    assert after.mode == "MaxProtection" and after.xpt_standby == "sync"
    assert state_of(built["prim"])["db"]["protection"] == "MAXIMUM PROTECTION"
    assert built["prof"].transport == "SYNC"
    run(built, "MaxAvailability")
    assert read_state(built["ora"], built["prof"], built["pw"]).mode == "MaxAvailability"
    assert built["prof"].protection == "MaxAvailability"
    run(built, "MaxPerformance")
    s = read_state(built["ora"], built["prof"], built["pw"])
    assert s.mode == "MaxPerformance" and s.xpt_standby == "async" and s.xpt_primary == "async"
    assert built["prof"].transport == "ASYNC" and built["prof"].protection == "MaxPerformance"


def test_noop_second_call(built):
    run(built, "MaxAvailability")
    built["logs"].clear()
    run(built, "MaxAvailability")
    assert any("nothing to do" in l for l in built["logs"])


def test_protection_refused_when_not_synchronized(built):
    p = os.path.join(built["prim"], "fake_state.json")
    s = json.load(open(p))
    s["sync_ok"] = False
    json.dump(s, open(p, "w"))
    with pytest.raises(StageError, match="not synchronized"):
        run(built, "MaxProtection")
    # it stopped after MaxAvailability, which is a valid state
    assert read_state(built["ora"], built["prof"], built["pw"]).mode == "MaxAvailability"


def test_refused_without_standby_redo_logs(built):
    p = os.path.join(built["stby"], "fake_state.json")
    s = json.load(open(p))
    s["srl"] = {}
    json.dump(s, open(p, "w"))
    with pytest.raises(StageError, match="no standby redo logs"):
        run(built, "MaxAvailability")
    assert read_state(built["ora"], built["prof"], built["pw"]).mode == "MaxPerformance"


def test_wrong_password(built):
    with pytest.raises(StageError, match="login"):
        apply_mode(built["ora"], built["prof"], "wrong", "MaxAvailability", lambda s: None, sleep=lambda s: None)


def test_secret_never_in_scripts(built):
    run(built, "MaxProtection")
    assert all(built["pw"] not in sc for sc in built["tr"].scripts)


def test_broker_stage_does_not_downgrade_existing_mode(built):
    run(built, "MaxProtection")
    built["prof"].protection = "MaxAvailability"
    built["prof"].transport = "SYNC"
    built["logs"].clear()
    run_stage(built["ctx"], "broker")
    assert read_state(built["ora"], built["prof"], built["pw"]).mode == "MaxProtection"
    assert any("not changing it" in l for l in built["logs"])
