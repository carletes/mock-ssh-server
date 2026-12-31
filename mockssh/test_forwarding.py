import socket
import sys
import threading

import paramiko
import pytest


def test_forwarding_half_close(server):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    listener.settimeout(10)
    errors = []
    payload = bytes(range(256)) * 4096

    def target():
        try:
            with listener.accept()[0] as conn:
                conn.settimeout(10)
                data = bytearray()
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                assert bytes(data) == payload
                conn.sendall(bytes(data)[::-1])
        except Exception as error:
            errors.append(error)
        finally:
            listener.close()

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    with server.client(next(iter(server.users))) as client:
        with client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 12345)) as channel:
            channel.settimeout(10)
            channel.sendall(payload)
            channel.shutdown_write()
            received = bytearray()
            while True:
                chunk = channel.recv(65536)
                if not chunk:
                    break
                received.extend(chunk)
            assert bytes(received) == payload[::-1]
    worker.join(10)
    assert not worker.is_alive()
    assert not errors


def test_forwarding_connection_refused(server):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        destination = listener.getsockname()
    with server.client(next(iter(server.users))) as client:
        with pytest.raises(paramiko.ChannelException) as error:
            client.get_transport().open_channel('direct-tcpip', destination, ('127.0.0.1', 12345))
        assert error.value.code == paramiko.OPEN_FAILED_CONNECT_FAILED


def test_forwarding_client_disconnect_closes_destination(server):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(10)
        client = server.client(next(iter(server.users)))
        channel = client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 12345))
        with listener.accept()[0] as destination:
            destination.settimeout(10)
            client.close()
            assert destination.recv(1) == b''
        channel.close()


def test_forwarding_slow_reader(server):
    import time
    payload = b'output' * (1024 * 1024)
    errors = []
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(10)

        def target():
            try:
                with listener.accept()[0] as destination:
                    destination.settimeout(15)
                    destination.sendall(payload)
            except Exception as error:
                errors.append(error)

        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        with server.client(next(iter(server.users))) as client:
            with client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 12345)) as channel:
                channel.settimeout(15)
                channel.shutdown_write()
                time.sleep(1)
                received = bytearray()
                while True:
                    chunk = channel.recv(65536)
                    if not chunk:
                        break
                    received.extend(chunk)
                assert bytes(received) == payload
        worker.join(15)
        assert not worker.is_alive()
        assert not errors


def test_forwarding_destination_reset_stops_handler(server):
    import struct
    import sys
    from mockssh.server import Handler

    finished = threading.Event()

    class TrackingHandler(Handler):
        def forward(self, channel, destination):
            try:
                super().forward(channel, destination)
            finally:
                finished.set()

    server.handler_cls = TrackingHandler
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(10)
        with server.client(next(iter(server.users))) as client:
            with client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 12345)) as channel:
                channel.settimeout(10)
                destination = listener.accept()[0]
                destination.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('hh' if sys.platform == 'win32' else 'ii', 1, 0))
                destination.close()
                assert channel.recv(1) == b''
                assert finished.wait(5)
                assert client.get_transport().is_active()


def test_forwarding_destination_half_close_keeps_client_input_open(server):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(10)
        with server.client(next(iter(server.users))) as client:
            with client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 12345)) as channel:
                channel.settimeout(10)
                with listener.accept()[0] as destination:
                    destination.settimeout(10)
                    destination.sendall(b'response')
                    destination.shutdown(socket.SHUT_WR)
                    response = bytearray()
                    while True:
                        data = channel.recv(4096)
                        if not data:
                            break
                        response.extend(data)
                    assert bytes(response) == b'response'
                    channel.sendall(b'input after EOF')
                    channel.shutdown_write()
                    received = bytearray()
                    while True:
                        data = destination.recv(4096)
                        if not data:
                            break
                        received.extend(data)
                    assert bytes(received) == b'input after EOF'


@pytest.mark.parametrize('host', ['a' * 64 + '.example.com', 'a..b', 'bad\x00host'])
def test_forwarding_invalid_host_preserves_connection(server, host):
    with server.client(next(iter(server.users))) as client:
        with pytest.raises(paramiko.ChannelException):
            client.get_transport().open_channel('direct-tcpip', (host, 80), ('127.0.0.1', 1))
        assert client.exec_command('echo ok')[1].read().strip() == b'ok'


def test_forwarding_close_drains_received_upload(server):
    payload = b'x' * 100000
    for _ in range(20):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            listener.settimeout(10)
            with server.client(next(iter(server.users))) as client:
                channel = client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 1))
                with listener.accept()[0] as destination:
                    destination.settimeout(10)
                    channel.sendall(payload)
                    channel.close()
                    received = b''.join(iter(lambda: destination.recv(65536), b''))
            assert received == payload


def test_forwarding_out_of_range_port_preserves_connection(server):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        with server.client(next(iter(server.users))) as client:
            with pytest.raises(paramiko.ChannelException) as error:
                client.get_transport().open_channel('direct-tcpip', ('127.0.0.1', listener.getsockname()[1] + 65536), ('127.0.0.1', 1))
            assert error.value.code == paramiko.OPEN_FAILED_CONNECT_FAILED
            assert client.exec_command('echo ok')[1].read().strip() == b'ok'


