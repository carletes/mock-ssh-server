import codecs
import copy
import errno
import logging
import os
import platform
import selectors
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import List, Tuple

import paramiko
import pytest
from paramiko.common import cMSG_CHANNEL_SUCCESS
from pytest import raises

import mockssh
from _pytest.monkeypatch import MonkeyPatch
from mockssh.server import Handler, Server, _CommandQueue
from mockssh.streaming import StreamTransfer


def test_ssh_session(server: Server):
    for uid in server.users:
        print('Testing multiple connections with user', uid)
        print('=================================================')
        with server.client(uid) as c:
            assert isinstance(c, paramiko.SSHClient)


def test_ssh_exec_command(server: Server):
    is_windows = sys.platform == "win32"

    for uid in server.users:
        with server.client(uid) as c:
            if is_windows:
                _, stdout, _ = c.exec_command("dir C:\\")
                output = codecs.decode(stdout.read(), "utf8")
                assert ("Windows" in output or "Program Files" in output)
            else:
                _, stdout, _ = c.exec_command("ls /")
                assert "etc" in (codecs.decode(bit, "utf8")
                                 for bit in stdout.read().split())

            hostname_cmd = "hostname" if is_windows else "uname -n"
            _, stdout, _ = c.exec_command(hostname_cmd)
            assert (codecs.decode(stdout.read().strip(), "utf8") ==
                    platform.node())


def test_exec_quoted_non_ascii_path(server: Server, tmp_path: Path):
    script = tmp_path / "dir with spaces" / "h\u00e9llo \u65e5\u672c.py"
    script.parent.mkdir()
    # ascii() keeps the output independent of the code page
    script.write_text("import sys; print(ascii(sys.argv[1:]))")
    with server.client(list(server.users)[0]) as c:
        _, stdout, stderr = c.exec_command(
            f'"{sys.executable}" "{script}" "two words" \u00e9', timeout=30)
        assert stdout.read().decode("ascii").strip() == ascii(["two words", "\u00e9"])
        assert stderr.read() == b""
        assert stdout.channel.recv_exit_status() == 0


posix_only = pytest.mark.skipif(sys.platform == "win32",
                                reason="Windows needs commands as text")


@posix_only
def test_command_that_is_not_utf8(server: Server, tmp_path: Path):
    target = os.fsencode(tmp_path) + b"/caf\xe9"
    try:
        os.close(os.open(target, os.O_CREAT))
    except OSError:
        pytest.skip("the file system only takes UTF-8 names")
    os.remove(target)
    with server.client(list(server.users)[0]) as c:
        _, stdout, stderr = c.exec_command(b"echo hi > '" + target + b"'",  # type: ignore[arg-type]
                                           timeout=30)
        assert stdout.read() + stderr.read() == b""
        assert stdout.channel.recv_exit_status() == 0
    assert os.listdir(os.fsencode(tmp_path)) == [b"caf\xe9"]


@posix_only
def test_popen_gets_bytes(server: Server, monkeypatch: MonkeyPatch,
                          caplog: pytest.LogCaptureFixture):
    # Tests of other projects replace Popen to fake a command
    caplog.set_level(logging.DEBUG, "mockssh.server")

    def fake(command, **kwargs):
        return subprocess.Popen(b"echo faked: " + command, **kwargs)

    monkeypatch.setattr(mockssh.server, "subprocess",
                        SimpleNamespace(Popen=fake, PIPE=subprocess.PIPE))
    with server.client(list(server.users)[0]) as c:
        _, stdout, _ = c.exec_command("deploy", timeout=30)
        assert stdout.read() == b"faked: deploy\n"
    assert "Executing b'deploy'" in caplog.text


def test_command_as_text(server: Server, monkeypatch: MonkeyPatch,
                         caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG, "mockssh.server")

    class TextHandler(Handler):
        def check_channel_exec_request(self, channel, command):
            return super().check_channel_exec_request(channel, command.decode())

    monkeypatch.setattr(server, "handler_cls", TextHandler)
    with server.client(list(server.users)[0]) as c:
        _, stdout, _ = c.exec_command("echo text", timeout=30)
        assert stdout.read().strip() == b"text"
        assert stdout.channel.recv_exit_status() == 0
    assert "Executing echo text" in caplog.text


