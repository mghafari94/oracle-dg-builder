import json
import os
import socket
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dgb.models import HostCfg, Profile  # noqa: E402
from dgb.remote import Ora  # noqa: E402
from dgb.transport import LocalTransport  # noqa: E402


class RecordingTransport(LocalTransport):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.secrets = []

    def run(self, h, script, secret=None, timeout=900, on_line=None):
        self.scripts.append(script)
        self.secrets.append(secret)
        return super().run(h, script, secret, timeout, on_line)

FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakeora.py")
GiB = 1024 ** 3


def make_home(path, state):
    for d in ("bin", "OPatch", "network/admin", "dbs"):
        os.makedirs(os.path.join(path, d), exist_ok=True)
    for tool, sub in (("sqlplus", "bin"), ("rman", "bin"), ("dgmgrl", "bin"), ("orapwd", "bin"),
                      ("lsnrctl", "bin"), ("tnsping", "bin"), ("asmcmd", "bin"), ("opatch", "OPatch")):
        p = os.path.join(path, sub, tool)
        with open(p, "w") as f:
            f.write('#!/bin/bash\nexec python3 %s %s "$@"\n' % (FAKE, tool))
        os.chmod(p, 0o755)
    oracle = os.path.join(path, "bin", "oracle")
    with open(oracle, "w") as f:
        f.write("#!/bin/bash\n")
    os.chmod(oracle, 0o755)
    with open(os.path.join(path, "fake_state.json"), "w") as f:
        json.dump(state, f)


def base_state(name, unique, role, datafiles, redo_first, params_extra=None):
    params = {
        "db_unique_name": unique, "db_domain": "", "compatible": "19.0.0", "spfile": "+DATA/%s/spfile.ora" % unique,
        "control_files": "+DATA/%s/CONTROLFILE/current.1,+FRA/%s/CONTROLFILE/current.2" % (unique, unique),
        "db_recovery_file_dest": "+FRA", "db_recovery_file_dest_size": "200G", "db_create_file_dest": "+DATA",
        "standby_file_management": "MANUAL", "log_archive_config": "", "dg_broker_start": "FALSE",
        "remote_login_passwordfile": "EXCLUSIVE", "cluster_database": "FALSE", "audit_file_dest": "/tmp/dgb_audit",
        "cpu_count": "8", "db_block_size": "8192", "undo_tablespace": "UNDOTBS1", "local_listener": "",
        "dg_broker_config_file1": "/u01/oh/dbs/dr1x.dat", "dg_broker_config_file2": "/u01/oh/dbs/dr2x.dat",
    }
    params.update(params_extra or {})
    return {
        "version": "19.0.0.0.0",
        "banner": "Oracle Database 19c Enterprise Edition Release 19.0.0.0.0 - Production",
        "db": {"name": name, "dbid": "1234567", "log_mode": "ARCHIVELOG", "force_logging": "NO", "role": role,
               "open_mode": "READ WRITE", "protection": "MAXIMUM PERFORMANCE", "flashback": "NO", "cdb": "YES"},
        "instance": {"status": "OPEN"}, "params": params,
        "datafiles": datafiles, "redo_first": redo_first,
        "redo": {"1": [3, 200 * 1024 ** 2, 3]}, "srl": {}, "seq": 100, "syspw": "Sys_pw1",
        "arch_week": 70 * GiB, "sga": 4 * GiB, "tde": [], "tde_ts": 0,
    }


@pytest.fixture
def env(tmp_path):
    """Two fake Oracle homes (ASM -> ASM scenario) and a matching profile."""
    if sys.platform != "linux":
        pytest.skip("Fake Oracle integration requires Linux bash, /proc, setsid and POSIX paths")
    prim, stby = str(tmp_path / "prim_home"), str(tmp_path / "stby_home")
    dfs = [{"name": "+DATA/PRIM/DATAFILE/system.256", "bytes": 2 * GiB},
           {"name": "+DATA/PRIM/DATAFILE/users.257", "bytes": 100 * GiB}]
    ps = base_state("PRIM", "prim", "PRIMARY", dfs, "+DATA/PRIM/ONLINELOG/group_1.log")
    ss = base_state("", "", "PRIMARY", dfs, "+DATA/PRIM/ONLINELOG/group_1.log")
    ss["instance"] = {"status": "DOWN"}
    ss["syspw"] = "Sys_pw1"
    ss["db"]["name"] = ""
    ss["params"] = {}
    ps["peer"], ss["peer"] = stby, prim
    make_home(prim, ps)
    make_home(stby, ss)
    (tmp_path / "audit").mkdir()
    ps["params"]["audit_file_dest"] = str(tmp_path / "audit")
    json.dump(ps, open(os.path.join(prim, "fake_state.json"), "w"))
    for h in (prim, stby):
        open(os.path.join(h, "network/admin/listener.ora"), "w").write(
            "LISTENER =\n  (DESCRIPTION_LIST =\n    (DESCRIPTION =\n      (ADDRESS = (PROTOCOL = TCP)(HOST = localhost)(PORT = 1521))\n    )\n  )\n")
        open(os.path.join(h, "network/admin/tnsnames.ora"), "w").write("")
    P = HostCfg(label="Primary", host="localhost", oracle_home=prim, oracle_sid="PRIM", db_unique_name="prim",
                grid_home=prim)
    S = HostCfg(label="Standby", host="localhost", oracle_home=stby, oracle_sid="STBY", db_unique_name="stby",
                grid_home=stby)
    prof = Profile(primary=P, standby=S, layout="omf", data_dest="+DATA", fra_dest="+FRA", fra_size="200G",
                   dup_method="backupset", section_size="16G", channels=2)
    logs = []
    tr = RecordingTransport()
    ora = Ora(tr, logs.append)
    lsnr = subprocess.Popen(["bash", "-c", "exec -a tnslsnr sleep 300"])
    port = socket.create_server(("127.0.0.1", 0))         # what the pre-flight connection test connects to
    P.listener_port = S.listener_port = port.getsockname()[1]
    yield {"prof": prof, "tr": tr, "ora": ora, "logs": logs, "prim": prim, "stby": stby, "tmp": tmp_path,
           "pw": "Sys_pw1"}
    lsnr.kill()
    lsnr.wait()
    port.close()


