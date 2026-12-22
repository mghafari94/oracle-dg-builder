"""Command transports.

SshTransport drives the Linux servers over SSH (paramiko).  LocalTransport runs
the very same scripts in a local bash and is used by the test-suite with stub
Oracle binaries.

A script travels over the stdin of one SSH channel into a private temporary file (mode 600, removed on exit) and is
executed with ``bash <file>``; no SFTP subsystem is needed.  Scripts never contain a password.  The SYS password
follows the script on stdin and is read into a shell variable, so it is never in a command line and never written to
disk by this program.
"""
from __future__ import annotations

import base64
import codecs
import hashlib
import os
import select
import socket
import subprocess
import tempfile
import threading
import time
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


class _Output:
    """Collects raw output and hands complete lines to a callback while the command is still running."""

    def __init__(self, on_line: LineCb = None) -> None:
        self.raw = bytearray()
        self._on_line = on_line
        self._dec = codecs.getincrementaldecoder("utf-8")("replace")
        self._tail = ""

    def feed(self, data: bytes) -> None:
        self.raw += data
        if self._on_line:
            *lines, self._tail = (self._tail + self._dec.decode(data)).split("\n")
            for line in lines:
                self._on_line(line)

    def close(self) -> None:
        if self._on_line and self._tail:
            self._on_line(self._tail)
            self._tail = ""

    def text(self) -> str:
        return self.raw.decode("utf-8", "replace")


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

    def sleep(self, seconds: float) -> None:
        """Wait, but end at once when the user cancels."""
        if self._cancel.wait(seconds):
            self.check_cancel()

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
            out = _Output(on_line)
            fd = proc.stdout.fileno()
            deadline = time.monotonic() + timeout
            try:
                while True:
                    self.check_cancel()
                    if time.monotonic() > deadline:
                        raise TransportError("timeout after %ds" % timeout)
                    if not select.select([fd], [], [], 0.1)[0]:
                        continue
                    data = os.read(fd, 65536)
                    if not data:
                        break
                    out.feed(data)
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            finally:
                proc.stdout.close()
            out.close()
            return RunResult(proc.wait(), out.text())
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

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
        self._connect_lock = threading.RLock()   # checks of both servers run in parallel; connect one at a time

    @staticmethod
    def host_key(h: HostCfg) -> str:
        return "%s@%s:%d" % (h.ssh_user, h.host, h.ssh_port)

    # connection ---------------------------------------------------------
    def _client(self, h: HostCfg):
        with self._connect_lock:
            return self._client_locked(h)

    def _client_locked(self, h: HostCfg):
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
                fp = "SHA256:" + base64.b64encode(hashlib.sha256(hkey.asbytes()).digest()).decode().rstrip("=")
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

    def _exec(self, h: HostCfg, cmd: str, stdin: Optional[bytes] = None, timeout: int = 60, on_line: LineCb = None):
        self.check_cancel()
        try:
            return self._exec_connected(h, cmd, stdin, timeout, on_line)
        except (self._pm.SSHException, OSError, EOFError) as exc:
            client = self._clients.pop(self.host_key(h), None)
            if client is not None:
                client.close()
            raise TransportError("SSH command on %s failed: %s" % (h.host, exc)) from exc

    def _exec_connected(self, h: HostCfg, cmd: str, stdin: Optional[bytes], timeout: int, on_line: LineCb):
        cli = self._client(h)
        chan = cli.get_transport().open_session(timeout=15)
        try:
            chan.settimeout(timeout)
            chan.set_combine_stderr(True)
            chan.exec_command(cmd)
            if stdin:
                chan.sendall(stdin)
            chan.shutdown_write()
            out = _Output(on_line)
            chan.settimeout(0.2)              # how often cancel and the deadline are looked at
            deadline = time.monotonic() + timeout
            quiet_after_exit = 0
            while True:
                self.check_cancel()
                if time.monotonic() > deadline:
                    raise TransportError("timeout after %ds running remote command" % timeout)
                try:
                    data = chan.recv(65536)
                except socket.timeout:
                    # The exit status can arrive BEFORE the last output, so read on until EOF.  Only a background
                    # process that inherited stdout keeps the channel open; give up on it after 2 quiet seconds.
                    quiet_after_exit = quiet_after_exit + 1 if chan.exit_status_ready() else 0
                    if quiet_after_exit >= 10:
                        break
                    continue
                if not data:
                    break
                quiet_after_exit = 0
                out.feed(data)
            out.close()
            if not chan.status_event.wait(10) or chan.exit_status == -1:
                # a dropped connection must never look like a finished command with short output
                raise TransportError("the command on %s ended without an exit status (connection lost, or it was killed)" % h.host)
            return chan.exit_status, bytes(out.raw)
        finally:
            chan.close()

    # API ----------------------------------------------------------------
    def run(self, h, script, secret=None, timeout=900, on_line=None) -> RunResult:
        body = script.encode("utf-8")
        # 'head -c' takes exactly the script from stdin and leaves the password line for the script itself.  The size
        # check stops a script that was cut off by a lost connection from running half.
        boot = ("umask 077; f=$(mktemp /tmp/dgb_XXXXXXXXXX) || exit 97; trap 'rm -f \"$f\"' EXIT; trap 'exit 143' HUP INT TERM; "
                "head -c %d > \"$f\"; [ \"$(wc -c < \"$f\")\" -eq %d ] || { echo 'DG Builder: script upload incomplete'; exit 96; }; "
                "umask 022; bash \"$f\"" % (len(body), len(body)))
        stdin = body + ((secret + "\n").encode() if secret is not None else b"")
        rc, raw = self._exec(h, self._wrap(h, "bash -c %s" % sh(boot)), stdin=stdin, timeout=timeout, on_line=on_line)
        return RunResult(rc, raw.decode("utf-8", "replace"))

    def read_file(self, h, path):
        rc, raw = self._exec(h, self._wrap(h, "cat %s" % sh(path)), timeout=60)
        return raw if rc == 0 else None

    def write_file(self, h, path, data, mode=None):
        """Write through a temporary file next to the target: a connection that drops half way leaves the old file
        intact.  'cat >' keeps owner, permissions and links of an existing file."""
        target, tmp = sh(path), sh(path + ".dgb.tmp")
        # Restrict both existing and newly created wallet files before writing bytes.
        private = ("umask 077; if [ -e %s ]; then chmod 600 %s || exit 1; fi; " % (target, target)) \
            if mode == "600" else "umask 022; "
        tail = " && chmod %s %s" % (mode, target) if mode else ""
        inner = (private + "trap \"rm -f %s\" EXIT; cat > %s && [ \"$(wc -c < %s)\" -eq %d ] && cat %s > %s%s"
                 % (tmp, tmp, tmp, len(data), tmp, target, tail))
        rc, raw = self._exec(h, self._wrap(h, "bash -c %s" % sh(inner)), stdin=data, timeout=120)
        if rc != 0:
            raise TransportError("cannot write %s on %s: %s" % (path, h.host, raw.decode("utf-8", "replace").strip()
                                                                or "incomplete transfer"))