def test_own_check_channel_request(server: Server, monkeypatch: MonkeyPatch):
    class OwnCheck(Handler):
        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED

    monkeypatch.setattr(server, "handler_cls", OwnCheck)
    with server.client(list(server.users)[0]) as c:
        for i in range(5):
            _, stdout, _ = c.exec_command(f"echo {i}", timeout=30)
            assert int(stdout.read()) == i


def test_no_port_unless_running(user_key_path: str):
    server = Server({"user": user_key_path})
    assert not hasattr(server, "port")
    with raises(AttributeError, match="Server not running"):
        server.client("user")
    with server:
        assert server.port > 0
    assert not hasattr(server, "port")


def test_users_are_added_by_add_user(user_key_path: str):
    added = []

    class OwnServer(Server):
        def add_user(self, uid, private_key_path, keytype="ssh-rsa"):
            added.append(uid)
            super().add_user(uid, private_key_path, keytype)

    server = OwnServer({
        "user": user_key_path,
        # Unknown to subclasses written for 0.9.1
        "other": {"type": "password", "password": "secret"},
    })
    assert added == ["user"]
    assert list(server.users) == ["user", "other"]


def test_add_user_that_writes_users(user_key_path: str):
    # As add_user() of 0.9.1 did
    class OwnServer(Server):
        def add_user(self, uid, private_key_path, keytype="ssh-rsa"):
            key = paramiko.RSAKey.from_private_key_file(private_key_path)
            self._users[uid] = (private_key_path, key)

    with OwnServer({"user": user_key_path}) as server:
        server.add_user("later", user_key_path)
        assert list(server.users) == ["user", "later"]
        for uid in server.users:
            server.client(uid).close()


def test_users_mapping(user_key_path: str):
    server = Server({
        "key": user_key_path,
        "password": {"type": "password", "password": "secret"},
    })
    path, key = server._users["key"]
    assert path == user_key_path
    assert dict(server._users) == {"key": (path, key)}
    assert "password" not in server._users

    # A copy is a snapshot
    for copied in server._users.copy(), copy.copy(server._users):
        copied.clear()
        assert "key" in server._users

    # For handlers that check something other than a key
    server._users["other"] = (None, None)
    assert server._users["other"] == (None, None)
    del server._users["key"]
    assert list(server.users) == ["password", "other"]
    with raises(KeyError):
        del server._users["password"]

    server._users = {"new": (path, key)}
    assert list(server.users) == ["new"]
    with server:
        server.client("new").close()


def test_add_user_while_users_are_read(user_key_path: str):
    server = Server({"a": user_key_path, "b": user_key_path})

    user_data = server._userdata["a"]

    class SlowUserData:
        # Stands for another thread that adds a user at this moment
        @property
        def credential_type(self):
            server._userdata.setdefault("c", user_data)
            return "key"

    server._userdata["a"] = SlowUserData()  # type: ignore[assignment]
    assert list(server._users) == ["a", "b"]


def test_own_check_channel_request_and_handle_client(server: Server,
                                                     monkeypatch: MonkeyPatch):
    class OwnHandler(Handler):
        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED

        def handle_client(self, channel):
            command = self.command_queues[channel.chanid].get(timeout=30)
            channel.sendall(b"faked: " + command)
            channel.send_exit_status(0)
            channel.close()

    monkeypatch.setattr(server, "handler_cls", OwnHandler)
    with server.client(list(server.users)[0]) as c:
        for i in range(5):
            _, stdout, _ = c.exec_command(f"{i}", timeout=30)
            assert stdout.read() == f"faked: {i}".encode()


