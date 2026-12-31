import collections.abc
import contextlib
import errno
import logging
import os
import selectors
import socket
import subprocess
import sys
import threading
import time
from queue import Queue

import paramiko
from paramiko.common import MSG_CHANNEL_REQUEST

from mockssh import sftp
from mockssh.streaming import StreamTransfer
from typing import Dict, TypedDict, Literal

__all__ = [
    "Server",
]


class PasswordCredential(TypedDict):
    type: Literal["password"]
    password: str


# typing.NotRequired needs Python 3.11, so the optional key is in a subclass.
class _RequiredKeyCredential(TypedDict):
    type: Literal["key"]
    private_key_path: str


class KeyCredential(_RequiredKeyCredential, total=False):
    key_type: str


SERVER_KEY_PATH = os.path.join(os.path.dirname(__file__), "server-key")


class UserData:
    """
    parameters:
      data: needs to either be a string (the path to the private key), or
            a dictionary of one of the following forms:
            {"type": "key",
             "private_key_path": <some appropriate value>,
             "key_type": # Optional. One of: "ssh-rsa", "ssh-dss",
                         # ECDSAKey format identifiers, or "ssh-ed25519"
            }
            or
            {"type": "password",
             "password": <some appropriate value>
            }
      public_key: The public key to use (rather than calculate).
            Useful if assigning to _users directly.

    """
    allowed_credential_types = ('key', 'password')

    def __init__(self, data, public_key=None):
        self.private_key_path = None
        self.key_type = None
        self.public_key = None
        self.password = None

        if isinstance(data, collections.abc.Mapping):
            if 'type' in data:
                if data['type'] in self.allowed_credential_types:
                    self.credential_type = data['type']
                else:
                    raise ValueError('Unrecognized credential type.')
            else:
                raise ValueError(
                    "users dictionary value is missing key 'type'."
                )
        else:
            # backwards-compatible, assume data is a path to private key
            self.credential_type = "key"
            data = {"type": "key",
                    "private_key_path": data,
                    "key_type": "ssh-rsa"
            }

        if self.credential_type == 'key':
            try:
                self.private_key_path = data["private_key_path"]
            except KeyError:
                raise ValueError(
                    "users dictionary value is missing key 'private_key_path'"
                )
            self.key_type = data.get("key_type", "ssh-rsa")
            if public_key is None:
                self.public_key = self.calculate_public_key(
                    self.private_key_path,
                    self.key_type
                )
            else:
                self.public_key = public_key # supports 'server._users = '
                                             # assignments...
        elif self.credential_type == 'password':
            try:
                self.password = data['password']
            except KeyError:
                raise ValueError(
                    "users dictionary value is missing key 'password'"
                )

    @staticmethod
    def calculate_public_key(private_key_path, key_type="ssh-rsa"):
        if key_type == "ssh-rsa":
            public_key = paramiko.RSAKey.from_private_key_file(
                private_key_path
            )
        elif key_type == "ssh-dss":
            if not hasattr(paramiko, "DSSKey"):
                raise NotImplementedError(
                    "DSS keys are not supported in Paramiko as of version 4.0.0"
                )
            public_key = paramiko.DSSKey.from_private_key_file(
                private_key_path
            )
        elif key_type in paramiko.ECDSAKey.supported_key_format_identifiers():
            public_key = paramiko.ECDSAKey.from_private_key_file(
                private_key_path
            )
        elif key_type == "ssh-ed25519":
            public_key = paramiko.Ed25519Key.from_private_key_file(
                private_key_path
            )
        else:
            raise Exception("Unable to handle key of type {}".format(key_type))
        return public_key


class _Users(collections.abc.MutableMapping):
    """The users with keys, as {uid: (private_key_path, public_key)}.

    This is what Server._users was in 0.9.1. Subclasses of Server read it and
    write to it, so changes go to the user data.
    """

    def __init__(self, userdata):
        self._userdata = userdata

    def __getitem__(self, uid):
        user_data = self._userdata[uid]
        if user_data.credential_type != "key":
            raise KeyError(uid)
        return user_data.private_key_path, user_data.public_key

    def __setitem__(self, uid, value):
        private_key_path, public_key = value
        user_data = UserData(private_key_path, public_key=value)
        # Set here, because UserData would read the file if it is None
        user_data.public_key = public_key
        self._userdata[uid] = user_data

    def __delitem__(self, uid):
        if uid not in self:
            raise KeyError(uid)
        del self._userdata[uid]

    def __iter__(self):
        return iter([uid for uid, user_data in list(self._userdata.items())
                     if user_data.credential_type == "key"])

    def __len__(self):
        return len(list(iter(self)))

    def __repr__(self):
        return repr(dict(self))

    def copy(self):
        return dict(self)

    __copy__ = copy


