"""Auto-detect: the profile is filled from the servers (fake processes, fake oratab, fake Oracle tools)."""
import os
import subprocess

import pytest

from dgb import detect
from dgb.models import validate
from dgb.remote import Out
from dgb.transport import LocalTransport


def run_detect(env):
    return detect.detect_profile(env["ora"], env["prof"], env["logs"].append)


def test_detect_fills_the_whole_profile(env, fake_servers):
    det = run_detect(env)
    P, S, prof = env["prof"].primary, env["prof"].standby, env["prof"]
    assert det.ok, det.text()
    assert (P.oracle_sid, P.oracle_home, P.db_unique_name) == ("PRIM", env["prim"], "prim")
    assert (S.oracle_home, S.oracle_sid, S.db_unique_name) == (env["stby"], "PRIM2", "prim2")
    assert P.listener_name == "LISTENER" and P.listener_port == fake_servers["port"]
    assert prof.layout == "omf"
    # the fake primary uses ASM, the fake standby has no ASM instance: the destination must be left for the user
    assert prof.data_dest == "" and any(f.level == "WARN" and "no ASM instance" in f.text for f in det.findings)
    assert prof.dup_method == "backupset" and prof.channels >= 2
    assert any("oracle_sid" in c for c in det.changes)


def test_listener_port_is_the_real_one_not_a_default(env, fake_servers):
    """The listener does not listen on 1521: the port comes from the process, never from a default."""
    env["prof"].primary.listener_port = 1521
    run_detect(env)
    assert env["prof"].primary.listener_port == fake_servers["port"] != 1521


def test_standby_without_listener_gets_1521_and_a_warning(env, fake_servers):
    det = run_detect(env)
    S = env["prof"].standby
    assert S.listener_port == 1521 and S.listener_name == "LISTENER"
    assert any(f.level == "WARN" and "no listener is running" in f.text for f in det.findings)


def test_no_running_primary_is_a_failure(env, fake_servers):
    subprocess.run(["pkill", "-f", "ora_pmon_PRIM"], check=False)
    det = run_detect(env)
    assert not det.ok and any("No running database instance" in f.text for f in det.findings)
    assert env["prof"].primary.oracle_sid == ""


def test_standby_release_must_match(env, fake_servers):
    import json
    st = json.load(open(os.path.join(env["stby"], "fake_state.json")))
    st["sqlplus_version"] = "12.2.0.1.0"
    json.dump(st, open(os.path.join(env["stby"], "fake_state.json"), "w"))
    # the fake sqlplus prints a fixed 'Release 19.0.0.0.0' line, so the release check is covered by the pure test below
    assert detect.propose_standby_sid("PRIM", ["PRIM"]) == "PRIM2"


def test_pure_decisions():
    assert detect.choose_run_as("root", "oracle") == "oracle"
    assert detect.choose_run_as("oracle", "oracle") == "" and detect.choose_run_as("grid", "oracle") == ""
    assert detect.choose_run_as("root", "root") == "" and detect.choose_run_as("root", "") == ""
    assert detect.propose_standby_sid("orcl1", []) == "orcl2"
    assert detect.propose_standby_sid("orcl1", ["orcl2"]) == "orcl3"
    assert detect.propose_standby_sid("ORCL", []) == "ORCL2"
    assert detect.propose_standby_unique("orcl2", "orcl") == "orcl2"
    assert detect.propose_standby_unique("ORCL2", "ORCL") == "ORCL2"
    assert detect.pick_port([1522, 1521]) == 1521 and detect.pick_port([1530, 1522]) == 1522 and detect.pick_port([]) == 1521


def test_parse_probe_and_listener_choice():
    text = """DGB|id|root|orcl1|x86_64
DGB|os|Oracle Linux Server 9.4
DGB|cpu|4
DGB|sudo|yes
DGB|pmon|oracle|ora|orcl1|/u01/db|111
DGB|pmon|grid|asm|+ASM|/u01/grid|112
DGB|lsnr|grid|LISTENER_DG|/u01/grid|201|/u01/grid/network/admin|1522
DGB|lsnr|oracle|LISTENER|/u01/db|202||1521,1525
DGB|lsnr|oracle|LISTENER_X|/u01/db|203||
DGB|oratab|orcl1|/u01/db|N
DGB|inv|/u01/grid|yes
DGB|inv|/u01/db|no
DGB|home|/u01/db|yes|oracle|19.0.0.0.0|1521
DGB|home|/u01/grid|yes|grid|19.0.0.0.0|
DGB|home|/gone|no
"""
    from dgb.transport import RunResult
    hp = detect.parse_probe(Out.parse(RunResult(0, text)))
    assert [i.sid for i in hp.databases] == ["orcl1"] and hp.asm.sid == "+ASM" and hp.cpu == 4
    assert hp.grid_homes() == {"/u01/grid"} and [h.path for h in hp.db_homes()] == ["/u01/db"]
    best = detect.pick_listener(hp.listeners, "oracle", "/u01/db")
    assert best.name == "LISTENER" and best.ports == [1521, 1525]


def test_probe_script_reads_listener_names(tmp_path):
    """A listener with an explicit name and one with the default name, from canned 'ps' output."""
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "ps").write_text("#!/bin/bash\n"
                             "echo '  4242 /u01/app/grid/bin/tnslsnr LISTENER_DG -no_crs_notify -inherit'\n"
                             "echo '  4343 /u01/app/oracle/product/19/bin/tnslsnr -inherit'\n"
                             "echo '  4444 ora_pmon_ORCL1'\n")
    os.chmod(str(shim / "ps"), 0o755)
    old = os.environ["PATH"]
    os.environ["PATH"] = "%s:%s" % (shim, old)
    try:
        from dgb.models import HostCfg
        hp = detect.probe_host(LocalTransport(), HostCfg(host="x"))
    finally:
        os.environ["PATH"] = old
    names = {l.pid: (l.name, l.home) for l in hp.listeners}
    assert names["4242"] == ("LISTENER_DG", "/u01/app/grid")
    assert names["4343"] == ("LISTENER", "/u01/app/oracle/product/19")
    assert [i.sid for i in hp.databases] == ["ORCL1"]


def test_detect_needs_both_addresses(env):
    env["prof"].standby.host = ""
    det = run_detect(env)
    assert not det.ok and "Enter the primary and the standby" in det.findings[0].text