def test_channel_in_wrapper(server: Server, monkeypatch: MonkeyPatch):
    class Wrapper:
        """Has only what handle_client() of 0.9.1 needed."""

        def __init__(self, channel):
            self.chanid = channel.chanid
            self.fileno = channel.fileno
            self.recv = channel.recv
            self.sendall = lambda data: channel.sendall(data.upper())
            self.sendall_stderr = channel.sendall_stderr
            self.send_exit_status = channel.send_exit_status
            self.close = channel.close

    class WrappingHandler(Handler):
        def handle_client(self, channel):
            super().handle_client(Wrapper(channel))

    monkeypatch.setattr(server, "handler_cls", WrappingHandler)
    with server.client(list(server.users)[0]) as c:
        _, stdout, _ = c.exec_command("echo hi& exit 3" if sys.platform == "win32"
                                      else "echo hi; exit 3", timeout=30)
        assert stdout.read().strip() == b"HI"
        assert stdout.channel.recv_exit_status() == 3


def test_popen_without_context_manager(server: Server, monkeypatch: MonkeyPatch):
    processes = []

    class FakeProcess:
        def __init__(self, *args, **kwargs):
            self.process = subprocess.Popen(*args, **kwargs)
            self.returncode = None
            self.stdin = self.process.stdin
            self.stdout = self.process.stdout
            self.stderr = self.process.stderr
            processes.append(self)

        def poll(self):
            self.returncode = self.process.poll()
            return self.returncode

        def wait(self):
            self.returncode = self.process.wait()

    monkeypatch.setattr(mockssh.server, "subprocess",
                        SimpleNamespace(Popen=FakeProcess, PIPE=subprocess.PIPE))
    with server.client(list(server.users)[0]) as c:
        _, stdout, _ = c.exec_command("echo hi", timeout=30)
        assert stdout.read().strip() == b"hi"
        assert stdout.channel.recv_exit_status() == 0
    assert len(processes) == 1
    processes[0].stdout.close()
    processes[0].stderr.close()


def test_subclass_with_own_lock(user_key_path: str):
    class LockedServer(Server):
        def __init__(self, users):
            super().__init__(users)
            self._lock = threading.Lock()

        def stop(self):
            with self._lock:
                self.__exit__()

    server = LockedServer({"user": user_key_path})
    server.__enter__()
    server.client("user").close()
    stopper = threading.Thread(target=server.stop, daemon=True)
    stopper.start()
    stopper.join(timeout=10)
    assert not stopper.is_alive()


def test_copy_keeps_slots(user_key_path: str):
    class SlotServer(Server):
        __slots__ = ("name",)
        name: str

    server = SlotServer({"user": user_key_path})
    server.name = "node1"
    for copied in copy.copy(server), copy.deepcopy(server):
        assert copied.name == "node1"
        with copied:
            copied.client("user").close()


def test_deepcopy(user_key_path: str):
    copied = copy.deepcopy(Server({}))
    copied.add_user("user", user_key_path)
    with copied as server, server.client("user") as c:
        _, stdout, _ = c.exec_command("echo 42", timeout=30)
        assert int(stdout.read()) == 42


@pytest.mark.skipif(sys.platform != "win32",
                    reason="exit codes have 32 bits only on Windows")
@pytest.mark.parametrize("code, status", [(-1, 0xFFFFFFFF), (0xC0000005, 0xC0000005)])
def test_large_exit_code(server: Server, code: int, status: int):
    with server.client(list(server.users)[0]) as c:
        _, stdout, _ = c.exec_command(f"exit {code}", timeout=30)
        assert stdout.read() == b""
        assert stdout.channel.recv_exit_status() == status


@pytest.mark.skipif(sys.platform == "win32",
                    reason="Windows has no signals that end a command")
@pytest.mark.parametrize("signal, status", [("TERM", 143), ("KILL", 137)])
def test_exit_status_after_signal(server: Server, signal: str, status: int):
    with server.client(list(server.users)[0]) as c:
        _, stdout, stderr = c.exec_command(
            f"echo out; echo err >&2; kill -{signal} $$", timeout=30)
        assert stdout.read() == b"out\n"
        assert stderr.read() == b"err\n"
        assert stdout.channel.recv_exit_status() == status