class _Lock:
    """A lock that is replaced by a new one when a server is copied."""

    def __init__(self):
        self._lock = threading.Lock()

    def __enter__(self):
        return self._lock.__enter__()

    def __exit__(self, *exc_info):
        self._lock.__exit__(*exc_info)

    def __reduce__(self):
        return _Lock, ()


class _CommandQueue(Queue):
    """The commands of a channel, held back until the client has its reply.

    A quick command could otherwise close the channel before Paramiko tells
    the client that the command was accepted.
    """

    # There is a limit, because a subclass may wait for the command to start
    # before it accepts it. Without one, both would wait forever.
    REPLY_TIMEOUT = 2

    def __init__(self):
        super().__init__()
        # Held while Paramiko handles a request and sends the reply. Reentrant,
        # because a subclass may read the queue during the request.
        self.replying = threading.RLock()

    def get(self, block=True, timeout=None):
        command = super().get(block, timeout)
        if self.replying.acquire(timeout=self.REPLY_TIMEOUT):
            self.replying.release()
        return command


class Handler(paramiko.ServerInterface):
    forward_sockets = None
    _forward_lock = None
    _forwarding_closed = False
    log = logging.getLogger(__name__)

    def __init__(self, server, client_conn):
        self.server = server
        self.thread = None
        self.command_queues = {}
        client, _ = client_conn
        self.transport = t = paramiko.Transport(client)
        t.add_server_key(paramiko.RSAKey(filename=SERVER_KEY_PATH))
        t.set_subsystem_handler("sftp", sftp.SFTPServer)
        self._hold_commands_until_reply()

    def _hold_commands_until_reply(self):
        # Paramiko has no public way to learn that a reply was sent
        handlers = getattr(self.transport, "_channel_handler_table", {})
        handle_request = handlers.get(MSG_CHANNEL_REQUEST)
        if handle_request is None:
            return

        def handle_and_reply(channel, message):
            queue = self.command_queues.setdefault(
                channel.get_id(), _CommandQueue())
            # A subclass may have added a queue of its own
            with getattr(queue, "replying", contextlib.nullcontext()):
                handle_request(channel, message)

        # A copy, because all transports share the original
        self.transport._channel_handler_table = {
            **handlers, MSG_CHANNEL_REQUEST: handle_and_reply}

    def run(self):
        if self._forward_lock is None:
            self._forward_lock = threading.Lock()
        try:
            self.transport.start_server(server=self)
            while True:
                channel = self.transport.accept()
                if channel is None:
                    break
                # For subclasses with their own check_channel_request() and
                # handle_client()
                self.command_queues.setdefault(channel.get_id(), _CommandQueue())
                with self._forward_lock:
                    destination = (self.forward_sockets or {}).pop(channel.get_id(), None)
                target = self.handle_client if destination is None else self.handle_forward
                args = (channel,) if destination is None else (channel, destination)
                try:
                    t = threading.Thread(target=target, args=args)
                    t.daemon = True
                    t.start()
                except Exception:
                    try:
                        if destination is not None:
                            destination.close()
                    finally:
                        with contextlib.suppress(EOFError):
                            channel.close()
                    raise
        finally:
            try:
                self.transport.close()
            finally:
                with self._forward_lock:
                    self._forwarding_closed = True
                    pending = list((self.forward_sockets or {}).values())
                    if self.forward_sockets is not None:
                        self.forward_sockets.clear()
                for connection in pending:
                    with contextlib.suppress(OSError):
                        connection.close()

    def handle_client(self, channel):
        try:
            # The channel may be a wrapper of a subclass, which only has what
            # 0.9.1 needed: no get_id() and no "closed"
            command = self.command_queues.setdefault(
                channel.chanid, _CommandQueue()).get(block=True)
            self.log.debug("Executing %s", command)
            # Elsewhere a command need not be valid UTF-8
            if sys.platform == "win32" and isinstance(command, bytes):
                command = command.decode("utf-8")
            p = subprocess.Popen(command, shell=True,
                                 stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE)
            # Tests may replace Popen by something that is no context manager
            with (p if hasattr(type(p), "__exit__")
                  else contextlib.nullcontext()):
                StreamTransfer(channel, p).run()
                if p.returncode is None:
                    p.wait()
                status = p.returncode
                if status < 0:
                    # Ended by a signal (POSIX only). Report it as shells do:
                    # Paramiko clients ignore "exit-signal" messages.
                    status = 128 - status
                # On a closed channel it breaks the protocol, and clients may
                # drop the connection.
                if not getattr(channel, "closed", False):
                    channel.send_exit_status(status)
        except Exception:
            self.log.error("Error handling client (channel: %s)", channel,
                           exc_info=True)
        finally:
            try:
                channel.close()
            except EOFError:
                self.log.debug("Tried to close already closed channel")

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        if self._forward_lock is None:
            self._forward_lock = threading.Lock()
        try:
            if not 0 <= destination[1] <= 65535:
                return paramiko.OPEN_FAILED_CONNECT_FAILED
            connection = socket.create_connection(destination, timeout=5)
        except (OSError, ValueError, OverflowError):
            return paramiko.OPEN_FAILED_CONNECT_FAILED
        with self._forward_lock:
            if self._forwarding_closed:
                connection.close()
                return paramiko.OPEN_FAILED_CONNECT_FAILED
            if self.forward_sockets is None:
                self.forward_sockets = {}
            self.forward_sockets[chanid] = connection
        return paramiko.OPEN_SUCCEEDED

    def handle_forward(self, channel, destination):
        try:
            self.forward(channel, destination)
        except Exception:
            self.log.error("Error forwarding channel %s", channel, exc_info=True)
        finally:
            try:
                destination.close()
            finally:
                with contextlib.suppress(EOFError):
                    channel.close()

    def forward(self, channel, destination):
        def send(target, data, stopped, drain=False):
            last_progress = None
            pending = memoryview(data)
            while pending and not stopped():
                if drain:
                    if not (channel.closed or not self.transport.is_active()):
                        last_progress = None
                    elif last_progress is None:
                        last_progress = time.monotonic()
                    elif time.monotonic() - last_progress >= 5:
                        raise EOFError
                try:
                    sent = target.send(pending)
                except socket.timeout:
                    continue
                if not sent:
                    raise EOFError
                pending = pending[sent:]
                if last_progress is not None:
                    last_progress = time.monotonic()

        def to_destination():
            try:
                while True:
                    try:
                        data = channel.recv(32768)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    send(destination, data, lambda: False, drain=True)
                destination.shutdown(socket.SHUT_WR)
            except (OSError, EOFError):
                pass

        def to_channel():
            def stopped():
                return channel.closed or not self.transport.is_active()

            try:
                while not stopped():
                    try:
                        data = destination.recv(32768)
                    except socket.timeout:
                        continue
                    except OSError:
                        channel.close()
                        return
                    if not data:
                        break
                    send(channel, data, stopped)
                channel.shutdown_write()
            except (OSError, EOFError):
                pass

        destination.settimeout(0.5)
        channel.settimeout(0.5)
        reader = threading.Thread(target=to_destination, daemon=True)
        reader.start()
        try:
            to_channel()
            reader.join()
        finally:
            destination.close()

    def check_auth_password(self, username, password):
        try:
            user_data = self.server._userdata[username]
        except KeyError:
            self.log.debug("Unknown user '%s'", username)
            return paramiko.AUTH_FAILED

        if user_data.credential_type != 'password':
            self.log.debug("User data for user '%s' is not of type "
                           "'password'; rejecting password."
            )
            return paramiko.AUTH_FAILED

        if user_data.password == password:
            self.log.debug("Accepting password for user '%s'", username)
            return paramiko.AUTH_SUCCESSFUL

        self.log.debug("Rejecting password for user '%s'", username)
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        try:
            user_data = self.server._userdata[username]
        except KeyError:
            self.log.debug("Unknown user '%s'", username)
            return paramiko.AUTH_FAILED

        if user_data.credential_type != 'key':
            self.log.debug("User data for user '%s' is not of type "
                           "'key'; rejecting public key."
            )
            return paramiko.AUTH_FAILED

        if user_data.public_key == key:
            self.log.debug("Accepting public key for user '%s'", username)
            return paramiko.AUTH_SUCCESSFUL

        self.log.debug("Rejecting public key for user '%s'", username)
        return paramiko.AUTH_FAILED

    def check_channel_exec_request(self, channel, command):
        # A subclass may have replaced check_channel_request()
        self.command_queues.setdefault(
            channel.get_id(), _CommandQueue()).put(command)
        return True

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            self.command_queues.setdefault(chanid, _CommandQueue())
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def get_allowed_auths(self, username):
        ud = self.server._userdata.get(username)
        if ud is None:
            return "publickey"
        if ud.credential_type == 'key':
            return "publickey"
        else:
            return "password"


