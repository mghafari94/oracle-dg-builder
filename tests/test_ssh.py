"""SshTransport against a real SSH protocol session: an in-process paramiko server that runs the commands with bash."""
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

paramiko = pytest.importorskip("paramiko")
if sys.platform != "linux":
    pytest.skip("the test server needs bash and POSIX paths", allow_module_level=True)

from dgb.models import HostCfg  # noqa: E402
from dgb.remote import Ora  # noqa: E402
from dgb.transport import Cancelled, SshTransport, TransportError  # noqa: E402


class Server(paramiko.ServerInterface):
    def __init__(self, box):
        self.box = box

    def check_auth_password(self, user, password):
        return paramiko.AUTH_SUCCESSFUL if password == "ssh-pw" else paramiko.AUTH_FAILED

    def get_allowed_auths(self, user):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        self.box.commands.append(command.decode())
        threading.Thread(target=self.execute, args=(channel, command.decode()), daemon=True).start()
        return True

    def execute(self, channel, command):
        proc = subprocess.Popen(["bash", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        def feed():
            while True:
                data = channel.recv(65536)
                if not data:
                    break
                proc.stdin.write(data)
                proc.stdin.flush()
            proc.stdin.close()
        threading.Thread(target=feed, daemon=True).start()
        if self.box.drop_after is not None:             # the network goes away while the command runs
            time.sleep(self.box.drop_after)
            channel.get_transport().close()
            proc.kill()
            return
        out = proc.stdout.read()
        rc = proc.wait()
        if self.box.status_first:                       # sshd may report the exit status before the last output
            channel.send_exit_status(rc)
            time.sleep(0.5)
        channel.sendall(out)
        if not self.box.status_first:
            channel.send_exit_status(rc)
        channel.close()


class Box:
    def __init__(self):
        self.commands, self.drop_after, self.status_first, self.transports = [], None, False, []
        self.key = paramiko.RSAKey.generate(2048)
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            t = paramiko.Transport(conn)
            t.add_server_key(self.key)
            t.start_server(server=Server(self))
            self.transports.append(t)


@pytest.fixture
def ssh(tmp_path):
    box = Box()
    h = HostCfg(host="127.0.0.1", ssh_port=box.port, ssh_user="oracle", oracle_home=str(tmp_path), oracle_sid="X")
    asked = []
    tr = SshTransport({SshTransport.host_key(h): "ssh-pw"}, str(tmp_path / "cfg" / "known_hosts"),
                      lambda host, fp: asked.append(fp) or True)
    box.tr, box.h, box.asked, box.tmp = tr, h, asked, tmp_path
    yield box
    tr.close()
    for t in box.transports:
        t.close()
    box.sock.close()


def scripts_left():
    return {f for f in os.listdir("/tmp") if f.startswith("dgb_") and "init" not in f}


def test_script_runs_with_password_on_stdin_and_leaves_no_file(ssh):
    before = scripts_left()
    o = Ora(ssh.tr).script(ssh.h, 'emit len "${#DGB_PW}"\nemit mode "$(stat -c %a "$0")"\nexit 3\n', secret="Sys_pw1")
    assert (o.val("len"), o.val("mode"), o.rc) == ("7", "600", 3)
    assert scripts_left() == before
    assert not any("Sys_pw1" in c for c in ssh.commands)
    assert len(ssh.commands) == 1                       # one channel per script: upload, run and clean-up


def test_large_script_and_live_output(ssh):
    lines = []
    body = "# %s\n" % ("x" * 400000) + "for i in 1 2 3; do echo line-$i-\u00e9; done\nprintf tail"
    r = ssh.tr.run(ssh.h, body, on_line=lines.append)
    assert r.rc == 0 and lines == ["line-1-\u00e9", "line-2-\u00e9", "line-3-\u00e9", "tail"]


def test_output_after_the_exit_status_is_not_lost(ssh):
    ssh.status_first = True
    assert ssh.tr.run(ssh.h, "seq 1 20000").out.splitlines()[-1] == "20000"


def test_dropped_connection_is_an_error_not_an_empty_result(ssh):
    ssh.drop_after = 0.3
    with pytest.raises(TransportError):
        ssh.tr.run(ssh.h, "echo DGB\nsleep 5")
    ssh.drop_after = None
    assert ssh.tr.run(ssh.h, "echo back").out == "back\n"        # and the next call reconnects


def test_timeout_and_cancel_end_a_running_command(ssh):
    t0 = time.monotonic()
    with pytest.raises(TransportError, match="timeout"):
        ssh.tr.run(ssh.h, "sleep 20", timeout=1)
    threading.Timer(0.5, ssh.tr.cancel).start()
    with pytest.raises(Cancelled):
        ssh.tr.run(ssh.h, "sleep 20")
    assert time.monotonic() - t0 < 8


def test_files_are_written_completely_or_not_at_all(ssh):
    target = ssh.tmp / "listener.ora"
    target.write_text("old")
    os.chmod(target, 0o640)
    ssh.tr.write_file(ssh.h, str(target), b"new\n")
    assert ssh.tr.read_file(ssh.h, str(target)) == b"new\n" and target.stat().st_mode & 0o777 == 0o640
    wallet = ssh.tmp / "cwallet.sso"
    ssh.tr.write_file(ssh.h, str(wallet), bytes(range(256)) * 50, "600")
    assert wallet.read_bytes() == bytes(range(256)) * 50 and wallet.stat().st_mode & 0o777 == 0o600
    # a transfer that is cut short: the size check fails and the old content stays
    real = ssh.tr._exec
    ssh.tr._exec = lambda h, cmd, stdin=None, **kw: real(h, cmd, stdin=stdin[:2], **kw)
    with pytest.raises(TransportError, match="cannot write"):
        ssh.tr.write_file(ssh.h, str(target), b"never complete")
    ssh.tr._exec = real
    assert target.read_text() == "new\n" and not list(ssh.tmp.glob("*.dgb.tmp"))
    assert ssh.tr.read_file(ssh.h, str(ssh.tmp / "missing")) is None


def test_two_threads_share_one_connection_and_one_question(ssh):
    from dgb.util import in_parallel
    out = in_parallel(*[lambda i=i: ssh.tr.run(ssh.h, "echo %d" % i).out.strip() for i in range(4)])
    assert out == ["0", "1", "2", "3"] and len(ssh.transports) == 1 and len(ssh.asked) == 1


def test_wrong_password_and_rejected_host_key(ssh):
    ssh.tr.passwords = {SshTransport.host_key(ssh.h): "nope"}
    with pytest.raises(TransportError, match="failed"):
        ssh.tr.run(ssh.h, "echo x")
    other = SshTransport({SshTransport.host_key(ssh.h): "ssh-pw"}, "", lambda h, fp: False)
    with pytest.raises(TransportError, match="not accepted"):
        other.run(ssh.h, "echo x")


def test_whole_build_and_monitor_over_ssh(ssh, env):
    """Stages 1-7 with the fake Oracle tools, but through the SSH protocol, including the detached RMAN job."""
    from dgb import monitor, prechecks
    from dgb.workflow import Ctx, run_stage
    prof = env["prof"]
    for h in (prof.primary, prof.standby):
        h.host, h.ssh_port = "127.0.0.1", ssh.port
    ora = Ora(ssh.tr, env["logs"].append)
    rep = prechecks.run_prechecks(ora, prof, env["pw"])
    assert not rep.blocked, [(c.title, c.detail) for c in rep.checks if c.level == "FAIL"]
    ctx = Ctx(prof=prof, ora=ora, tr=ssh.tr, secret=env["pw"], log=env["logs"].append, sleep=lambda s: time.sleep(0.05))
    for sid in ("primary", "network", "standby", "duplicate", "post", "broker", "verify"):
        run_stage(ctx, sid)
    snap = monitor.take_snapshot(ora, prof, env["pw"])
    assert snap.cfg_status == "SUCCESS" and snap.standby["role"] == "PHYSICAL STANDBY" and not snap.errors
    assert not any(env["pw"] in c for c in ssh.commands) and not any(env["pw"] in l for l in env["logs"])