def test_no_exit_status_on_closed_channel(server: Server, monkeypatch: MonkeyPatch):
    handle_client = Handler.handle_client
    run = StreamTransfer.run
    finished = threading.Event()
    closed = []
    statuses: List[int] = []

    def run_until_closed(self):
        # The command ends after the client has closed the channel
        run(self)
        deadline = time.monotonic() + 30
        while not self.channel.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        closed.append(self.channel.closed)

    def handle_and_finish(self, channel):
        channel.send_exit_status = statuses.append
        handle_client(self, channel)
        finished.set()

    monkeypatch.setattr(StreamTransfer, "run", run_until_closed)
    monkeypatch.setattr(Handler, "handle_client", handle_and_finish)

    with server.client(list(server.users)[0]) as c:
        _, stdout, _ = c.exec_command("exit 3")
        stdout.channel.close()
        assert finished.wait(timeout=40)
    assert closed == [True]
    assert statuses == []


def handle_client_at_once(self, channel):
    command = self.command_queues[channel.chanid].get(block=True)
    channel.sendall(command[-3:] + b"\n")
    channel.send_exit_status(0)
    channel.close()


def exec_request_without_super(self, channel, command):
    self.command_queues[channel.chanid].put(command)
    return True


@pytest.mark.parametrize("methods", [
    {},
    {"handle_client": handle_client_at_once},
    {"check_channel_exec_request": exec_request_without_super},
], ids=["default", "handle_client", "check_channel_exec_request"])
def test_reply_comes_before_quick_command(server: Server, monkeypatch: MonkeyPatch,
                                          methods: dict):
    class SlowReply(Handler):
        def __init__(self, *args):
            super().__init__(*args)
            send = self.transport._send_user_message

            def send_slowly(message):
                if message.asbytes()[:1] == cMSG_CHANNEL_SUCCESS:
                    # Time for the command to finish
                    time.sleep(0.5)
                send(message)

            monkeypatch.setattr(self.transport, "_send_user_message",
                                send_slowly)

    monkeypatch.setattr(server, "handler_cls",
                        type("QuickHandler", (SlowReply,), methods))
    with server.client("sample-user") as c:
        _, stdout, _ = c.exec_command("echo abc", timeout=10)
        assert stdout.read().split() == [b"abc"]
        assert stdout.channel.recv_exit_status() == 0


def test_request_that_waits_for_command(server: Server, monkeypatch: MonkeyPatch):
    class WaitingHandler(Handler):
        def __init__(self, *args):
            super().__init__(*args)
            self.started = threading.Event()

        def check_channel_exec_request(self, channel, command):
            super().check_channel_exec_request(channel, command)
            return self.started.wait(timeout=5)

        def handle_client(self, channel):
            command = self.command_queues[channel.chanid].get(block=True)
            self.started.set()
            # Time for the reply, which is not held back for this command
            time.sleep(0.5)
            channel.sendall(command[-3:])
            channel.send_exit_status(3)
            channel.close()

    monkeypatch.setattr(_CommandQueue, "REPLY_TIMEOUT", 0.1)
    monkeypatch.setattr(server, "handler_cls", WaitingHandler)
    with server.client("sample-user") as c:
        _, stdout, _ = c.exec_command("echo abc", timeout=10)
        assert stdout.read() == b"abc"
        assert stdout.channel.recv_exit_status() == 3


def test_ssh_failed_commands(server: Server):
    is_windows = sys.platform == "win32"

    for uid in server.users:
        with server.client(uid) as c:
            if is_windows:
                _, _, stderr = c.exec_command("type C:\\Windows\\System32\\config\\SYSTEM")
            else:
                _, _, stderr = c.exec_command("ls /does-not-exist")
            stderr_output = codecs.decode(stderr.read(), "utf8")
            assert stderr_output.strip()


def test_concurrent_connections(server: Server):
    results: Queue[Tuple[str, int, str]] = Queue()
    threads = []
    user = list(server.users)[0]

    def connect_and_execute(thread_id: int):
        try:
            with server.client(user) as c:
                _, stdout, _ = c.exec_command("echo hello")
                output = codecs.decode(stdout.read().strip(), "utf8")
                results.put(("success", thread_id, output))
        except Exception as e:
            results.put(("error", thread_id, str(e)))

    for i in range(10):
        t = threading.Thread(target=connect_and_execute, args=(i,))
        t.daemon = True
        t.start()
        threads.append(t)

    for i, t in enumerate(threads):
        t.join(timeout=30)
        if t.is_alive():
            raise RuntimeError(f"Thread {i} timed out")

    assert results.qsize() == 10

    errors = []
    outputs = []
    for _ in range(10):
        status, thread_id, msg = results.get()
        if status == "error":
            errors.append(f"Thread {thread_id}: {msg}")
        else:
            outputs.append((thread_id, msg))

    if errors:
        raise AssertionError(f"Errors: {'; '.join(errors)}")

    for thread_id, output in outputs:
        assert output == "hello"


