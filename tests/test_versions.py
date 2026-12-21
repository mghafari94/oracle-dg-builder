"""The generated commands follow the release of the source database (fake tools that reject what that release rejects)."""
import json
import os

import pytest

from dgb import prechecks, rmangen, versions, workflow
from dgb import facts as factsmod
from dgb.workflow import run_stage, preview_stage
from conftest import state_of
from test_flow import mkctx

RELEASES = ["11.2.0.4.0", "12.1.0.2.0", "12.2.0.1.0", "18.0.0.0.0", "19.0.0.0.0", "21.0.0.0.0", "23.26.4.0.0"]


def set_release(env, version):
    for home in (env["prim"], env["stby"]):
        s = state_of(home)
        s["version"] = version
        if home == env["prim"]:
            s["banner"] = "Oracle Database Enterprise Edition Release %s - Production" % version
            if int(version.split(".")[0]) == 11:
                s["db"]["cdb"] = "NO"
        json.dump(s, open(os.path.join(home, "fake_state.json"), "w"))


@pytest.mark.parametrize("version", RELEASES)
def test_full_build_for_every_release(env, version):
    set_release(env, version)
    ctx = mkctx(env)
    for st in ("primary", "network", "standby", "duplicate", "post", "broker", "verify"):
        run_stage(ctx, st)
    b = state_of(env["prim"])["broker"]
    assert [m[0] for m in b["members"]] == ["prim", "stby"], b
    cmd = open(os.path.join(env["stby"], "last_rman.txt")).read()
    if int(version.split(".")[0]) == 11:
        assert "using backupset" not in cmd and "section size" not in cmd
        assert any("image copies" in l for l in env["logs"])
    else:
        assert "using backupset" in cmd and "section size" in cmd.lower()


@pytest.mark.parametrize("version", RELEASES)
def test_add_database_never_carries_maintained_as(env, version):
    set_release(env, version)
    for st in ("primary", "network", "standby", "duplicate", "post"):
        run_stage(mkctx(env), st)
    run_stage(mkctx(env), "broker")
    assert not any("maintained" in sc.lower() for sc in env["tr"].scripts)
    assert "maintained" not in preview_stage(mkctx(env, secret=""), "broker").lower()


def test_dgmgrl_syntax_error_fails_the_stage(env):
    """A broker command that DGMGRL rejects must stop the stage, not be reported as done."""
    for st in ("primary", "network", "standby", "duplicate", "post"):
        run_stage(mkctx(env), st)
    orig = versions.add_database_command
    versions.add_database_command = lambda db, alias: "add database '%s' as connect identifier is %s maintained as physical;" % (db, alias)
    try:
        with pytest.raises(workflow.StageError, match="Syntax error"):
            run_stage(mkctx(env), "broker")
    finally:
        versions.add_database_command = orig


def test_member_check_catches_a_silent_add_failure(env):
    for st in ("primary", "network", "standby", "duplicate", "post"):
        run_stage(mkctx(env), st)
    orig = versions.add_database_command
    versions.add_database_command = lambda db, alias: "comment nothing;"      # fake dgmgrl: 'does not know' -> DGM-16000
    try:
        with pytest.raises(workflow.StageError):
            run_stage(mkctx(env), "broker")
    finally:
        versions.add_database_command = orig


def test_release_labels_and_rules():
    assert versions.release_label((23, 26)) == "26ai" and versions.release_label((19, 0)) == "19c"
    assert versions.release_label((11, 2)) == "11.2" and versions.release_label((12, 2)) == "12.2"
    assert versions.effective_dup_method((11, 2), "compressed")[0] == "image"
    assert versions.effective_dup_method((12, 1), "compressed") == ("compressed", "")
    assert versions.effective_dup_method((11, 2), "image") == ("image", "")
    assert versions.add_database_command("orcl2", "ORCL2") == "add database 'orcl2' as connect identifier is ORCL2;"


def test_prechecks_report_adjustment_on_11_2(env):
    set_release(env, "11.2.0.4.0")
    rep = prechecks.run_prechecks(env["ora"], env["prof"], env["pw"])
    assert not [c for c in rep.checks if c.level == "FAIL" and "Duplicate method" in c.title]
    assert any("adjusted to image copies" in c.title for c in rep.checks)
