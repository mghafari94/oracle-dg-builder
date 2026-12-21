"""Logical standby conversion against the fake Oracle tools."""
import json
import os

import pytest

from dgb import logical, protection
from dgb.logical import (LSTAGES, logical_status, readiness, run_lstage, set_apply, blocked)
from dgb.workflow import Ctx, StageError, run_stage
from dgb.remote import OraError
from conftest import state_of


@pytest.fixture
def built(env):
    ctx = Ctx(prof=env["prof"], ora=env["ora"], tr=env["tr"], secret=env["pw"], log=env["logs"].append,
              confirm=lambda t, m: True, sleep=lambda s: None)
    for sid in ("primary", "network", "standby", "duplicate", "post", "broker", "verify"):
        run_stage(ctx, sid)
    env["ctx"] = ctx
    env["prof"].logical_name = "STBYL"
    return env


def edit(home, **kw):
    p = os.path.join(home, "fake_state.json")
    s = json.load(open(p))
    for k, v in kw.items():
        s[k] = v
    json.dump(s, open(p, "w"))


def lv(checks):
    return {c.title: c.level for c in checks}


def test_readiness_ok_on_a_fresh_physical_standby(built):
    chk = readiness(built["ctx"])
    assert not blocked(chk), [(c.title, c.detail) for c in chk if c.level == "FAIL"]
    t = lv(chk)
    assert t["Primary protection mode is MAXIMUM PERFORMANCE"] == "OK"
    assert any(c.title.startswith("The standby is a broker member") for c in chk)
    assert any(c.title == "The conversion is one-way" for c in chk)
    assert any("CDB" in c.title for c in chk if c.level == "WARN")


def test_readiness_failures(built):
    ctx = built["ctx"]
    built["prof"].logical_name = ""
    assert any("DB_NAME is empty" in c.title for c in readiness(ctx))
    built["prof"].logical_name = "PRIM"
    assert any("equals the primary" in c.title for c in readiness(ctx))
    built["prof"].logical_name = "STBYL"
    edit(built["prim"], db={**state_of(built["prim"])["db"], "protection": "MAXIMUM AVAILABILITY"})
    chk = readiness(ctx)
    assert blocked(chk) and any("protection mode is MAXIMUM AVAILABILITY" in c.title for c in chk)


def test_readiness_reports_unsupported_and_not_unique_tables(built):
    edit(built["prim"], rows_unsup=["APP|3", "HR|1"], rows_nouniq=["APP|2"])
    chk = readiness(built["ctx"])
    w = [c for c in chk if c.level == "WARN"]
    assert any("4 table(s)" in c.title and "APP (3)" in c.detail for c in w)
    assert any("no unique row identifier" in c.title for c in w)


def test_readiness_requires_recovery_area_on_standby(built):
    s = state_of(built["stby"])
    s["params"]["db_recovery_file_dest"] = ""
    json.dump(s, open(os.path.join(built["stby"], "fake_state.json"), "w"))
    chk = readiness(built["ctx"])
    assert blocked(chk) and any("no recovery area" in c.title for c in chk)


def test_previews_touch_nothing(built):
    before = (state_of(built["prim"]), state_of(built["stby"]))
    for st in LSTAGES:
        txt = run_lstage(built["ctx"], st.id, preview=True)
        assert txt.strip()
    assert "recover to logical standby STBYL" in run_lstage(built["ctx"], "convert", preview=True)
    assert (state_of(built["prim"]), state_of(built["stby"])) == before


def convert_all(env):
    ctx = env["ctx"]
    for sid in ("detach", "build", "convert", "open"):
        run_lstage(ctx, sid)


def test_full_conversion(built):
    ctx = built["ctx"]
    convert_all(built)
    s = state_of(built["stby"])
    assert s["db"]["role"] == "LOGICAL STANDBY" and s["db"]["name"] == "STBYL" and s["db"]["open_mode"] == "READ WRITE"
    assert s["lsapply"] == 1 and s["params"]["dg_broker_start"] == "FALSE"
    p = state_of(built["prim"])
    assert p["built"] and [m[0] for m in p["broker"]["members"]] == ["prim"]
    assert "log_archive_dest_2" in p["params"], "destination must be preserved"
    assert built["prof"].standby_kind == "logical"
    st = logical_status(built["ora"], built["prof"])
    assert st.role == "LOGICAL STANDBY" and st.state == "APPLYING" and st.lags
    assert built["pw"] not in "".join(built["tr"].scripts)