def test_start_and_stop_many_servers(user_key_path: str):
    for i in range(20):
        with Server({"user": user_key_path}) as s, s.client("user") as c:
            _, stdout, _ = c.exec_command(f"echo {i}", timeout=30)
            assert int(stdout.read()) == i


def test_invalid_user(server: Server):
    with raises(KeyError) as exc:
        server.client("unknown-user")
    assert exc.value.args[0] == "unknown-user"


def test_add_user(server: Server, user_key_path: str):
    with raises(KeyError):
        server.client("new-user")

    server.add_user("new-user", user_key_path)
    with server.client("new-user") as c:
        _, stdout, _ = c.exec_command("echo 42")
        assert codecs.decode(stdout.read().strip(), "utf8") == "42"


def test_key_type_is_optional(user_key_path: str):
    # mypy checks this call too: key_type must stay optional in the types.
    with Server({"user": {"type": "key", "private_key_path": user_key_path}}) as s:
        with s.client("user") as c:
            assert isinstance(c, paramiko.SSHClient)


def test_add_user_dss_unsupported(server: Server, user_key_path: str, monkeypatch: MonkeyPatch):
    monkeypatch.delattr(paramiko, "DSSKey", raising=False)
    with raises(NotImplementedError, match="DSS keys are not supported"):
        server.add_user("dss-user", user_key_path, "ssh-dss")
    assert "dss-user" not in server.users


def test_server_dss_unsupported(user_key_path: str, monkeypatch: MonkeyPatch):
    monkeypatch.delattr(paramiko, "DSSKey", raising=False)
    with raises(NotImplementedError, match="DSS keys are not supported"):
        Server({"dss-user": {"type": "key", "private_key_path": user_key_path, "key_type": "ssh-dss"}})


@pytest.mark.parametrize("error", [
    BlockingIOError, ConnectionAbortedError, ConnectionResetError])
def test_client_gone_before_accept(user_key_path: str, monkeypatch: MonkeyPatch,
                                   error: type[OSError]):
    aborted: list[bool] = []

    class AbortedOnce(socket.socket):
        """Fails the first accept(), as if the client is already gone."""

        def accept(self):
            if not aborted:
                aborted.append(True)
                raise error
            return super().accept()

    with monkeypatch.context() as m:
        m.setattr(socket, "socket", AbortedOnce)
        server = Server({"user": user_key_path}).__enter__()
    try:
        with server.client("user") as c:
            _, stdout, _ = c.exec_command("echo 42")
            assert stdout.read().strip() == b"42"
        assert aborted
    finally:
        server.__exit__()


def test_stop_ends_thread_without_error(user_key_path: str, monkeypatch: MonkeyPatch):
    errors: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    with Server({"user": user_key_path}) as server:
        thread = server._thread
        assert thread is not None
        server.client("user").close()
    thread.join(timeout=5)
    assert not thread.is_alive()
    # Other threads may fail because the client left
    assert not [e for e in errors if e.thread is thread]


def test_stop_closes_port(user_key_path: str):
    with Server({"user": user_key_path}) as server:
        address = (server.host, server.port)
        # The server thread now waits for the next client
        server.client("user").close()
    with raises(OSError):
        socket.create_connection(address, timeout=5).close()


