import pytest

from dgb import models, netconf, rmangen, util
from dgb.facts import Facts
from dgb.models import HostCfg, Profile
from dgb.prechecks import parse_lsdg
from dgb.workflow import broker_status, broker_missing, srl_statements


def mkprof(**kw):
    P = HostCfg(host="a.example.com", oracle_home="/u01/oh", oracle_sid="PRIM", db_unique_name="prim")
    S = HostCfg(host="b.example.com", oracle_home="/u01/oh", oracle_sid="STBY", db_unique_name="stby")
    p = Profile(primary=P, standby=S, data_dest="+DATA", fra_dest="+FRA", fra_size="100G")
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def test_util_sizes():
    assert util.parse_size("64G") == 64 * 1024 ** 3
    assert util.parse_size("1.5T") == int(1.5 * 1024 ** 4)
    with pytest.raises(ValueError):
        util.parse_size("abc")
    assert util.size_to_rman(32 * 1024 ** 3) == "32G"
    assert util.parse_version("11.2.0.4.0") == (11, 2)
    assert util.parse_version("19.0.0.0.0") == (19, 0)
    assert util.check_secret('a"b') is not None
    assert util.check_secret("Abc#123$") is None
    assert util.mask("pw=Secret1", ["Secret1"]) == "pw=******"


def test_profile_validation_ok_and_bad():
    assert models.validate(mkprof()) == []
    p = mkprof()
    p.primary.oracle_sid = "PR IM; rm -rf /"
    assert any("ORACLE_SID" in e for e in models.validate(p))
    p = mkprof()
    p.standby.db_unique_name = "PRIM"
    assert any("different" in e for e in models.validate(p))
    p = mkprof(dup_method="image", section_size="8G")
    assert any("Section size" in e for e in models.validate(p))
    p = mkprof(protection="MaxAvailability", transport="ASYNC")
    assert any("SYNC" in e for e in models.validate(p))
    p = mkprof(data_dest="/u01/oradata; reboot")
    assert models.validate(p)
    p = mkprof(layout="convert")
    assert any("convert pair" in e for e in models.validate(p))


def test_profile_json_roundtrip():
    p = mkprof(convert_db=[["/a", "/b"]], section_size="8G")
    q = Profile.from_json(p.to_json())
    assert q.convert_db == [["/a", "/b"]] and q.primary.host == "a.example.com" and q.section_size == "8G"
    q.swap_roles()
    assert q.primary.db_unique_name == "stby" and q.primary.label == "Primary"


def test_merge_dg_config():
    assert rmangen.merge_dg_config("", "p", "s") == "DG_CONFIG=(p,s)"
    assert rmangen.merge_dg_config("DG_CONFIG=(p,x)", "p", "s") == "DG_CONFIG=(p,x,s)"
    assert rmangen.merge_dg_config("SEND, DG_CONFIG=(p)", "p", "S") == "SEND, DG_CONFIG=(p,S)"
    assert rmangen.merge_dg_config("SEND,RECEIVE", "p", "s") == "SEND,RECEIVE,DG_CONFIG=(p,s)"
    assert rmangen.merge_dg_config("DG_CONFIG=(P,S)", "p", "s") == "DG_CONFIG=(P,S)"


def facts_asm():
    f = Facts()
    f.ver = (19, 0)
    f.db_name = "PRIM"
    f.params = {"control_files": "+DATA/PRIM/CONTROLFILE/c1,+FRA/PRIM/CONTROLFILE/c2", "audit_file_dest": "/u01/adump",
                "log_archive_config": ""}
    f.df_first = "+DATA/PRIM/DATAFILE/system.1"
    f.redo = {1: (3, 200 * 1024 ** 2, 3)}
    return f


def test_duplicate_script_asm_to_asm_backupset():
    p = mkprof(section_size="32G", channels=2)
    s = rmangen.build_duplicate(p, facts_asm())
    assert "using backupset" in s and "section size 32G" in s
    assert s.index("using backupset") < s.index("section size") < s.index("dorecover") < s.index("spfile")
    assert "set control_files='+DATA','+FRA'" in s
    assert "set db_create_file_dest='+DATA'" in s
    assert "set db_unique_name='stby'" in s
    assert "set log_archive_config='DG_CONFIG=(prim,stby)'" in s
    assert "set dg_broker_start='FALSE'" in s
    assert "set dg_broker_config_file1='+DATA/STBY/dr1stby.dat'" in s
    assert s.rstrip().endswith("nofilenamecheck;\n}") or s.rstrip().endswith("}")
    assert s.count("allocate channel") == 2 and s.count("allocate auxiliary channel") == 2
    assert "db_file_name_convert" not in s


def test_duplicate_script_image_and_compressed():
    p = mkprof(dup_method="image", section_size="")
    s = rmangen.build_duplicate(p, facts_asm())
    assert "backupset" not in s and "section size" not in s
    p = mkprof(dup_method="compressed", section_size="")
    assert "using compressed backupset" in rmangen.build_duplicate(p, facts_asm())