class Server(object):
    host = "127.0.0.1"
    handler_cls = Handler

    log = logging.getLogger(__name__)

    def __init__(self, users: Dict[str, str | PasswordCredential | KeyCredential]) -> None:
        self._socket: socket.socket | None = None
        # Held to accept a client and to close the socket. Otherwise accept()
        # could use a descriptor that already belongs to another server.
        # The long name leaves "_lock" to subclasses.
        self._mockssh_socket_lock = _Lock()
        self._thread: threading.Thread | None = None
        self._userdata = {}
        for uid, credential in users.items():
            if isinstance(credential, collections.abc.Mapping):
                self._userdata[uid] = UserData(credential)
            else:
                # Subclasses may override add_user()
                self.add_user(uid, credential)

    @property
    def _users(self):
        return _Users(self._userdata)

    @_users.setter
    def _users(self, value):
        # Questionable, but backwards compatible if someone ever set
        # this directly. Obviously only supports using private keys.
        self._userdata = {}
        self._users.update(value)

    def add_user(self, uid: str, private_key_path: str, keytype: str="ssh-rsa") -> None:
        user_data = UserData({
            "type": "key",
            "private_key_path": private_key_path,
            "key_type": keytype,
        })
        self._userdata[uid] = user_data

    def __enter__(self) -> "Server":
        self._socket = s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind((self.host, 0))
        # FreeBSD resets connections that do not fit in the queue
        s.listen(128)
        # accept() must not wait while it holds the lock
        s.setblocking(False)
        self._thread = t = threading.Thread(target=self._run, args=(s,))
        t.daemon = True
        t.start()
        return self

    def _run(self, sock=None):
        passed_in = sock is not None
        if sock is None:
            # From an __enter__() copied from 0.9.1, for example to choose the
            # port. Its socket blocks, but accept() must not wait here.
            with self._mockssh_socket_lock:
                sock = self._socket
                if sock is None:
                    return  # Stopped already
                try:
                    sock.setblocking(False)
                except OSError:
                    return  # Closed by a copied __exit__()
        try:
            selector = selectors.DefaultSelector()
            try:
                selector.register(sock, selectors.EVENT_READ)
            except (OSError, ValueError):
                # The server was stopped right after it was started
                selector.close()
                raise
        except (OSError, ValueError):
            if self._socket is sock:
                self.log.error("Unable to accept clients", exc_info=True)
            return
        while self._socket is sock and sock.fileno() > 0:
            self.log.debug("Waiting for incoming connections ...")
            try:
                events = selector.select(timeout=1.0)
            except (OSError, ValueError):
                break
            if events:
                try:
                    with self._mockssh_socket_lock:
                        if self._socket is not sock:
                            break
                        conn, addr = sock.accept()
                except (BlockingIOError, ConnectionAbortedError,
                        ConnectionResetError):
                    # The client is already gone. Which error this gives
                    # depends on the system.
                    continue
                except OSError as ex:
                    if ex.errno in (errno.EBADF, errno.EINVAL, 10038, 10022):
                        break
                    raise
                # Windows and the BSDs copy the non-blocking mode
                conn.settimeout(socket.getdefaulttimeout())
                self.log.debug("... got connection %s from %s", conn, addr)
                handler = self.handler_cls(self, (conn, addr))
                t = threading.Thread(target=handler.run)
                t.daemon = True
                t.start()
        try:
            selector.close()
        except (OSError, ValueError):
            pass
        # Still open if the server was started again without being stopped.
        # With the lock, __exit__() can't be about to shut this socket down.
        with self._mockssh_socket_lock:
            # After a quick restart, a copied __enter__() can be about to bind
            # the socket that this thread has taken from self._socket.
            if passed_in or self._socket is not sock:
                sock.close()

    def __exit__(self, *exc_info) -> None:
        self._thread = None
        with self._mockssh_socket_lock:
            sock = self._socket
            self._socket = None
            if sock is None:
                return
            try:
                # Ends the select() of the server thread on Linux, where
                # close() alone does not.
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                # Windows and the BSDs can't shut down a listening socket
                pass
            sock.close()

    def client(self, uid):
        ud = self._userdata[uid]
        c = paramiko.SSHClient()
        host_keys = c.get_host_keys()

        key = paramiko.RSAKey.from_private_key_file(SERVER_KEY_PATH)
        host_keys.add(self.host, "ssh-rsa", key)
        host_keys.add("[%s]:%d" % (self.host, self.port), "ssh-rsa", key)
        c.set_missing_host_key_policy(paramiko.RejectPolicy())
        conn_kwargs = {
            "hostname": self.host,
            "port": self.port,
            "username": uid,
            "allow_agent": False,
            "look_for_keys": False
        }
        if ud.credential_type == 'key':
            conn_kwargs["key_filename"] = ud.private_key_path
        else:
            conn_kwargs["password"] = ud.password

        c.connect(**conn_kwargs)
        return c

    @property
    def port(self) -> int:
        if self._socket is None:
            raise AttributeError("Server not running")
        return self._socket.getsockname()[1]

    @property
    def users(self):
        return self._userdata.keys()
