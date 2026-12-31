import errno
import io
import random
import selectors
import string
import sys
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import mockssh.server as server_module
import mockssh.streaming as streaming_module

from mockssh.server import Handler, Server
from mockssh.streaming import Stream, StreamTransfer

# An exception that escapes a server thread must fail the test
pytestmark = pytest.mark.filterwarnings(
    'error::pytest.PytestUnhandledThreadExceptionWarning')


def first_user(server: Server) -> str:
    return next(iter(server.users))


def random_string() -> str:
    return "".join(random.choice(string.ascii_letters) for _ in range(20))


def _cat_command(stderr=False):
    if sys.platform == "win32":
        script = os.path.join(os.path.dirname(__file__), "_cat.py")
        cmd = f'"{sys.executable}" "{script}"'
        if stderr:
            cmd += " --stderr"
        return cmd
    else:
        if stderr:
            return "cat 1>&2"
        return "cat"


def streaming_test(server: Server, command: str, tested_fd: int, number_of_inputs: int=1):
    with server.client(first_user(server)) as c:
        fds = stdin, stdout, stderr = c.exec_command(command)
        for i in range(number_of_inputs):
            channel_input = random_string() + "\n"
            stdin.write(channel_input)
            channel_output = fds[tested_fd].readline()
            assert channel_output == channel_input


def test_stdin_to_stdout(server: Server):
    return streaming_test(server, _cat_command(), 1)


def test_stdin_to_stderr(server: Server):
    streaming_test(server, _cat_command(stderr=True), 2)


def test_streaming_output(server: Server):
    streaming_test(server, _cat_command(), 1, 100)


@pytest.fixture
def child_processes(monkeypatch):
    processes = []

    def popen(*args, **kwargs):
        process = subprocess.Popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(server_module, 'subprocess',
                        SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE))
    yield processes
    for process in processes:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if process.stdin and not process.stdin.closed:
            process.stdin.close()


@pytest.mark.parametrize('payload', [b'', b'no trailing newline', b'line\n' * 25000],
                         ids=['empty', 'unterminated', 'large'])
@pytest.mark.parametrize('stderr_output', [False, True])
def test_stdin_eof(server, child_processes, payload, stderr_output):
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(
            _cat_command(stderr=stderr_output), timeout=5)
        stdin.write(payload)
        stdin.flush()
        stdin.channel.shutdown_write()
        assert stdout.read() == (b'' if stderr_output else payload)
        assert stderr.read() == (payload if stderr_output else b'')
        assert stdout.channel.recv_exit_status() == 0


@pytest.mark.skipif(shutil.which('ssh') is None or sys.platform == 'win32',
                    reason='requires a POSIX OpenSSH client')
def test_openssh_stdin_eof(server, user_key_path, tmp_path, child_processes):
    key = tmp_path / 'key'
    shutil.copyfile(user_key_path, key)
    key.chmod(0o600)
    known_hosts = tmp_path / 'known_hosts'
    public_key = Path(server_module.SERVER_KEY_PATH + '.pub').read_text()
    known_hosts.write_text(f'[{server.host}]:{server.port} {public_key}')
    payload = b'input without a final newline'
    result = subprocess.run([
        'ssh', '-F', os.devnull, '-i', str(key), '-p', str(server.port),
        '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
        # OpenSSH 10.1 warns when Paramiko lacks post-quantum key exchange
        '-o', 'LogLevel=ERROR',
        '-o', 'StrictHostKeyChecking=yes',
        '-o', 'UserKnownHostsFile=' + str(known_hosts),
        '-o', 'GlobalKnownHostsFile=' + os.devnull,
        first_user(server) + '@' + server.host, 'cat; exit 7',
    ], input=payload, capture_output=True, timeout=5)
    assert result.returncode == 7, result.stderr
    assert result.stdout == payload
    assert result.stderr == b''


