import collections.abc
import errno
import logging
import os
import selectors
import socket
import subprocess
import threading
from queue import Queue

import paramiko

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


class Handler(paramiko.ServerInterface):
    log = logging.getLogger(__name__)

    def __init__(self, server, client_conn):
        self.server = server
        self.thread = None
        self.command_queues = {}
        self.forward_sockets = {}
        client, _ = client_conn
        self.transport = t = paramiko.Transport(client)
        t.add_server_key(paramiko.RSAKey(filename=SERVER_KEY_PATH))
        t.set_subsystem_handler("sftp", sftp.SFTPServer)

    def run(self):
        try:
            self.transport.start_server(server=self)
            while True:
                channel = self.transport.accept()
                if channel is None:
                    break
                t = threading.Thread(target=self.handle_client, args=(channel,))
                t.daemon = True
                t.start()
        finally:
            self.transport.close()
            for connection in list(self.forward_sockets.values()):
                connection.close()
            self.forward_sockets.clear()

    def handle_client(self, channel):
        try:
            destination = self.forward_sockets.pop(channel.get_id(), None)
            if destination is not None:
                self.forward(channel, destination)
                return
            command = self.command_queues[channel.get_id()].get(block=True)
            self.log.debug("Executing %s", command)
            if isinstance(command, bytes):
                command = command.decode("utf-8")
            with subprocess.Popen(command, shell=True,
                                  stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as p:
                StreamTransfer(channel, p).run()
                if p.returncode is None:
                    p.wait()
                channel.send_exit_status(p.returncode)
        except Exception:
            self.log.error("Error handling client (channel: %s)", channel,
                           exc_info=True)
        finally:
            try:
                channel.close()
            except EOFError:
                self.log.debug("Tried to close already closed channel")

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        try:
            connection = socket.create_connection(destination, timeout=5)
        except OSError:
            return paramiko.OPEN_FAILED_CONNECT_FAILED
        self.forward_sockets[chanid] = connection
        return paramiko.OPEN_SUCCEEDED

    def forward(self, channel, destination):
        def abort():
            channel.close()
            try:
                destination.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def copy(source, target):
            try:
                while self.transport.is_active() and not channel.closed:
                    try:
                        data = source.recv(32768)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    pending = memoryview(data)
                    while pending and self.transport.is_active() and not channel.closed:
                        try:
                            sent = target.send(pending)
                        except socket.timeout:
                            continue
                        if not sent:
                            abort()
                            return
                        pending = pending[sent:]
            except (OSError, EOFError):
                abort()
            finally:
                try:
                    target.shutdown(socket.SHUT_WR)
                except (OSError, EOFError):
                    pass

        destination.settimeout(0.5)
        channel.settimeout(0.5)
        reader = threading.Thread(target=copy, args=(channel, destination), daemon=True)
        reader.start()
        try:
            copy(destination, channel)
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
        self.command_queues[channel.get_id()].put(command)
        return True

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            self.command_queues.setdefault(chanid, Queue())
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
        self._thread: threading.Thread | None = None
        self._userdata = {}
        self._users_cached = None
        for uid, credential in users.items():
            user_data = UserData(credential)
            self._userdata[uid] = user_data


    @property
    def _users(self):
        if self._users_cached is None:
            self._users_cached = {
                k:(ud.private_key_path, ud.public_key)
                for k, ud in self._userdata.items() if ud.credential_type == 'key'
            }
        return self._users_cached

    @_users.setter
    def _users(self, value):
        # Questionable, but backwards compatible if someone ever set
        # this directly. Obviously only supports using private keys.
        self._users_cached = None
        self._userdata = {}
        for uid, data in value.items():
            private_key_path, public_key = data
            self._userdata[uid] = UserData(
                private_key_path,
                public_key=public_key
            )


    def add_user(self, uid: str, private_key_path: str, keytype: str="ssh-rsa") -> None:
        user_data = UserData({
            "type": "key",
            "private_key_path": private_key_path,
            "key_type": keytype,
        })
        self._users_cached = None # invalidate cache
        self._userdata[uid] = user_data

    def __enter__(self) -> "Server":
        self._socket = s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind((self.host, 0))
        s.listen(5)
        self._thread = t = threading.Thread(target=self._run)
        t.daemon = True
        t.start()
        return self

    def _run(self):
        sock = self._socket
        try:
            selector = selectors.DefaultSelector()
            selector.register(sock, selectors.EVENT_READ)
        except (OSError, ValueError):
            return
        while self._socket is sock and sock.fileno() > 0:
            self.log.debug("Waiting for incoming connections ...")
            try:
                events = selector.select(timeout=1.0)
            except (OSError, ValueError):
                break
            if events:
                try:
                    conn, addr = sock.accept()
                except ConnectionAbortedError:
                    # FreeBSD reports this when the client is already gone, and
                    # also once __exit__() has shut the socket down.
                    continue
                except OSError as ex:
                    if ex.errno in (errno.EBADF, errno.EINVAL, 10038, 10022):
                        break
                    raise
                self.log.debug("... got connection %s from %s", conn, addr)
                handler = self.handler_cls(self, (conn, addr))
                t = threading.Thread(target=handler.run)
                t.daemon = True
                t.start()
        try:
            selector.close()
        except (OSError, ValueError):
            pass
        # On FreeBSD shutdown() fails for a listening socket, and __exit__()
        # then skips close().
        sock.close()

    def __exit__(self, *exc_info) -> None:
        if self._socket is not None:
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
                self._socket.close()
            except Exception:
                pass
        self._socket = None
        self._thread = None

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
            raise RuntimeError("Server not running")
        return self._socket.getsockname()[1]

    @property
    def users(self):
        return self._userdata.keys()
