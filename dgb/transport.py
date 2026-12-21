"""Command transports.

SshTransport drives the Linux servers over SSH (paramiko).  LocalTransport runs
the very same scripts in a local bash and is used by the test-suite with stub
Oracle binaries.

Scripts are uploaded to /tmp and executed with ``bash <file>``.  Scripts never
contain a password.  The SYS password is sent as the first line of stdin and is
read by the script into a shell variable, so it is never in a command line and
never written to disk by this program.
"""
from __future__ import annotations

import codecs
import os
import subprocess
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Optional

from .models import HostCfg
from .util import sh


class Cancelled(Exception):
    pass


class TransportError(Exception):
    pass


@dataclass
class RunResult:
    rc: int
    out: str


LineCb = Optional[Callable[[str], None]]


class Transport(ABC):
    def __init__(self) -> None:
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def reset_cancel(self) -> None:
        self._cancel.clear()

    def check_cancel(self) -> None:
        if self._cancel.is_set():
            raise Cancelled("cancelled by user")

    @abstractmethod
    def run(self, h: HostCfg, script: str, secret: Optional[str] = None,
            timeout: int = 900, on_line: LineCb = None) -> RunResult: ...

    @abstractmethod
    def read_file(self, h: HostCfg, path: str) -> Optional[bytes]: ...

    @abstractmethod
    def write_file(self, h: HostCfg, path: str, data: bytes, mode: Optional[str] = None) -> None: ...

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------- local
class LocalTransport(Transport):
    """Runs scripts in a local bash. Used for tests; paths are real local paths."""

    def run(self, h, script, secret=None, timeout=900, on_line=None) -> RunResult:
        self.check_cancel()
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
            f.write(script)
            path = f.name
        try:
            proc = subprocess.Popen(["bash", path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
            if secret is not None:
                proc.stdin.write((secret + "\n").encode())
            proc.stdin.close()
            out_lines = []
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            deadline = time.monotonic() + timeout
            buf = ""
            while True:
                if self._cancel.is_set():
                    self._kill(proc)
                chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
                if not chunk:
                    break
                buf += dec.decode(chunk)
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    out_lines.append(line)
                    if on_line:
                        on_line(line)
                if time.monotonic() > deadline:
                    self._kill(proc)
                    raise TransportError("timeout after %ds" % timeout)
            if buf:
                out_lines.append(buf)
                if on_line:
                    on_line(buf)
            rc = proc.wait()
            return RunResult(rc, "\n".join(out_lines) + ("\n" if out_lines else ""))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    @staticmethod
    def _kill(proc) -> None:
        try:
            proc.kill()
        except OSError:
            pass
        raise Cancelled("cancelled by user")

    def read_file(self, h, path):
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def write_file(self, h, path, data, mode=None):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        if mode:
            os.chmod(path, int(mode, 8))


# --------------------------------------------------------------------------- ssh
class SshTransport(Transport):
    """paramiko based transport with one cached connection per host."""

    def __init__(self, passwords: Optional[dict] = None, known_hosts: str = "",
                 confirm_hostkey: Optional[Callable[[str, str], bool]] = None) -> None:
        super().__init__()
        import paramiko  # imported lazily so tests can run without it
        self._pm = paramiko
        self.passwords = passwords or {}
        self.known_hosts = known_hosts
        self.confirm_hostkey = confirm_hostkey
        self._clients: dict = {}

    @staticmethod
    def host_key(h: HostCfg) -> str:
        return "%s@%s:%d" % (h.ssh_user, h.host, h.ssh_port)

    # connection ---------------------------------------------------------
    def _client(self, h: HostCfg):
        key = self.host_key(h)
        cli = self._clients.get(key)
        if cli is not None:
            t = cli.get_transport()
            if t is not None and t.is_active():
                return cli
            cli.close()
            self._clients.pop(key, None)
        pm = self._pm
        cli = pm.SSHClient()
        if self.known_hosts and os.path.exists(self.known_hosts):
            cli.load_host_keys(self.known_hosts)
        transport = self

        class _Policy(pm.MissingHostKeyPolicy):
            def missing_host_key(self, client, hostname, hkey):
                fp = "SHA256:" + __import__("base64").b64encode(
                    __import__("hashlib").sha256(hkey.asbytes()).digest()).decode().rstrip("=")
                if transport.confirm_hostkey and transport.confirm_hostkey(hostname, fp):
                    client.get_host_keys().add(hostname, hkey.get_name(), hkey)
                    if transport.known_hosts:
                        os.makedirs(os.path.dirname(transport.known_hosts), exist_ok=True)
                        client.save_host_keys(transport.known_hosts)
                    return
                raise pm.SSHException("host key for %s (%s) was not accepted" % (hostname, fp))

        cli.set_missing_host_key_policy(_Policy())
        kw = dict(hostname=h.host, port=int(h.ssh_port), username=h.ssh_user, timeout=15,
                  banner_timeout=20, auth_timeout=20, allow_agent=False, look_for_keys=False)
        pw = self.passwords.get(key) or None
        if h.auth == "key":
            kw["key_filename"] = h.key_file
            kw["passphrase"] = pw
        else:
            kw["password"] = pw
        try:
            cli.connect(**kw)
        except Exception as e:  # noqa: BLE001 - surface any paramiko/socket error
            cli.close()
            raise TransportError("SSH connection to %s failed: %s" % (key, e)) from e
        t = cli.get_transport()
        if t is not None:
            t.set_keepalive(30)
        self._clients[key] = cli
        return cli

    def close(self) -> None:
        for c in self._clients.values():
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients.clear()

    # helpers -----------------------------------------------------------
    @staticmethod
    def _wrap(h: HostCfg, cmd: str) -> str:
        if h.run_as and h.run_as != h.ssh_user:
            return "sudo -n -u %s %s" % (sh(h.run_as), cmd)
        return cmd

    def _exec(self, h: HostCfg, cmd: str, stdin: Optional[bytes] = None, timeout: int = 60,
              secret_first: bool = False, on_line: LineCb = None):
        self.check_cancel()
        try:
            return self._exec_connected(h, cmd, stdin, timeout, secret_first, on_line)
        except (self._pm.SSHException, OSError, EOFError) as exc:
            client = self._clients.pop(self.host_key(h), None)
            if client is not None:
                client.close()
            raise TransportError("SSH command on %s failed: %s" % (h.host, exc)) from exc

    def _exec_connected(self, h, cmd, stdin, timeout, secret_first, on_line):
        cli = self._client(h)
        chan = cli.get_transport().open_session(timeout=15)
        try:
            chan.settimeout(timeout)
            chan.set_combine_stderr(True)
            chan.exec_command(cmd)
            if stdin:
                chan.sendall(stdin)
            chan.shutdown_write()
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            raw = bytearray()
            text_buf = ""
            lines: list[str] = []
            deadline = time.monotonic() + timeout
            while True:
                if self._cancel.is_set():
                    chan.close()
                    raise Cancelled("cancelled by user")
                got = False
                while chan.recv_ready():
                    data = chan.recv(65536)
                    if not data:
                        break
                    got = True
                    raw += data
                    if on_line:
                        text_buf += dec.decode(data)
                        while "\n" in text_buf:
                            line, text_buf = text_buf.split("\n", 1)
                            lines.append(line)
                            on_line(line)
                if chan.exit_status_ready() and not chan.recv_ready():
                    # drain whatever is left
                    while True:
                        data = chan.recv(65536) if chan.recv_ready() else b""
                        if not data:
                            break
                        raw += data
                        if on_line:
                            text_buf += dec.decode(data)
                            while "\n" in text_buf:
                                line, text_buf = text_buf.split("\n", 1)
                                lines.append(line)
                                on_line(line)
                    break
                if time.monotonic() > deadline:
                    chan.close()
                    raise TransportError("timeout after %ds running remote command" % timeout)
                if not got:
                    time.sleep(0.05)
            if on_line and text_buf:
                on_line(text_buf)
            rc = chan.recv_exit_status()
            return rc, bytes(raw)
        finally:
            chan.close()


    # API ----------------------------------------------------------------
    def run(self, h, script, secret=None, timeout=900, on_line=None) -> RunResult:
        self.check_cancel()
        cli = self._client(h)
        remote = "/tmp/dgb_%s.sh" % uuid.uuid4().hex[:12]
        sftp = cli.open_sftp()
        try:
            with sftp.open(remote, "w") as f:
                f.write(script)
            sftp.chmod(remote, 0o644)
        finally:
            sftp.close()
        try:
            cmd = self._wrap(h, "bash %s" % remote)
            stdin = (secret + "\n").encode() if secret is not None else None
            rc, raw = self._exec(h, cmd, stdin=stdin, timeout=timeout, on_line=on_line)
        finally:
            try:
                self._exec(h, "rm -f %s" % remote, timeout=20)
            except Exception:  # noqa: BLE001
                pass
        return RunResult(rc, raw.decode("utf-8", "replace"))

    def read_file(self, h, path):
        rc, raw = self._exec(h, self._wrap(h, "cat %s" % sh(path)), timeout=60)
        return raw if rc == 0 else None

    def write_file(self, h, path, data, mode=None):
        tail = " && chmod %s %s" % (mode, sh(path)) if mode else ""
        # Restrict both existing and newly created wallet files before writing bytes.
        private = ("umask 077; if [ -e %s ]; then chmod 600 %s || exit 1; fi; " % (sh(path), sh(path))) \
            if mode == "600" else "umask 022; "
        inner = private + "cat > %s%s" % (sh(path), tail)
        rc, raw = self._exec(h, self._wrap(h, "bash -c %s" % sh(inner)), stdin=data, timeout=120)
        if rc != 0:
            raise TransportError("cannot write %s on %s: %s" % (path, h.host, raw.decode("utf-8", "replace").strip()))