@pytest.mark.parametrize('stderr_output', [False, True])
def test_unterminated_output_before_stdin_eof(server, child_processes, tmp_path,
                                            stderr_output):
    script = tmp_path / 'partial_output.py'
    script.write_text(
        'import sys\n'
        f'output = sys.{"stderr" if stderr_output else "stdout"}.buffer\n'
        'output.write(b"ready")\n'
        'output.flush()\n'
        'sys.stdin.buffer.read()\n'
        'output.write(b"done")\n'
        'output.flush()\n')
    command = f'"{sys.executable}" -u "{script}"'
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=5)
        output = stderr if stderr_output else stdout
        assert output.read(5) == b'ready'
        stdin.channel.shutdown_write()
        assert output.read() == b'done'
        assert (stdout if stderr_output else stderr).read() == b''
        assert stdout.channel.recv_exit_status() == 0


def wait_for_child(child_processes, timeout=5):
    deadline = time.monotonic() + timeout
    while not child_processes and time.monotonic() < deadline:
        time.sleep(0.01)
    assert child_processes, 'the server did not start the command'
    return child_processes[0]


def assert_threads_end(allowed, timeout=3):
    deadline = time.monotonic() + timeout
    while set(threading.enumerate()) - allowed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not set(threading.enumerate()) - allowed


def _script_command(tmp_path, source):
    script = tmp_path / 'command.py'
    script.write_text(source)
    # Without exec, killing the process on failure would only kill the shell
    prefix = '' if sys.platform == 'win32' else 'exec '
    return f'{prefix}"{sys.executable}" -u "{script}"'


def test_output_larger_than_input(server, child_processes, tmp_path):
    command = _script_command(
        tmp_path,
        'import sys\n'
        'while True:\n'
        '    data = sys.stdin.buffer.read(1024)\n'
        '    if not data:\n'
        '        break\n'
        '    sys.stdout.buffer.write(data * 8)\n')
    payload = bytes(range(256)) * 1024
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=10)

        def send():
            stdin.write(payload)
            stdin.channel.shutdown_write()

        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        expected = b''.join(payload[i:i + 1024] * 8
                            for i in range(0, len(payload), 1024))
        assert stdout.read() == expected
        assert stderr.read() == b''
        assert stdout.channel.recv_exit_status() == 0
        sender.join(timeout=5)
        assert not sender.is_alive()