def test_conversion_is_idempotent(built):
    convert_all(built)
    built["logs"].clear()
    ctx = built["ctx"]
    assert "already a logical standby" in run_lstage(ctx, "detach")
    assert "already a logical standby" in run_lstage(ctx, "convert")
    assert "SQL Apply is running" in run_lstage(ctx, "open")


def test_order_is_enforced(built):
    ctx = built["ctx"]
    with pytest.raises(StageError, match="run stage 1 first"):
        run_lstage(ctx, "build")
    with pytest.raises(StageError, match="run stage 1 first"):
        run_lstage(ctx, "convert")
    run_lstage(ctx, "detach")
    with pytest.raises(OraError, match="ORA-16239"):
        run_lstage(ctx, "convert")      # dictionary not built yet
    with pytest.raises(StageError, match="expected LOGICAL STANDBY"):
        run_lstage(ctx, "open")


def test_user_can_decline_each_destructive_stage(built):
    ctx = built["ctx"]
    ctx.confirm = lambda t, m: False
    for sid in ("detach", "build"):
        with pytest.raises(StageError, match="stopped by the user"):
            run_lstage(ctx, sid)
    assert state_of(built["stby"])["db"]["role"] == "PHYSICAL STANDBY"
    ctx.confirm = lambda t, m: True
    run_lstage(ctx, "detach")
    run_lstage(ctx, "build")
    ctx.confirm = lambda t, m: False
    with pytest.raises(StageError, match="stopped by the user"):
        run_lstage(ctx, "convert")
    assert state_of(built["stby"])["db"]["role"] == "PHYSICAL STANDBY"


def test_convert_needs_a_valid_name(built):
    ctx = built["ctx"]
    run_lstage(ctx, "detach")
    run_lstage(ctx, "build")
    for bad in ("", "1abc", "TOOLONGNAME", "a-b"):
        built["prof"].logical_name = bad
        with pytest.raises(StageError):
            run_lstage(ctx, "convert")
    built["prof"].logical_name = "PRIM"
    with pytest.raises(StageError, match="must differ"):
        run_lstage(ctx, "convert")


def test_detach_fails_when_destination_is_lost(built):
    # a broker removal without PRESERVE would clear the destination; simulate it
    s = state_of(built["prim"])
    s["params"].pop("log_archive_dest_2")
    json.dump(s, open(os.path.join(built["prim"], "fake_state.json"), "w"))
    with pytest.raises(StageError, match="no redo transport destination"):
        run_lstage(built["ctx"], "detach")


def test_start_stop_apply(built):
    convert_all(built)
    set_apply(built["ora"], built["prof"], False, built["logs"].append)
    assert logical_status(built["ora"], built["prof"]).state == ""
    set_apply(built["ora"], built["prof"], True, built["logs"].append)
    assert logical_status(built["ora"], built["prof"]).state in ("LOADING DICTIONARY", "APPLYING")


def test_generated_scripts_are_valid_bash(built, tmp_path):
    import subprocess
    convert_all(built)
    for i, sc in enumerate(built["tr"].scripts[-12:]):
        f = tmp_path / ("s%d.sh" % i)
        f.write_text(sc)
        assert subprocess.run(["bash", "-n", str(f)]).returncode == 0
        r = subprocess.run(["shellcheck", "-S", "error", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout


def test_profile_roundtrip_has_new_fields(built):
    from dgb.models import Profile, validate
    pf = built["prof"]
    pf.standby_kind = "logical"
    again = Profile.from_json(pf.to_json())
    assert again.logical_name == "STBYL" and again.standby_kind == "logical" and not validate(again)
    pf.logical_name = "bad name"
    assert any("Logical standby DB_NAME" in e for e in validate(pf))