def test_stop_waits_for_accept(user_key_path: str, monkeypatch: MonkeyPatch):
    accepting = threading.Event()
    stopped = threading.Event()
    still_open: list[bool] = []

    class SlowAccept(socket.socket):
        def accept(self):
            accepting.set()
            stopped.wait(timeout=0.5)
            still_open.append(self.fileno() != -1)
            return super().accept()

    with monkeypatch.context() as m:
        m.setattr(socket, "socket", SlowAccept)
        server = Server({"user": user_key_path}).__enter__()
    monkeypatch.setattr(server, "handler_cls", lambda server, client_conn:
                        SimpleNamespace(run=client_conn[0].close))
    with socket.create_connection((server.host, server.port), timeout=5):
        assert accepting.wait(timeout=5)
        server.__exit__()
        stopped.set()
    # Once closed, its descriptor could already belong to another server
    assert still_open == [True]


def test_thread_does_not_close_socket_during_stop(user_key_path: str,
                                                  monkeypatch: MonkeyPatch):
    still_open: list[bool] = []

    class SlowShutdown(socket.socket):
        def shutdown(self, how):
            # Time for the server thread to notice the stop
            thread.join(timeout=0.5)
            still_open.append(self.fileno() != -1)
            super().shutdown(how)

    class ImpatientSelector(selectors.SelectSelector):
        def select(self, timeout=None):
            return super().select(timeout=0.01)

    with monkeypatch.context() as m:
        m.setattr(socket, "socket", SlowShutdown)
        server = Server({"user": user_key_path})
        m.setattr(selectors, "DefaultSelector", ImpatientSelector)
        server.__enter__()
        thread = server._thread
        assert thread is not None
        server.client("user").close()
    server.__exit__()
    # Once closed, its descriptor could already belong to another server
    assert still_open == [True]
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_accepted_socket_is_blocking(server: Server, monkeypatch: MonkeyPatch):
    received: Queue[bytes | OSError] = Queue()

    class RawHandler:
        def __init__(self, server, client_conn):
            self.conn, _ = client_conn

        def run(self):
            with self.conn:
                try:
                    received.put(self.conn.recv(1))
                except OSError as e:
                    received.put(e)

    monkeypatch.setattr(server, "handler_cls", RawHandler)
    with socket.create_connection((server.host, server.port), timeout=5) as c:
        # Without waiting for data, recv() would already have failed
        time.sleep(0.3)
        c.sendall(b"x")
        assert received.get(timeout=5) == b"x"


def copied_enter(self):
    """Server.__enter__() of 0.9.1"""
    self._socket = s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind((self.host, 0))
    s.listen(5)
    self._thread = t = threading.Thread(target=self._run)
    t.daemon = True
    t.start()
    return self


def copied_exit(self, *exc_info):
    """Server.__exit__() of 0.9.1"""
    try:
        self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()
    except Exception:
        pass
    self._socket = None
    self._thread = None


@pytest.mark.parametrize("own_exit", [False, True])
def test_copied_enter(user_key_path: str, monkeypatch: MonkeyPatch, own_exit: bool):
    errors: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    methods = {"__enter__": copied_enter}
    if own_exit:
        methods["__exit__"] = copied_exit
    CopiedServer = type("CopiedServer", (Server,), methods)

    # Also restarted, and stopped right after the start
    server = CopiedServer({"user": user_key_path})
    threads = []
    for i in range(5):
        with server:
            threads.append(server._thread)
        with server:
            threads.append(server._thread)
            sock = server._socket
            assert sock is not None
            with server.client("user") as c:
                _, stdout, _ = c.exec_command(f"echo {i}", timeout=10)
                assert int(stdout.read()) == i
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert sock.fileno() == -1
    assert not [e for e in errors if e.thread in threads]


def test_copied_enter_can_stop_after_lost_client(user_key_path: str,
                                                 monkeypatch: MonkeyPatch):
    # The client is gone between select() and accept(), which must not wait
    CopiedServer = type("CopiedServer", (Server,), {"__enter__": copied_enter})

    class AlwaysReady(selectors.SelectSelector):
        def select(self, timeout=None):
            time.sleep(0.01)
            return [(None, None)]

    monkeypatch.setattr(selectors, "DefaultSelector", AlwaysReady)
    server = CopiedServer({"user": user_key_path}).__enter__()
    thread = server._thread
    time.sleep(0.2)
    # It still serves
    assert thread.is_alive()
    stopper = threading.Thread(target=server.__exit__, daemon=True)
    stopper.start()
    stopper.join(timeout=5)
    assert not stopper.is_alive()
    thread.join(timeout=5)
    assert not thread.is_alive()