@pytest.mark.skipif(sys.platform == 'win32', reason='Windows TCP reset may discard the early response')
def test_forwarding_early_response_survives_failed_upload(server):
    for _ in range(10):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            listener.settimeout(10)
            with server.client(next(iter(server.users))) as client:
                channel = client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 1))
                channel.settimeout(10)

                def upload():
                    try:
                        channel.sendall(b'x' * 4000000)
                    except (OSError, EOFError):
                        pass

                worker = threading.Thread(target=upload, daemon=True)
                worker.start()
                with listener.accept()[0] as destination:
                    destination.settimeout(10)
                    assert destination.recv(1) == b'x'
                    destination.sendall(b'HTTP/1.1 413 Payload Too Large\r\n\r\n')
                received = b''.join(iter(lambda: channel.recv(4096), b''))
                assert received == b'HTTP/1.1 413 Payload Too Large\r\n\r\n'
                channel.close()
                worker.join(10)
                assert not worker.is_alive()


def test_forwarding_disconnected_stalled_upload_stops_handler(server):
    import time
    from mockssh.server import Handler
    finished = threading.Event()

    class TrackingHandler(Handler):
        def forward(self, channel, destination):
            destination.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            try:
                super().forward(channel, destination)
            finally:
                finished.set()

    server.handler_cls = TrackingHandler
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(10)
        with server.client(next(iter(server.users))) as client:
            channel = client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 1))
            with listener.accept()[0]:
                def upload():
                    try:
                        channel.sendall(b'x' * 8000000)
                    except (OSError, EOFError):
                        pass

                worker = threading.Thread(target=upload, daemon=True)
                worker.start()
                time.sleep(1)
                client.close()
                assert finished.wait(10)
                worker.join(5)
                assert not worker.is_alive()


@pytest.mark.parametrize('close_transport', [False, True], ids=['channel-close', 'connection-close'])
def test_forwarding_reader_resumes_after_pre_disconnect_stall(server, close_transport):
    import time
    from mockssh.server import Handler

    class SmallSendBufferHandler(Handler):
        def forward(self, channel, destination):
            destination.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            super().forward(channel, destination)

    server.handler_cls = SmallSendBufferHandler
    payload = b'x' * 1900000
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(10)
        with server.client(next(iter(server.users))) as client:
            channel = client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 1))
            with listener.accept()[0] as destination:
                destination.settimeout(15)
                channel.sendall(payload)
                time.sleep(6)
                if close_transport:
                    client.close()
                else:
                    channel.close()
                time.sleep(1)
                received = bytearray()
                while True:
                    data = destination.recv(65536)
                    if not data:
                        break
                    received.extend(data)
                assert bytes(received) == payload


def test_forwarding_drain_clock_excludes_connected_stall(monkeypatch):
    from types import SimpleNamespace
    import mockssh.server as implementation
    now = [0.0]
    received = bytearray()

    class Channel:
        calls = 0

        @property
        def closed(self):
            return now[0] >= 6

        def settimeout(self, timeout):
            pass

        def recv(self, size):
            self.calls += 1
            return b'buffered upload' if self.calls == 1 else b''

        def shutdown_write(self):
            pass

    class Destination:
        def settimeout(self, timeout):
            pass

        def send(self, data):
            if now[0] < 7:
                now[0] += 0.5
                raise socket.timeout()
            received.extend(data)
            return len(data)

        def recv(self, size):
            return b''

        def shutdown(self, how):
            pass

        def close(self):
            pass

    monkeypatch.setattr(implementation.time, 'monotonic', lambda: now[0])
    handler = implementation.Handler.__new__(implementation.Handler)
    handler.transport = SimpleNamespace(is_active=lambda: True)
    handler.forward(Channel(), Destination())
    assert bytes(received) == b'buffered upload'


@pytest.mark.parametrize('custom_init', [False, True])
def test_forwarding_with_custom_handler(server, custom_init):
    from mockssh.server import Handler, SERVER_KEY_PATH
    commands = []

    class CustomHandler(Handler):
        def __init__(self, server, client_conn):
            if not custom_init:
                super().__init__(server, client_conn)
                return
            self.server = server
            self.command_queues = {}
            self.transport = paramiko.Transport(client_conn[0])
            self.transport.add_server_key(paramiko.RSAKey(filename=SERVER_KEY_PATH))
            self._hold_commands_until_reply()

        def handle_client(self, channel):
            commands.append(channel.chanid)
            super().handle_client(channel)

    server.handler_cls = CustomHandler
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(10)
        with server.client(next(iter(server.users))) as client:
            assert client.exec_command('echo ok')[1].read().strip() == b'ok'
            with client.get_transport().open_channel('direct-tcpip', listener.getsockname(), ('127.0.0.1', 1)) as channel:
                with listener.accept()[0] as destination:
                    destination.settimeout(10)
                    channel.sendall(b'forward')
                    assert destination.recv(7) == b'forward'
                    destination.sendall(b'response')
                    channel.settimeout(10)
                    assert channel.recv(8) == b'response'
            assert client.exec_command('echo after')[1].read().strip() == b'after'
    assert len(commands) == 2