def test_duplicate_script_fs_omf_and_convert():
    f = facts_asm()
    f.params["control_files"] = "/u01/oradata/PRIM/control01.ctl"
    f.df_first = "/u01/oradata/PRIM/system01.dbf"
    p = mkprof(data_dest="/u02/oradata", fra_dest="/u02/fra", fra_size="50G")
    s = rmangen.build_duplicate(p, f)
    assert "set control_files='/u02/oradata/STBY/controlfile/control01.ctl','/u02/fra/STBY/controlfile/control02.ctl'" in s
    assert "set dg_broker_config_file1='/u01/oh/dbs/dr1stby.dat'" in s
    p = mkprof(layout="convert", data_dest="", convert_db=[["/u01/oradata/PRIM", "/u02/oradata/STBY"]],
               fra_dest="/u02/fra", fra_size="50G")
    s = rmangen.build_duplicate(p, f)
    assert "set db_file_name_convert='/u01/oradata/PRIM','/u02/oradata/STBY'" in s
    assert "set log_file_name_convert='/u01/oradata/PRIM','/u02/oradata/STBY'" in s
    assert "set control_files='/u02/oradata/STBY/control01.ctl'" in s
    with pytest.raises(ValueError):
        f.params["control_files"] = "/other/c.ctl"
        rmangen.standby_control_files(p, f)


def test_rac_and_listener_sets():
    f = facts_asm()
    f.params.update({"cluster_database": "TRUE", "remote_listener": "scan:1521", "local_listener": "LL",
                     "undo_tablespace": "UNDOTBS1"})
    s = rmangen.build_duplicate(mkprof(), f)
    assert "set cluster_database='FALSE'" in s and "set remote_listener=''" in s
    assert "set local_listener='(ADDRESS=(PROTOCOL=TCP)(HOST=b.example.com)(PORT=1521))'" in s
    assert "set undo_tablespace='UNDOTBS1'" in s


def test_suggestions():
    assert rmangen.suggest_section_size(4 * 1024 ** 3, 4) == ""
    assert rmangen.suggest_section_size(500 * 1024 ** 3, 4) == "64G"
    assert rmangen.suggest_section_size(40 * 1024 ** 3, 4) == "8G"
    assert rmangen.suggest_channels(16, 8) == 4
    assert rmangen.suggest_channels(1, 1) == 2
    f = facts_asm()
    f.arch_week_bytes = 70 * 1024 ** 3
    size, note = rmangen.suggest_fra_size(f)
    assert size == "40G"  # 10G/day*3=30G +20% = 36 -> 40G
    pairs = rmangen.suggest_convert(["/u01/oradata/PRIM", "/u01/oradata/PRIM"], "prim", "stby")
    assert pairs == [["/u01/oradata/PRIM", "/u01/oradata/STBY"]]


def test_srl_plan_and_statements():
    f = facts_asm()
    f.redo = {1: (3, 200 * 1024 ** 2, 3), 2: (3, 200 * 1024 ** 2, 6)}
    f.srl = {1: (4, 200 * 1024 ** 2)}
    plan = rmangen.srl_plan(f)
    assert plan == [(2, 200 * 1024 ** 2, 4)]
    f.srl = {1: (2, 100 * 1024 ** 2)}   # too small -> ignored
    assert rmangen.srl_plan(f)[0] == (1, 200 * 1024 ** 2, 4)
    st = srl_statements(f.redo, {}, 6, lambda t, g: "('+DATA')")
    assert st[0] == "alter database add standby logfile thread 1 group 7 ('+DATA') size 209715200;"
    assert len(st) == 8
    st = srl_statements({1: (2, 1000, 1)}, {}, 0, lambda t, g: "")
    assert st[0] == "alter database add standby logfile thread 1 group 1 size 1000;"


def test_tns_and_listener_editing():
    t = netconf.upsert_tns("", "PRIM", "h1", 1521, "prim")[0]
    assert "PRIM =" in t and "# DGB BEGIN TNS PRIM" in t
    t2, changed = netconf.upsert_tns(t, "PRIM", "h1", 1521, "prim")
    assert not changed and t2 == t
    t3, changed = netconf.upsert_tns(t, "PRIM", "h2", 1522, "prim")
    assert changed and t3.count("PRIM =") == 1 and "h2" in t3 and "h1" not in t3
    # alias defined by the user outside our markers is left alone
    own = "PRIM =\n  (DESCRIPTION = (ADDRESS = (PROTOCOL = TCP)(HOST = x)(PORT = 1)))\n"
    t4, changed = netconf.upsert_tns(own, "PRIM", "h1", 1521, "prim")
    assert not changed and t4 == own
    assert netconf.has_unmanaged_alias(own, "PRIM") and not netconf.has_unmanaged_alias(t, "PRIM")


LISTENER = """LISTENER =
  (DESCRIPTION_LIST =
    (DESCRIPTION =
      (ADDRESS = (PROTOCOL = TCP)(HOST = h)(PORT = 1521))
    )
  )
# a comment with ) unbalanced (
SID_LIST_LISTENER =
  (SID_LIST =
    (SID_DESC =
      (GLOBAL_DBNAME = other)
      (ORACLE_HOME = /u01/oh)
      (SID_NAME = other)
    )
  )
ADR_BASE_LISTENER = /u01/app
"""