@pytest.mark.parametrize('close_stdin', [False, True])
def test_exit_with_pending_input(server, child_processes, tmp_path, close_stdin):
    command = _script_command(
        tmp_path,
        'import os, sys, time\n'
        + ('os.close(0)\n' if close_stdin else '') +
        'os.write(1, b"ready")\n'
        'time.sleep(0.5)\n'
        'os.write(1, b"done")\n'
        'os._exit(3)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=10)
        assert stdout.read(5) == b'ready'
        # More than a pipe holds, and no EOF, so input is still pending at exit
        stdin.write(b'x' * 1024 * 1024)
        assert stdout.read() == b'done'
        assert stderr.read() == b''
        assert stdout.channel.recv_exit_status() == 3


# cmd.exe keeps its own streams open, whatever the command does with them
requires_posix_shell = pytest.mark.skipif(sys.platform == 'win32',
                                          reason='requires a POSIX shell')


def _sleep_command(tmp_path):
    if sys.platform == 'win32':
        return _script_command(tmp_path, 'import sys, time\n'
                                         'time.sleep(1)\n'
                                         'sys.exit(7)\n')
    return 'sleep 1; exit 7'


@pytest.mark.parametrize('redirect, stdin_state', [
    ('', 'open'),
    ('', 'eof'),
    ('', 'pending'),
    pytest.param('exec >&- 2>&-; ', 'open', marks=requires_posix_shell),
    pytest.param('exec >&- 2>&-; ', 'eof', marks=requires_posix_shell),
    pytest.param('exec <&- >&- 2>&-; ', 'pending', marks=requires_posix_shell),
])
def test_idle_command_does_not_use_cpu(server, child_processes, tmp_path,
                                       redirect, stdin_state):
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(
            redirect + _sleep_command(tmp_path), timeout=10)
        if stdin_state == 'eof':
            stdin.channel.shutdown_write()
        elif stdin_state == 'pending':
            # More than a pipe holds, so some of it stays unwritten
            stdin.write(b'x' * 1024 * 1024)
        cpu_start = time.process_time()
        # Unlike recv_exit_status(), this cannot hang the test run
        assert stdout.channel.status_event.wait(timeout=10)
        cpu_used = time.process_time() - cpu_start
        assert stdout.channel.recv_exit_status() == 7
        # A busy loop uses about a second, waiting only a few milliseconds
        assert cpu_used < 0.5


@pytest.mark.parametrize('stderr_output', [False, True])
def test_slow_reader(server, child_processes, tmp_path, stderr_output):
    # Much more than the default SSH window
    size = 8 * 1024 * 1024
    command = _script_command(
        tmp_path,
        'import sys\n'
        f'output = sys.{"stderr" if stderr_output else "stdout"}.buffer\n'
        f'output.write(b"y" * {size})\n'
        'output.flush()\n'
        'sys.exit(3)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=10)
        time.sleep(2)
        output = (stderr if stderr_output else stdout).read()
        assert len(output) == size
        assert (stdout if stderr_output else stderr).read() == b''
        assert stdout.channel.status_event.wait(timeout=10)
        assert stdout.channel.recv_exit_status() == 3


@pytest.mark.parametrize('output_delay, input_delay', [(0, 0), (1, 0), (0, 1)])
def test_large_input_and_output(server, child_processes, tmp_path,
                                output_delay, input_delay):
    # More than the default SSH window in both directions
    size = 5 * 1024 * 1024
    command = _script_command(
        tmp_path,
        'import sys, threading, time\n'
        'received = []\n'
        'reader = threading.Thread(\n'
        '    target=lambda: received.append(len(sys.stdin.buffer.read())))\n'
        'reader.start()\n'
        f'time.sleep({output_delay})\n'
        f'sys.stdout.buffer.write(b"y" * {size})\n'
        'sys.stdout.buffer.flush()\n'
        'reader.join()\n'
        f'sys.exit(3 if received == [{size}] else 4)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=10)
        time.sleep(input_delay)
        # Nothing reads the output until all the input is sent
        stdin.write(b'x' * size)
        stdin.channel.shutdown_write()
        assert len(stdout.read()) == size
        assert stderr.read() == b''
        assert stdout.channel.status_event.wait(timeout=10)
        assert stdout.channel.recv_exit_status() == 3


@pytest.mark.skipif(sys.platform != 'win32',
                    reason='only Windows waits for background processes')
def test_large_input_after_exit(server, child_processes, tmp_path):
    # The background process keeps the channel open, but nothing reads stdin
    size = 5 * 1024 * 1024
    child = (f'import sys, time; time.sleep(1); '
             f'sys.stdout.buffer.write(b"y" * {size})')
    command = _script_command(
        tmp_path,
        'import subprocess, sys\n'
        f'subprocess.Popen([sys.executable, "-c", {child!r}],\n'
        '                 stdin=subprocess.DEVNULL)\n'
        'sys.exit(3)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=10)
        # Nothing reads the output until all the input is sent
        stdin.write(b'x' * size)
        assert len(stdout.read()) == size
        assert stderr.read() == b''
        assert stdout.channel.status_event.wait(timeout=10)
        assert stdout.channel.recv_exit_status() == 3


def test_disconnect_during_output_ends_command(server, child_processes,
                                               tmp_path, caplog):
    threads = set(threading.enumerate())
    command = _script_command(
        tmp_path,
        'import os\n'
        'while True:\n'
        '    os.write(1, b"y" * 1024)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=10)
        assert stdout.read(5) == b'yyyyy'
    wait_for_child(child_processes).wait(timeout=5)
    assert_threads_end(threads)
    assert 'Error handling client' in caplog.text


@requires_posix_shell
@pytest.mark.parametrize('output_delay, input_delay', [(0, 0), (1, 0), (0, 0.5)])
def test_large_input_and_output_after_stdin_closed(server, child_processes,
                                                   tmp_path, output_delay,
                                                   input_delay):
    # More than the default SSH window in both directions
    size = 5 * 1024 * 1024
    command = _script_command(
        tmp_path,
        'import os, sys, time\n'
        'os.close(0)\n'
        'os.write(1, b"ready")\n'
        f'time.sleep({output_delay})\n'
        f'sys.stdout.buffer.write(b"y" * {size})\n'
        'sys.stdout.buffer.flush()\n'
        'os._exit(3)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=10)
        assert stdout.read(5) == b'ready'
        time.sleep(input_delay)
        # Nothing reads the output until all the input is sent
        stdin.write(b'x' * size)
        assert stdout.read() == b'y' * size
        assert stderr.read() == b''
        assert stdout.channel.recv_exit_status() == 3


def test_exit_during_input_keeps_connection(server, child_processes):
    command = ('echo done& exit 7' if sys.platform == 'win32' else
               'exec <&-; sleep 0.02; echo done; exit 7')

    def send(channel):
        try:
            while True:
                channel.sendall(b'x' * 50)
        except OSError:
            pass  # The channel is closed when the command exits

    with server.client(first_user(server)) as client:
        for _ in range(40):
            stdin, stdout, stderr = client.exec_command(command, timeout=10)
            sender = threading.Thread(target=send, args=(stdin.channel,),
                                      daemon=True)
            sender.start()
            assert stdout.read().rstrip() == b'done'
            assert stdout.channel.status_event.wait(timeout=10)
            assert stdout.channel.recv_exit_status() == 7
            sender.join(timeout=10)
            assert not sender.is_alive()


def test_background_process_keeps_stdin_open(server, child_processes, tmp_path):
    threads = set(threading.enumerate())
    command = _script_command(
        tmp_path,
        'import os, subprocess, sys, time\n'
        'subprocess.Popen(\n'
        '    [sys.executable, "-c", "import time; time.sleep(15)"],\n'
        '    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
        'time.sleep(0.3)\n'
        'os.write(1, b"done")\n'
        'os._exit(7)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=5)
        # More than a pipe holds, so writing it blocks
        stdin.write(b'x' * 1024 * 1024)
        assert stdout.read() == b'done'
        assert stdout.channel.status_event.wait(timeout=3)
        assert stdout.channel.recv_exit_status() == 7
    assert_threads_end(threads)


def test_disconnect_with_pending_input_does_not_use_cpu(server, child_processes,
                                                        tmp_path):
    threads = set(threading.enumerate())
    redirect = '' if sys.platform == 'win32' else 'exec <&- >&- 2>&-; '
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(
            redirect + _sleep_command(tmp_path), timeout=10)
        stdin.write(b'x' * 1024 * 1024)
        # The client could otherwise disconnect before the command starts
        child = wait_for_child(child_processes)
    cpu_start = time.process_time()
    child.wait(timeout=10)
    assert time.process_time() - cpu_start < 0.5
    assert_threads_end(threads)


def raise_too_many_files(*args, **kwargs):
    raise OSError(errno.EMFILE, 'Too many open files')


def fail_thread_start(number):
    """Return a Thread class whose start() fails from the given call on."""
    calls = iter(range(1, 100))

    class FailingThread(threading.Thread):
        def start(self):
            if next(calls) >= number:
                raise RuntimeError("can't start new thread")
            super().start()

    return FailingThread


posix_only = pytest.mark.skipif(sys.platform == 'win32',
                                reason='tests the POSIX path')
windows_only = pytest.mark.skipif(sys.platform != 'win32',
                                  reason='tests the Windows path')


@pytest.mark.parametrize('name, replacement', [
    pytest.param('PipeWriter', raise_too_many_files, marks=posix_only),
    ('Thread', 1),
    pytest.param('Thread', 2, marks=windows_only),
    pytest.param('selectors',
                 SimpleNamespace(DefaultSelector=raise_too_many_files),
                 marks=posix_only),
], ids=['writer', 'input-thread', 'output-thread', 'selector'])
def test_server_error_ends_command_waiting_for_input(
        server, child_processes, monkeypatch, name, replacement):
    if name == 'Thread':
        name = 'threading'
        replacement = SimpleNamespace(Event=threading.Event,
                                      Lock=threading.Lock,
                                      Thread=fail_thread_start(replacement))
    monkeypatch.setattr(streaming_module, name, replacement)
    threads = set(threading.enumerate())
    with server.client(first_user(server)) as client:
        # Keep stdin open: only the server can end the command
        stdin, stdout, stderr = client.exec_command(_cat_command(), timeout=5)
        assert stdout.read() == b''
        assert wait_for_child(child_processes).wait(timeout=5) == 0
    assert_threads_end(threads)


def own_handler(transfer=StreamTransfer, finish=lambda process: None, **options):
    """Return a Handler with its own handle_client(), as written for 0.9.1."""

    class OwnHandler(Handler):
        def handle_client(self, channel):
            try:
                command = self.command_queues[channel.chanid].get(block=True)
                process = subprocess.Popen(command.decode(), shell=True,
                                           stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, **options)
                transfer(channel, process).run()
                process.wait()
                finish(process)
                try:
                    channel.send_exit_status(process.returncode)
                except EOFError:
                    pass
            finally:
                try:
                    channel.close()
                except EOFError:
                    pass

    return OwnHandler


def test_own_handler_closes_pipes(server, monkeypatch):
    def finish(process):
        process.stdin.close()
        process.stdout.close()
        process.stderr.close()

    monkeypatch.setattr(server, 'handler_cls', own_handler(finish=finish))
    with server.client(first_user(server)) as client:
        _, stdout, _ = client.exec_command('echo hi', timeout=10)
        assert stdout.read().strip() == b'hi'
        assert stdout.channel.recv_exit_status() == 0


@pytest.mark.parametrize('options', [{'bufsize': 0}, {'text': True}],
                         ids=['unbuffered', 'text'])
def test_own_handler_with_other_pipes(server, monkeypatch, tmp_path, options):
    monkeypatch.setattr(server, 'handler_cls', own_handler(**options))
    command = _script_command(
        tmp_path,
        'import sys\n'
        'print("one")\n'
        'print("two")\n'
        'print("error", file=sys.stderr)\n'
        'print(sys.stdin.readline().strip())\n'
        'sys.exit(3)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, stderr = client.exec_command(command, timeout=10)
        stdin.write('three\n')
        assert stdout.read().split() == [b'one', b'two', b'three']
        assert stderr.read().strip() == b'error'
        assert stdout.channel.recv_exit_status() == 3


def test_stdin_is_closed_once(server, monkeypatch):
    # The input thread and the handler both close it. The second time, the
    # descriptor may already belong to somebody else.
    closed = []

    class Stdin:
        def __init__(self, stdin):
            self.stdin = stdin

        def __getattr__(self, name):
            return getattr(self.stdin, name)

        def close(self):
            if not self.stdin.closed:
                closed.append(threading.current_thread())
            self.stdin.close()

    class Recording(StreamTransfer):
        def __init__(self, ssh_channel, process):
            process.stdin = Stdin(process.stdin)
            super().__init__(ssh_channel, process)

    def finish(process):
        process.stdin.close()
        assert process.stdin.closed

    monkeypatch.setattr(server, 'handler_cls', own_handler(Recording, finish))
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command(_cat_command(), timeout=10)
        stdin.write('hi')
        stdin.channel.shutdown_write()
        assert stdout.read() == b'hi'
        assert stdout.channel.recv_exit_status() == 0
    assert len(closed) == 1


@pytest.fixture
def pipe():
    if sys.platform == 'win32':
        pytest.skip('tests the POSIX path')
    read_end, write_end = os.pipe()
    with os.fdopen(read_end, 'rb') as reader:
        with os.fdopen(write_end, 'wb', buffering=0) as writer:
            yield reader, writer


def test_no_write_after_close(pipe):
    # The descriptor may belong to another file then
    reader, stdin = pipe
    writer = streaming_module.PipeWriter(stdin, 0.01)
    results = []
    thread = threading.Thread(
        target=lambda: results.append(writer.write(b'x' * 1024 * 1024)))
    thread.start()
    assert reader.read(1) == b'x'
    writer.close()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert results == [False]
    assert writer.write(b'more') is False
    writer.close()


def test_close_during_write(pipe, monkeypatch):
    # close() gives up while a write takes long. The write then closes it.
    reader, stdin = pipe
    writer = streaming_module.PipeWriter(stdin, 0.01)
    os_write = os.write

    def slow_write(fd, data):
        if fd == writer.fileno():
            writer.close()
        return os_write(fd, data)

    monkeypatch.setattr(os, 'write', slow_write)
    writer.write(b'x')
    assert stdin.closed
    assert reader.read() == b'x'


def test_stream_with_flush():
    source, written, flushed = [b'a', b'b', b''], [], []
    stream = Stream(None, lambda: source.pop(0), written.append,
                    lambda: flushed.append(True))
    stream.drain()
    assert written == [b'a', b'b']
    assert flushed == [True, True]


def test_call_forms_of_0_9_1(tmp_path):
    with open(tmp_path / 'output', 'w+b') as f:
        f.write(b'one\n')
        f.seek(0)
        written = []
        # Called on the class
        StreamTransfer.process_to_ssh(f, written.append).drain()
        assert written == [b'one\n']
    ready = [(SimpleNamespace(data='stream'), None)]
    selector = SimpleNamespace(select=lambda timeout: ready)
    assert list(StreamTransfer.ready_streams(selector)) == ['stream']


def test_transfer_subclass_changes_input_and_output(server, monkeypatch):
    flushed = []

    class Changed(StreamTransfer):
        def ssh_to_process(self, channel, process_stream):
            stream = super().ssh_to_process(channel, process_stream)
            write = stream.write

            def write_upper(data):
                write(data.upper())  # Returns None

            stream.write = write_upper
            stream.flush = lambda: flushed.append(True)
            return stream

        @staticmethod
        def process_to_ssh(process_stream, write_func):
            return StreamTransfer.process_to_ssh(
                process_stream, lambda data: write_func(b'<' + data))

    monkeypatch.setattr(server, 'handler_cls', own_handler(Changed))
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command(_cat_command(), timeout=10)
        stdin.write('hi')
        stdin.channel.shutdown_write()
        assert stdout.read() == b'<HI'
    assert flushed


def test_line_is_sent_in_one_piece(server, monkeypatch, tmp_path):
    sent = []

    class Recording(StreamTransfer):
        def __init__(self, ssh_channel, process):
            # Wait for the whole line, which fits in the pipe
            process.wait()
            sendall = ssh_channel.sendall

            def record(data):
                sent.append(len(data))
                sendall(data)

            ssh_channel.sendall = record
            super().__init__(ssh_channel, process)

    monkeypatch.setattr(server, 'handler_cls', own_handler(Recording))
    size = 3000  # Windows pipes hold 4 KB
    command = _script_command(
        tmp_path, f'import os; os.write(1, b"x" * {size - 1} + b"\\n")\n')
    with server.client(first_user(server)) as client:
        _, stdout, _ = client.exec_command(command, timeout=10)
        assert len(stdout.read()) == size
    assert [n for n in sent if n] == [size]


@pytest.mark.parametrize('name', ['BUFFER_SIZE', 'OUTPUT_BUFFER_SIZE'])
def test_buffer_size_of_subclass(server, monkeypatch, name):
    sizes = []

    class Small(StreamTransfer):
        def ssh_to_process(self, channel, process_stream):
            return super().ssh_to_process(self.record(channel), process_stream)

        def record(self, channel):
            def recv(size):
                sizes.append(size)
                return channel.recv(size)
            return SimpleNamespace(recv=recv)

    monkeypatch.setattr(Small, name, 7)
    pieces = []

    class Recording(Small):
        def __init__(self, ssh_channel, process):
            sendall = ssh_channel.sendall

            def record(data):
                pieces.append(len(data))
                sendall(data)

            ssh_channel.sendall = record
            super().__init__(ssh_channel, process)

    monkeypatch.setattr(server, 'handler_cls', own_handler(Recording))
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command(_cat_command(), timeout=10)
        stdin.write(b'x' * 20 + b'\n')
        stdin.channel.shutdown_write()
        assert stdout.read() == b'x' * 20 + b'\n'
    # As in 0.9.1, BUFFER_SIZE is only for input
    if name == 'BUFFER_SIZE':
        assert max(sizes) == 7
    else:
        assert max(pieces) == 7
        assert max(sizes) == 1024


def test_input_written_to_process_stdin(server, monkeypatch, tmp_path):
    # In 0.9.1 this was the object that ssh_to_process() gets
    size = 1000000

    class OwnInput(StreamTransfer):
        def ssh_to_process(self, channel, process_stream):
            assert process_stream is self.process.stdin
            assert process_stream.fileno() >= 0
            return Stream(channel, lambda: channel.recv(1024),
                          lambda data: self.process.stdin.write(data),
                          lambda: self.process.stdin.flush())

    monkeypatch.setattr(server, 'handler_cls', own_handler(OwnInput))
    command = _script_command(
        tmp_path,
        'import sys, time\n'
        'time.sleep(0.3)\n'
        f'print(len(sys.stdin.buffer.read({size})))\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command(command, timeout=20)
        stdin.write(b'x' * size)
        assert int(stdout.read()) == size
        assert stdout.channel.recv_exit_status() == 0


def test_input_written_before_run(server, monkeypatch):
    class Greeting(StreamTransfer):
        def __init__(self, ssh_channel, process):
            process.stdin.write(b'before ')  # Not flushed
            super().__init__(ssh_channel, process)
            process.stdin.write(b'between ')

    monkeypatch.setattr(server, 'handler_cls', own_handler(Greeting))
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command(_cat_command(), timeout=10)
        stdin.write('after')
        stdin.channel.shutdown_write()
        assert stdout.read() == b'before between after'


def test_input_closed_before_run(server, monkeypatch):
    # An empty input. What the client sends is discarded.
    class Empty(StreamTransfer):
        def __init__(self, ssh_channel, process):
            process.stdin.close()
            super().__init__(ssh_channel, process)

    monkeypatch.setattr(server, 'handler_cls', own_handler(Empty))
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command(_cat_command(), timeout=10)
        try:
            stdin.write('ignored')
        except OSError:
            pass  # The command has ended already
        assert stdout.read() == b''
        assert stdout.channel.recv_exit_status() == 0


def test_ready_streams_without_timeout(server, monkeypatch):
    if sys.platform == 'win32':
        pytest.skip('tests the POSIX path')

    class Old(StreamTransfer):
        @staticmethod
        def ready_streams(selector):
            return [key.data for key, _ in selector.select(timeout=-1)]

    monkeypatch.setattr(server, 'handler_cls', own_handler(Old))
    with server.client(first_user(server)) as client:
        _, stdout, _ = client.exec_command('echo hi; exit 3', timeout=10)
        assert stdout.read() == b'hi\n'
        assert stdout.channel.recv_exit_status() == 3


def test_run_of_0_9_1(server, monkeypatch):
    # Not supported, so its commands get no input. Input that is sent anyway
    # must not hold up the output, the exit status or the connection.
    if sys.platform == 'win32':
        pytest.skip('0.9.1 did not support Windows')

    class Old(StreamTransfer):
        def run(self):
            with selectors.DefaultSelector() as selector:
                for stream in self.streams:
                    selector.register(stream.fd, selectors.EVENT_READ,
                                      data=stream)
                self.transfer(selector)
                self.drain(selector)

    monkeypatch.setattr(server, 'handler_cls', own_handler(Old))
    size = 2 * 1024 * 1024
    with server.client(first_user(server)) as client:
        for unread in (0, 192 * 1024, 192 * 1024, 0):
            stdin, stdout, stderr = client.exec_command(
                f'echo ready; sleep 0.3; head -c {size} /dev/zero; '
                'echo error >&2; exit 3', timeout=10)
            assert stdout.readline() == 'ready\n'
            stdin.write(b'x' * unread)
            assert len(stdout.read()) == size
            assert stderr.read() == b'error\n'
            assert stdout.channel.recv_exit_status() == 3


def test_output_without_descriptor():
    written = []
    StreamTransfer.process_to_ssh(io.BytesIO(b'text'), written.append).drain()
    assert written == [b'text']


def test_input_after_write_error(server, monkeypatch, tmp_path):
    # More than the SSH window, and nothing reads the output until it is sent
    size = 5 * 1024 * 1024

    class Broken(StreamTransfer):
        def ssh_to_process(self, channel, process_stream):
            def write(data):
                raise OSError(errno.ENOSPC, 'No space left on device')

            return Stream(channel, lambda: channel.recv(1024), write,
                          process_stream.flush)

    monkeypatch.setattr(server, 'handler_cls', own_handler(Broken))
    command = _script_command(
        tmp_path,
        'import sys, time\n'
        'print(len(sys.stdin.buffer.read()))\n'
        'sys.stdout.flush()\n'
        'time.sleep(3)\n')
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command(command, timeout=10)
        # Fails if the rest isn't read before the command ends
        stdin.write(b'x' * size)
        # The command got EOF
        assert int(stdout.read()) == 0
        assert stdout.channel.recv_exit_status() == 0


def test_stream_with_own_transfer(server, monkeypatch):
    class Doubled(Stream):
        def transfer(self):
            data = self.read()
            self.write(data * 2)
            self.flush()
            return data

    class Own(StreamTransfer):
        def ssh_to_process(self, channel, process_stream):
            return Doubled(channel, lambda: channel.recv(1024),
                           process_stream.write, process_stream.flush)

    monkeypatch.setattr(server, 'handler_cls', own_handler(Own))
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command(_cat_command(), timeout=10)
        stdin.write('hi')
        stdin.channel.shutdown_write()
        assert stdout.read() == b'hihi'


def test_text_input(server, monkeypatch):
    class Text(StreamTransfer):
        def ssh_to_process(self, channel, process_stream):
            return Stream(channel, lambda: channel.recv(1024).decode(),
                          process_stream.write, process_stream.flush)

    monkeypatch.setattr(server, 'handler_cls',
                        own_handler(Text, encoding='utf-8'))
    with server.client(first_user(server)) as client:
        stdin, stdout, _ = client.exec_command('sort', timeout=10)
        stdin.write('hi\n')
        stdin.channel.shutdown_write()
        assert stdout.read().split() == [b'hi']


@pytest.mark.parametrize('stage', ['exit-status', 'close'])
@pytest.mark.parametrize('exception', [EOFError, RuntimeError])
def test_own_handler_teardown_after_disconnect(monkeypatch, stage, exception):
    process = SimpleNamespace(wait=lambda: 0, returncode=0)
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: process)
    closed = []

    def status(value):
        if stage == 'exit-status':
            raise exception('transport unavailable')

    def close():
        closed.append(True)
        if stage == 'close':
            raise exception('transport unavailable')

    channel = SimpleNamespace(chanid=0, send_exit_status=status, close=close)
    handler_type = own_handler(
        transfer=lambda *args: SimpleNamespace(run=lambda: None))
    handler = handler_type.__new__(handler_type)
    handler.command_queues = {
        0: SimpleNamespace(get=lambda **kwargs: b'echo ok')}
    if exception is EOFError:
        handler.handle_client(channel)
    else:
        with pytest.raises(RuntimeError):
            handler.handle_client(channel)
    assert closed == [True]