def state_of(home):
    return json.load(open(os.path.join(home, "fake_state.json")))


@pytest.fixture
def env_src(env, tmp_path):
    """env plus a third fake home: an existing physical standby 'srcdb' used as the build source."""
    src = str(tmp_path / "src_home")
    ps = state_of(env["prim"])
    ss = json.loads(json.dumps(ps))
    ss["db"].update({"role": "PHYSICAL STANDBY", "open_mode": "MOUNTED"})
    ss["params"]["db_unique_name"] = "srcdb"
    ss["params"]["spfile"] = "+DATA/SRCDB/spfile.ora"
    ss["instance"] = {"status": "MOUNTED"}
    ss["peer"] = env["stby"]
    make_home(src, ss)
    open(os.path.join(src, "network/admin/listener.ora"), "w").write(
        "LISTENER =\n  (DESCRIPTION_LIST =\n    (DESCRIPTION =\n      (ADDRESS = (PROTOCOL = TCP)(HOST = localhost)(PORT = 1521))\n    )\n  )\n")
    open(os.path.join(src, "network/admin/tnsnames.ora"), "w").write("")
    X = HostCfg(label="Source standby", host="localhost", oracle_home=src, oracle_sid="SRC", db_unique_name="srcdb",
                grid_home=src)
    env["prof"].source_kind = "standby"
    env["prof"].source = X
    env["src"] = src
    return env


@pytest.fixture(autouse=True)
def _job_base(tmp_path, monkeypatch):
    monkeypatch.setenv("DGB_JOB_BASE", str(tmp_path / "jobs"))


# ----------------------------------------------------------------------------- fake servers for auto-detect tests
class HostEnvTransport(RecordingTransport):
    """Both 'servers' are this machine; the environment of each run is set per host so that the discovery script
    sees a primary (running instance + listener) and a fresh standby (software installed, nothing running)."""

    def __init__(self, env_by_host):
        super().__init__()
        self.env_by_host = env_by_host

    def run(self, h, script, secret=None, timeout=900, on_line=None):
        patch = self.env_by_host.get(h.host, {})
        saved = {k: os.environ.get(k) for k in patch}
        os.environ.update(patch)
        try:
            return super().run(h, script, secret, timeout, on_line)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


@pytest.fixture
def fake_servers(env, tmp_path):
    """Starts a fake pmon and a listening 'tnslsnr' for the primary; returns the port and the host names."""
    import shutil
    import socket
    sleep_bin = shutil.which("sleep")
    for home in (env["prim"], env["stby"]):
        dst = os.path.join(home, "bin", "oracle")
        os.remove(dst)
        shutil.copy(sleep_bin, dst)
        os.chmod(dst, 0o755)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    prim_oracle = os.path.join(env["prim"], "bin", "oracle")
    procs = [
        subprocess.Popen(["bash", "-c", 'exec -a ora_pmon_PRIM "%s" 600' % prim_oracle]),
        subprocess.Popen(["bash", "-c",
                          'exec -a "%s/bin/tnslsnr" python3 -c "import socket,time;s=socket.socket();s.setsockopt(1,2,1);'
                          's.bind((\'127.0.0.1\',%d));s.listen();time.sleep(600)"' % (env["prim"], port)]),
    ]
    prim_tab, stby_tab = str(tmp_path / "oratab_prim"), str(tmp_path / "oratab_stby")
    open(prim_tab, "w").write("# comment\nPRIM:%s:N\n" % env["prim"])
    open(stby_tab, "w").write("# comment\nstby:%s:N\n" % env["stby"])
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "ps").write_text("#!/bin/bash\nexit 0\n")      # the standby server runs nothing
    os.chmod(str(shim / "ps"), 0o755)
    tr = HostEnvTransport({
        "primary.test": {"DGB_ORATAB": prim_tab},
        "standby.test": {"DGB_ORATAB": stby_tab, "PATH": "%s:%s" % (shim, os.environ["PATH"])},
    })
    env["tr"] = tr
    env["ora"] = Ora(tr, env["logs"].append)
    prof = env["prof"]
    for h in (prof.primary, prof.standby):
        h.oracle_home = h.oracle_sid = h.db_unique_name = ""
        h.grid_home = ""
    prof.primary.host, prof.standby.host = "primary.test", "standby.test"
    import time
    deadline = time.time() + 10
    while time.time() < deadline:                      # wait until the fake listener accepts connections
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.1)
    yield {"port": port, "prim_tab": prim_tab, "stby_tab": stby_tab}
    for p in procs:
        p.kill()
        p.wait()