def test_listener_upsert_inside_existing_sid_list():
    ent = [("stby", "STBY", "/u01/oh"), ("stby_DGMGRL", "STBY", "/u01/oh")]
    new = netconf.upsert_listener(LISTENER, "LISTENER", "DGB stby", ent)
    assert new.count("(SID_DESC") == 3 and "GLOBAL_DBNAME = stby_DGMGRL" in new
    assert new.index("GLOBAL_DBNAME = other") < new.index("# DGB BEGIN DGB stby") < new.index("ADR_BASE_LISTENER")
    # untouched parts
    assert "(SID_NAME = other)" in new and new.endswith("ADR_BASE_LISTENER = /u01/app\n")
    # idempotent
    assert netconf.upsert_listener(new, "LISTENER", "DGB stby", ent) == new
    # parentheses stay balanced outside comments
    body = "\n".join(l for l in new.splitlines() if not l.strip().startswith("#"))
    assert body.count("(") == body.count(")")


def test_listener_upsert_creates_sid_list():
    txt = "LISTENER =\n  (DESCRIPTION = (ADDRESS = (PROTOCOL = TCP)(HOST = h)(PORT = 1521)))\n"
    new = netconf.upsert_listener(txt, "LISTENER", "DGB p", [("p_DGMGRL", "P", "/u01/oh")])
    assert "SID_LIST_LISTENER =" in new and "(GLOBAL_DBNAME = p_DGMGRL)" in new
    assert new.count("(") == new.count(")")


def test_wallet_location_block():
    new, changed = netconf.upsert_wallet_location("NAMES.DIRECTORY_PATH=(TNSNAMES)\n", "/u01/wallet")
    assert changed and "(DIRECTORY = /u01/wallet)" in new and new.startswith("NAMES.DIRECTORY_PATH")
    again, changed = netconf.upsert_wallet_location(new, "/u01/wallet")
    assert not changed and again == new and again.count("ENCRYPTION_WALLET_LOCATION") == 1
    own = "ENCRYPTION_WALLET_LOCATION=(SOURCE=(METHOD=FILE)(METHOD_DATA=(DIRECTORY=/x)))\n"
    assert netconf.upsert_wallet_location(own, "/y") == (own, False)


def test_parse_lsdg():
    txt = ("State    Type    Rebal  Sector  Block       AU  Total_MB  Free_MB  Req_mir_free_MB  Usable_file_MB  Offline_disks  Voting_files  Name\n"
           "MOUNTED  EXTERN  N         512   4096  1048576    100000    60000                0           60000              0             N  DATA/\n")
    r = parse_lsdg(txt)
    assert r["DATA"]["free_mb"] == 60000 and r["DATA"]["usable_mb"] == 60000
    assert parse_lsdg("ASMCMD-8102: no connection") == {}


def test_broker_parsing():
    txt = """
Configuration - dgconf

  Protection Mode: MaxPerformance
  Members:
  prim - Primary database
    stby - Physical standby database

Fast-Start Failover:  Disabled

Configuration Status:
SUCCESS   (status updated 28 seconds ago)
"""
    status, members = broker_status(txt)
    assert status == "SUCCESS" and members == [("prim", "Primary database"), ("stby", "Physical standby database")]
    assert broker_missing("ORA-16532: Oracle Data Guard broker configuration does not exist")
    assert not broker_missing(txt)


def test_broker_parsing_older_release_header():
    # releases before 12.2 head the member list with "Databases:"
    txt = """
Configuration - dgconf

  Protection Mode: MaxPerformance
  Databases:
    prim - Primary database
    stby - Physical standby database

Fast-Start Failover: DISABLED

Configuration Status:
SUCCESS
"""
    status, members = broker_status(txt)
    assert status == "SUCCESS" and [m[0] for m in members] == ["prim", "stby"]


def test_add_database_has_no_maintained_clause_for_any_release():
    from dgb import versions
    from dgb.workflow import broker_commands_new
    from dgb.models import Profile
    p = Profile()
    p.primary.db_unique_name, p.standby.db_unique_name = "prim", "stby"
    add = [c for c in broker_commands_new(p) if c.startswith("add database")]
    assert add == ["add database 'stby' as connect identifier is %s;" % p.stby_alias]
    assert all("maintained" not in c.lower() for c in broker_commands_new(p))
    assert versions.has((11, 2), "dgmgrl_add_database") and versions.has((26, 0), "dgmgrl_add_database")


def test_release_rules():
    from dgb import versions
    assert not versions.has((11, 2), "duplicate_backupset") and versions.has((12, 1), "duplicate_backupset")
    assert not versions.has((18, 0), "restore_from_service") and versions.has((19, 0), "restore_from_service")
    assert not versions.has((11, 2), "multitenant") and versions.has((23, 26), "multitenant")
    on = [w for a, w, _r in versions.release_notes((11, 2)) if a]
    assert len(on) < len(versions.RULES)