@pytest.mark.parametrize("own_exit", [False, True])
def test_copied_enter_restarted_before_thread_runs(
        user_key_path: str, monkeypatch: MonkeyPatch, own_exit: bool):
    errors: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    release = threading.Event()
    threads: list[threading.Thread] = []

    class CopiedServer(Server):
        def _run(self, *args):
            if threading.current_thread() is threads[0]:
                release.wait(timeout=10)
            super()._run(*args)

        def __enter__(self):
            return copied_enter(self)

    if own_exit:
        monkeypatch.setattr(CopiedServer, "__exit__", copied_exit)

    class SlowBind(socket.socket):
        def bind(self, address):
            if threads:
                # The first thread now finds this socket, not listening yet
                release.set()
                threads[0].join(timeout=1)
            super().bind(address)

    class FirstThread(threading.Thread):
        def start(self):
            threads.append(self)
            super().start()

    server = CopiedServer({"user": user_key_path})
    with monkeypatch.context() as m:
        m.setattr(socket, "socket", SlowBind)
        m.setattr(threading, "Thread", FirstThread)
        server.__enter__()
        first = server._socket
        server.__exit__()
        server.__enter__()
    second = server._socket
    assert first is not None and second is not None
    with server.client("user") as c:
        _, stdout, _ = c.exec_command("echo 42", timeout=10)
        assert int(stdout.read()) == 42
    server.__exit__()
    for thread in threads[:2]:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert second.fileno() == -1
    if not own_exit or sys.platform == "linux":
        # Elsewhere the __exit__() of 0.9.1 fails before it closes the socket
        assert first.fileno() == -1
    assert not [e for e in errors if e.thread in threads[:2]]


def test_copied_enter_stopped_before_thread_runs(user_key_path: str):
    # As in a thread that only starts to run after __exit__()
    server = Server({"user": user_key_path})
    server._run()
    with server:
        pass
    server._run()


def test_start_twice_closes_first_socket(user_key_path: str, monkeypatch: MonkeyPatch):
    server = Server({"user": user_key_path})
    run, second_started = server._run, threading.Event()

    def run_late(sock):
        second_started.wait(timeout=5)
        run(sock)

    monkeypatch.setattr(server, "_run", run_late)
    server.__enter__()
    first, thread = server._socket, server._thread
    assert first is not None and thread is not None
    with server:
        second_started.set()
        thread.join(timeout=5)
        assert first.fileno() == -1
        server.client("user").close()


def test_selector_error_is_logged(user_key_path: str, monkeypatch: MonkeyPatch,
                                  caplog: pytest.LogCaptureFixture):
    def too_many_files():
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(selectors, "DefaultSelector", too_many_files)
    server = Server({"user": user_key_path})
    with socket.socket() as sock:
        server._socket = sock
        server._run(sock)
    assert "Too many open files" in caplog.text


def test_stop_before_thread_runs(user_key_path: str, monkeypatch: MonkeyPatch):
    created = []

    def create_selector():
        created.append(selectors.SelectSelector())
        return created[-1]

    monkeypatch.setattr(selectors, "DefaultSelector", create_selector)
    # As in a thread that only starts to run after __exit__()
    sock = socket.socket()
    sock.close()
    Server({"user": user_key_path})._run(sock)
    # A closed selector has no map
    assert [selector.get_map() for selector in created] == [None]


def test_overwrite_handler(server: Server, monkeypatch: MonkeyPatch):
    class MyHandler(mockssh.server.Handler):
        def check_auth_password(self, username, password):
            if username == "foo" and password == "bar":
                return paramiko.AUTH_SUCCESSFUL
            return paramiko.AUTH_FAILED
    monkeypatch.setattr(server, 'handler_cls', MyHandler)
    with paramiko.SSHClient() as client:
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        # Only the custom handler accepts this login.
        client.connect(server.host, server.port, "foo", "bar")
        with raises(paramiko.ssh_exception.AuthenticationException):
            client.connect(server.host, server.port, "fooooo", "barrrr")
