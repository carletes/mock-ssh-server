import os
import socket
import sys
import threading
import selectors


class Stream:
    def __init__(self, fd, read, write, flush):
        self.fd = fd
        self.read = read
        self.write = write
        self.flush = flush

    def transfer(self):
        data = self.read()
        if not data:
            return data
        self.write(data)
        self.flush()
        return data

    def drain(self):
        while True:
            if not self.transfer():
                return


class SelectorStdinStream:
    """Copies SSH input to the command's stdin without ever blocking on it.

    Waits either for input or, while some of it is still unwritten, for room
    in the stdin pipe, so the caller stays free to read the command's output.
    """

    def __init__(self, selector, channel, stdin, buffer_size):
        self.selector = selector
        self.channel = channel
        self.stdin = stdin
        self.buffer_size = buffer_size
        self.pending = b""
        os.set_blocking(stdin.fileno(), False)
        self.watch(channel, selectors.EVENT_READ)

    def watch(self, fd, event):
        self.fd = fd
        self.selector.register(fd, event, data=self)

    def transfer(self):
        if not self.pending:
            self.pending = self.channel.recv(self.buffer_size)
            if not self.pending:
                self.stdin.close()
                return False
            self.selector.unregister(self.channel)
            try:
                self.watch(self.stdin, selectors.EVENT_WRITE)
            except BrokenPipeError:
                # kqueue on FreeBSD refuses a pipe that has no reader.
                self.discard_input()
            return True

        try:
            written = os.write(self.stdin.fileno(), self.pending)
        except BlockingIOError:
            return True
        except BrokenPipeError:
            self.discard_input()
            return False
        self.pending = self.pending[written:]
        if not self.pending:
            self.selector.unregister(self.stdin)
            self.watch(self.channel, selectors.EVENT_READ)
        return True

    def discard_input(self):
        """Keep reading SSH input after the command closed its stdin.

        Otherwise a client that sends all its input before reading any output
        could wait forever. This needs its own thread because the caller may
        be blocked sending output to that client. The thread ends at EOF or
        when the channel is closed, which happens once the command has exited.
        """
        def discard():
            while self.channel.recv(self.buffer_size):
                pass

        threading.Thread(target=discard, daemon=True).start()

    def drain(self):
        """Discard leftover input: the command has exited."""


class StreamTransfer:
    BUFFER_SIZE = 1024
    # How often to check for process exit while no stream is ready. Reaching
    # EOF on the output streams does not imply that the process has exited.
    POLL_INTERVAL = 0.01

    def __init__(self, ssh_channel, process):
        self.process = process
        self.streams = [
            self.ssh_to_process(ssh_channel, self.process.stdin),
            self.process_to_ssh(self.process.stdout, ssh_channel.sendall),
            self.process_to_ssh(self.process.stderr, ssh_channel.sendall_stderr),
        ]

    def ssh_to_process(self, channel, process_stream):
        return Stream(channel, lambda: channel.recv(self.BUFFER_SIZE),
                      process_stream.write, process_stream.flush)

    def process_to_ssh(self, process_stream, write_func):
        return Stream(process_stream,
                      lambda: process_stream.read1(self.BUFFER_SIZE),
                      write_func, lambda: None)

    def run(self):
        if sys.platform == "win32":
            self._run_with_threads()
        else:
            self._run_with_selectors()

    def _run_with_selectors(self):
        with selectors.DefaultSelector() as selector:
            SelectorStdinStream(selector, self.streams[0].fd,
                                self.process.stdin, self.BUFFER_SIZE)
            for stream in self.streams[1:]:
                selector.register(stream.fd, selectors.EVENT_READ, data=stream)

            self.transfer(selector)
            self.drain(selector)

    def _run_with_threads(self):
        error_queue = []
        lock = threading.Lock()
        stop_event = threading.Event()

        stdin_stream = self.streams[0]
        stdout_stream = self.streams[1]
        stderr_stream = self.streams[2]

        stdin_stream.fd.settimeout(0.5)

        def stdin_thread():
            try:
                while not stop_event.is_set():
                    try:
                        data = stdin_stream.fd.recv(self.BUFFER_SIZE)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    try:
                        stdin_stream.write(data)
                        stdin_stream.flush()
                    except (OSError, ValueError):
                        break
                try:
                    self.process.stdin.close()
                except (OSError, ValueError):
                    pass
            except Exception as e:
                with lock:
                    error_queue.append(e)

        def output_thread(stream):
            try:
                stream.drain()
            except Exception as e:
                with lock:
                    error_queue.append(e)

        stdin_t = threading.Thread(target=stdin_thread, daemon=True)
        stdout_t = threading.Thread(target=output_thread, args=(stdout_stream,), daemon=True)
        stderr_t = threading.Thread(target=output_thread, args=(stderr_stream,), daemon=True)

        stdin_t.start()
        stdout_t.start()
        stderr_t.start()

        stdout_t.join()
        stderr_t.join()

        stop_event.set()
        stdin_t.join(timeout=5)

        if error_queue:
            raise error_queue[0]

    @staticmethod
    def ready_streams(selector, timeout):
        return (key.data for key, _ in selector.select(timeout=timeout))

    def transfer(self, selector):
        while self.process.poll() is None:
            if not selector.get_map():
                # Every stream is finished, so only the exit is left.
                self.process.wait()
                return
            for stream in self.ready_streams(selector, self.POLL_INTERVAL):
                if not stream.transfer():
                    selector.unregister(stream.fd)

    def drain(self, selector):
        for stream in self.ready_streams(selector, 0):
            stream.drain()
