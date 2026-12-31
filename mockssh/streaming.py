import os
import select
import socket
import sys
import threading
import selectors

import paramiko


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


def copy_input(channel, write, close, buffer_size):
    """Pass SSH input to write() until EOF or until the channel is closed.

    Once write() returns False the rest is read and discarded. Otherwise a
    client that sends all its input before reading any output could wait
    forever for room in the SSH window.
    """
    writing = True
    try:
        while True:
            data = channel.recv(buffer_size)
            if not data:
                return
            if writing and not write(data):
                writing = False
                close()
    except (OSError, EOFError, paramiko.SSHException):
        pass  # The client disconnected
    finally:
        close()


class PipeWriter:
    """Writes to a command's stdin, giving up when `stop` is set.

    A plain blocking write could wait forever if the command exits while
    a background process it started still holds the pipe open.
    """

    def __init__(self, stdin, stop, poll_interval):
        self.stdin = stdin
        self.stop = stop
        self.poll_ms = poll_interval * 1000
        os.set_blocking(stdin.fileno(), False)
        self.poller = select.poll()
        self.poller.register(stdin.fileno(), select.POLLOUT)

    def write(self, data):
        """Write all of data. Return False if the command won't read it."""
        while data and not self.stop.is_set():
            try:
                data = data[os.write(self.stdin.fileno(), data):]
            except BlockingIOError:
                self.poller.poll(self.poll_ms)
            except OSError:
                return False
        return not data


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
        # Input has its own thread, because this one may be blocked sending
        # output to a client that is itself still sending input. The channel
        # must stay out of the selector: its fileno() creates a pipe that
        # Paramiko can write to after closing it if another thread is reading.
        channel = self.streams[0].fd
        stdin = self.process.stdin
        stop = threading.Event()
        try:
            writer = PipeWriter(stdin, stop, self.POLL_INTERVAL)
            # Ends at EOF, or when the channel is closed after the command
            # exits.
            threading.Thread(target=copy_input,
                             args=(channel, writer.write, stdin.close,
                                   self.BUFFER_SIZE),
                             daemon=True).start()
            # The thread now owns stdin, so Popen must not close it as well.
            self.process.stdin = None

            with selectors.DefaultSelector() as selector:
                for stream in self.streams[1:]:
                    selector.register(stream.fd, selectors.EVENT_READ,
                                      data=stream)

                self.transfer(selector)
                stop.set()
                self.drain(selector)
        except Exception:
            # Popen waits for the command, which may be waiting for EOF. This
            # makes the thread close stdin. If the thread never started, Popen
            # still has stdin and closes it.
            channel.close()
            raise
        finally:
            stop.set()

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