def test_forwarding_maps_are_per_handler(monkeypatch):
    from mockssh import server as implementation
    connections = [socket.socket(), socket.socket()]
    monkeypatch.setattr(socket, 'create_connection', lambda *args, **kwargs: connections.pop(0))
    first = implementation.Handler.__new__(implementation.Handler)
    second = implementation.Handler.__new__(implementation.Handler)
    try:
        assert first.check_channel_direct_tcpip_request(1, None, ('localhost', 80)) == paramiko.OPEN_SUCCEEDED
        assert second.check_channel_direct_tcpip_request(1, None, ('localhost', 80)) == paramiko.OPEN_SUCCEEDED
        assert first.forward_sockets is not second.forward_sockets
        assert first.forward_sockets[1] is not second.forward_sockets[1]
        assert implementation.Handler.forward_sockets is None
    finally:
        for handler in [first, second]:
            for connection in (handler.forward_sockets or {}).values():
                connection.close()


def test_forwarding_socket_owned_before_delayed_thread_start(monkeypatch):
    from types import SimpleNamespace
    from mockssh import server as implementation
    destination = socket.socket()
    handler = implementation.Handler.__new__(implementation.Handler)
    handler.forward_sockets = {1: destination}
    handler.command_queues = {}
    accepted = iter([SimpleNamespace(get_id=lambda: 1), None])
    handler.transport = SimpleNamespace(start_server=lambda **kwargs: None,
                                        accept=lambda: next(accepted), close=lambda: None)
    started = []

    class DelayedThread:
        def __init__(self, target, args):
            self.target, self.args = target, args

        def start(self):
            started.append(self)

    monkeypatch.setattr(implementation, 'threading', SimpleNamespace(Thread=DelayedThread, RLock=threading.RLock, Lock=threading.Lock))
    handler.forward = lambda channel, connection: pytest.fail('must replace before late execution')
    try:
        handler.run()
        assert destination.fileno() >= 0
        assert not handler.forward_sockets
        handler.forward = lambda channel, connection: None
        started[0].args[0].close = lambda: None
        started[0].target(*started[0].args)
        assert destination.fileno() == -1
    finally:
        destination.close()


@pytest.mark.parametrize('stage', ['construct', 'start'])
def test_forwarding_thread_failure_releases_socket(monkeypatch, stage):
    from types import SimpleNamespace
    from mockssh import server as implementation
    destination = socket.socket()
    closed = []
    channel = SimpleNamespace(get_id=lambda: 1, close=lambda: closed.append(True))
    accepted = iter([channel, None])
    handler = implementation.Handler.__new__(implementation.Handler)
    handler.command_queues = {}
    handler.forward_sockets = {1: destination}
    handler.transport = SimpleNamespace(start_server=lambda **kwargs: None,
                                        accept=lambda: next(accepted), close=lambda: None)

    class FailedThread:
        def __init__(self, **kwargs):
            if stage == 'construct':
                raise RuntimeError('thread unavailable')

        def start(self):
            raise RuntimeError('thread unavailable')

    monkeypatch.setattr(implementation, 'threading', SimpleNamespace(Thread=FailedThread, RLock=threading.RLock, Lock=threading.Lock))
    try:
        with pytest.raises(RuntimeError, match='thread unavailable'):
            handler.run()
        assert destination.fileno() == -1
        assert closed == [True]
    finally:
        destination.close()


def test_forwarding_late_connection_is_closed_after_shutdown(monkeypatch):
    from types import SimpleNamespace
    from mockssh import server as implementation
    entered, release = threading.Event(), threading.Event()
    destination = socket.socket()
    results = []

    def connect(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return destination

    monkeypatch.setattr(socket, 'create_connection', connect)
    handler = implementation.Handler.__new__(implementation.Handler)
    handler.command_queues = {}
    handler.transport = SimpleNamespace(start_server=lambda **kwargs: None,
                                        accept=lambda: None, close=lambda: None)
    worker = threading.Thread(target=lambda: results.append(
        handler.check_channel_direct_tcpip_request(1, None, ('localhost', 80))))
    try:
        worker.start()
        assert entered.wait(5)
        handler.run()
        release.set()
        worker.join(5)
        assert not worker.is_alive()
        assert results == [paramiko.OPEN_FAILED_CONNECT_FAILED]
        assert destination.fileno() == -1
        assert not handler.forward_sockets
    finally:
        release.set()
        worker.join(5)
        destination.close()


def test_forwarding_channel_closes_when_destination_close_fails():
    from types import SimpleNamespace
    from mockssh.server import Handler
    closed = []

    def close_destination():
        raise OSError('close failed')

    handler = Handler.__new__(Handler)
    handler.forward = lambda *args: None
    with pytest.raises(OSError, match='close failed'):
        handler.handle_forward(SimpleNamespace(close=lambda: closed.append(True)),
                               SimpleNamespace(close=close_destination))
    assert closed == [True]
