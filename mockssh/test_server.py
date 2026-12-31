import codecs
import platform
import selectors
import socket
import sys
import threading
from queue import Queue
from typing import Tuple

import paramiko
import pytest
from pytest import raises

import mockssh
from _pytest.monkeypatch import MonkeyPatch
from mockssh.server import Server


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

    for i in range(5):
        t = threading.Thread(target=connect_and_execute, args=(i,))
        t.daemon = True
        t.start()
        threads.append(t)

    for i, t in enumerate(threads):
        t.join(timeout=30)
        if t.is_alive():
            raise RuntimeError(f"Thread {i} timed out")

    assert results.qsize() == 5

    errors = []
    outputs = []
    for _ in range(5):
        status, thread_id, msg = results.get()
        if status == "error":
            errors.append(f"Thread {thread_id}: {msg}")
        else:
            outputs.append((thread_id, msg))

    if errors:
        raise AssertionError(f"Errors: {'; '.join(errors)}")

    for thread_id, output in outputs:
        assert output == "hello"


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


@pytest.mark.parametrize("error", [ConnectionAbortedError, ConnectionResetError])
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


def test_stop_before_thread_runs(user_key_path: str, monkeypatch: MonkeyPatch):
    created = []

    def create_selector():
        created.append(selectors.SelectSelector())
        return created[-1]

    monkeypatch.setattr(selectors, "DefaultSelector", create_selector)
    # As in a thread that only starts to run after __exit__()
    Server({"user": user_key_path})._run()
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
