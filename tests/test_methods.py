"""RESTORE FROM SERVICE (19c+) and the backup + incremental method, against the fake Oracle tools."""
import json
import os
import subprocess

import pytest

from dgb import job as jobmod
from dgb import methods, prechecks, workflow
from dgb.models import validate
from dgb.workflow import Ctx, StageError, run_stage
from conftest import state_of


def mkctx(env, confirm=False, **kw):
    c = Ctx(prof=env["prof"], ora=env["ora"], tr=env["tr"], secret=env["pw"], log=env["logs"].append,
            confirm=lambda t, m: confirm, sleep=lambda s: __import__("time").sleep(0.05))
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


FILES = [methods.DataFile(1, "+DATA/PRIM/DATAFILE/system.256", 2 << 30),
         methods.DataFile(2, "+DATA/PRIM/DATAFILE/users.257", 100 << 30),
         methods.DataFile(3, "+DATA/PRIM/DATAFILE/x.258", 5 << 30)]


# ----------------------------------------------------------------------------- pure
def test_batches_biggest_first():
    assert methods.batches(FILES, 2) == [[2, 3], [1]]
    assert methods.batches(FILES, 1) == [[2], [3], [1]]


def test_restore_service_steps_text(env):
    p = env["prof"]
    p.restore_batch = 2
    steps = methods.restore_service_steps(p, FILES)
    assert [s.id for s in steps] == ["cf", "b001", "b002", "redo"]
    assert "restore standby controlfile from service 'PRIM';\nalter database mount;" in steps[0].text
    b1 = steps[1].text
    assert "set newname for datafile 2 to new;" in b1 and "restore datafile 2,3 from service 'PRIM' section size 16G;" in b1
    assert b1.index("restore datafile") < b1.index("switch datafile 2") < b1.index("switch datafile 3")
    assert b1.count("allocate channel") == p.channels
    p.dup_method = "compressed"
    assert "using compressed backupset;" in methods.restore_service_steps(p, FILES)[1].text
    assert all(s.connect == "STBY" for s in steps[:3])


def test_convert_layout_restores_to_controlfile_names_and_checks_them(env):
    p = env["prof"]
    p.layout = "convert"
    p.convert_db = [["/u01/oradata/PRIM", "/u02/oradata/STBY"]]
    files = [methods.DataFile(1, "/u01/oradata/PRIM/system01.dbf", 1 << 30)]
    steps = methods.restore_service_steps(p, files)
    assert [s.id for s in steps] == ["cf", "chk", "b001", "redo"]
    assert "set newname" not in steps[2].text and "switch" not in steps[2].text
    assert "/u02/oradata/STBY/system01.dbf" in steps[1].text


def test_backup_steps_text(env):
    p = env["prof"]
    p.build_method, p.stage_dir = "backup_restore", "/stage"
    p1 = methods.primary_backup_steps(p)
    assert [s.id for s in p1] == ["l0", "arc", "cfrm", "cf"]
    assert "backup incremental level 0 database section size 16G format '/stage/dgb_db_%U' tag 'DGB_L0';" in p1[0].text
    assert "backup current controlfile for standby format '/stage/dgb_stby_cf.bkp'" in p1[3].text
    p2 = methods.standby_restore_steps(p, FILES)
    assert p2[0].text.startswith("restore standby controlfile from '/stage/dgb_stby_cf.bkp';")
    assert [s.id for s in p2][:2] == ["cf", "cat"] and "recover database;" in [s.text for s in p2]
    assert "RMAN-06054" in [s for s in p2 if s.id == "rec"][0].tolerate
    ip = methods.incremental_primary_steps(p, 1, 4242)
    assert "backup incremental from scn 4242 database format '/stage/dgb_inc1_%U'" in ip[0].text
    assert "backup archivelog from scn 4242" in ip[1].text
    isb = methods.incremental_standby_steps(p, 1)
    t = "\n".join(s.text for s in isb)
    assert "recover database noredo;" in t and "shutdown immediate;\nstartup nomount;" in t
    assert "catalog start with '+DATA/STBY/DATAFILE/' noprompt;\nswitch database to copy;" in t


def test_full_pfile_and_validation(env):
    from dgb import facts as factsmod
    f = factsmod.gather(env["ora"], env["prof"].primary)
    pf = methods.full_pfile(env["prof"], f)
    assert "db_name='PRIM'" in pf and "db_unique_name='stby'" in pf and "control_files='+DATA','+FRA'" in pf
    assert "compatible='19.0.0'" in pf and "standby_file_management='AUTO'" in pf
    p = env["prof"]
    p.build_method = "backup_restore"
    assert any("staging directory" in e.lower() for e in validate(p))
    p.stage_dir = "/stage"
    assert validate(p) == []
    p.source_kind, p.source.db_unique_name = "standby", "other"
    assert any("only available with the duplicate method" in e for e in validate(p))


