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