def test_all_step_scripts_are_valid_bash(env):
    p = env["prof"]
    p.build_method, p.stage_dir = "backup_restore", "/stage"
    allsteps = (methods.restore_service_steps(p, FILES) + methods.primary_backup_steps(p)
                + methods.standby_restore_steps(p, FILES) + methods.incremental_standby_steps(p, 2)
                + methods.incremental_primary_steps(p, 2, 77))
    seen = set()
    uniq = [s for s in allsteps if not (s.id in seen or seen.add(s.id))]
    text = jobmod.steps_script_text(p.primary, "rs_x", uniq)
    r = subprocess.run(["bash", "-n"], input=text, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert env["pw"] not in text
    open(os.path.join(str(env["tmp"]), "steps.sh"), "w").write(text)
    sc = subprocess.run(["shellcheck", "-S", "error", os.path.join(str(env["tmp"]), "steps.sh")], capture_output=True, text=True)
    assert sc.returncode == 0, sc.stdout


# ----------------------------------------------------------------------------- restore from service flow
def test_restore_service_end_to_end(env):
    p = env["prof"]
    p.build_method, p.restore_batch = "restore_service", 1
    ctx = mkctx(env)
    prep(ctx)
    assert state_of(env["stby"])["spfile_ok"] and state_of(env["stby"])["params"]["db_unique_name"] == "stby"
    assert "RESTORE FROM SERVICE" in workflow.preview_stage(ctx, "duplicate")
    msg = run_stage(ctx, "duplicate")
    assert "finished" in msg
    s = state_of(env["stby"])
    assert s["db"]["role"] == "PHYSICAL STANDBY" and s["instance"]["status"] == "MOUNTED"
    assert sorted(s["restored"]) == [1, 2] and s["restore_cmds"] == 2
    assert s["cleared"] == 3
    d = [x for x in os.listdir(os.path.join(str(env["tmp"]), "jobs"))]
    assert "rs_stby" in d
    for path, _dirs, files in os.walk(os.path.join(str(env["tmp"]), "jobs")):
        for fn in files:
            assert env["pw"] not in open(os.path.join(path, fn), errors="replace").read()
    # the later stages work on top of it
    for sid in ("post", "broker", "verify"):
        run_stage(ctx, sid)


def test_restore_service_resumes_after_failure(env):
    env["prof"].build_method, env["prof"].restore_batch = "restore_service", 1
    ctx = mkctx(env)
    prep(ctx)
    set_state(env["stby"], rman_fail="restore datafile 1")          # b001 = file 2 (biggest), b002 = file 1
    with pytest.raises(StageError, match="Finished steps are kept"):
        run_stage(ctx, "duplicate")
    assert state_of(env["stby"])["restore_cmds"] == 1
    ctx2 = mkctx(env, confirm=True)
    assert "finished" in run_stage(ctx2, "duplicate")
    s = state_of(env["stby"])
    assert s["restore_cmds"] == 2 and sorted(s["restored"]) == [1, 2]          # b001 was NOT restored again
    assert any("resuming job rs_stby" in l for l in env["logs"])


def test_restore_service_needs_19c(env):
    s = state_of(env["prim"])
    s["version"] = "12.2.0.1.0"
    json.dump(s, open(os.path.join(env["prim"], "fake_state.json"), "w"))
    env["prof"].build_method = "restore_service"
    with pytest.raises(StageError, match="19c and later"):
        run_stage(mkctx(env), "duplicate")
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert any(c.level == "FAIL" and "needs Oracle 19c" in c.title for c in rep.checks)


# ----------------------------------------------------------------------------- backup + incremental flow
def stage_env(env):
    d = os.path.join(str(env["tmp"]), "stage")
    os.makedirs(d)
    env["prof"].build_method, env["prof"].stage_dir, env["prof"].inc_rounds = "backup_restore", d, 1
    return d


def test_backup_restore_end_to_end(env):
    d = stage_env(env)
    ctx = mkctx(env)
    prep(ctx)
    msg = run_stage(ctx, "duplicate")
    assert "finished" in msg
    names = os.listdir(d)
    assert any(n.startswith("dgb_db_") for n in names) and "dgb_stby_cf.bkp" in names
    assert any(n.startswith("dgb_inc1_") for n in names) and "dgb_stby_cf1.bkp" in names
    assert not [n for n in names if n.startswith(".dgb_probe")]
    s = state_of(env["stby"])
    assert s["db"]["role"] == "PHYSICAL STANDBY" and s["instance"]["status"] == "MOUNTED"
    assert s["scn"] == 6000                                             # one incremental round applied
    assert any("tolerated errors" in l for l in env["logs"])           # RMAN-06054 at the end of RECOVER
    assert any("Incremental round 1 from SCN 5000" in l for l in env["logs"])
    for sid in ("post", "broker", "verify"):
        run_stage(ctx, sid)


def test_backup_restore_rejects_unshared_or_missing_dir(env):
    env["prof"].build_method, env["prof"].stage_dir = "backup_restore", os.path.join(str(env["tmp"]), "nope")
    ctx = mkctx(env)
    prep(ctx)
    with pytest.raises(StageError, match="not a writable directory"):
        run_stage(ctx, "duplicate")
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert any(c.level == "FAIL" and "Staging directory" in c.title for c in rep.checks)


def test_backup_restore_preview_lists_all_jobs(env):
    stage_env(env)
    text = workflow.preview_stage(mkctx(env), "duplicate")
    for needle in ("job bk_stby on", "job rs_stby on", "incremental round 1", "job ib1_stby", "job ir1_stby",
                   "backup incremental level 0", "recover database noredo;"):
        assert needle in text, needle
