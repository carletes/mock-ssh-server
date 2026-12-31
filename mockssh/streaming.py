import io
import os
import select
import sys
import threading
import time
import selectors

import paramiko


class Stream:
    def __init__(self, fd, read, write, flush=lambda: None):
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


def read_output(pipe, size, line_wait):
    """Read what is there, and wait up to line_wait seconds for the line's end.

    Clients written for 0.9.1 may expect a whole line from one recv(), but a
    command may write it in several parts, for example the newline by itself.
    """
    data = pipe.read1(size)
    if sys.platform == "win32":
        return data  # Pipes have no poll()
    deadline = time.monotonic() + line_wait
    while data and not data.endswith(b"\n") and len(data) < size:
        wait = deadline - time.monotonic()
        poller = select.poll()
        poller.register(pipe, select.POLLIN)
        if wait <= 0 or not poller.poll(wait * 1000):
            break
        more = pipe.read1(size - len(data))
        if not more:
            break
        data += more
    return data


def copy_input(stream, close):
    """Pass on SSH input until EOF or until the channel is closed.

    Once stream.write() returns False the rest is read and discarded. Otherwise
    a client that sends all its input before reading any output could wait
    forever for room in the SSH window.
    """
    writing = True
    try:
        while True:
            data = stream.read()
            if not data:
                return
            if writing:
                # Only False counts, as a write() of a subclass may return None
                if stream.write(data) is False:
                    writing = False
                    close()
                else:
                    stream.flush()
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

    def flush(self):
        pass


class BlockingPipeWriter:
    """Writes to a command's stdin on Windows, where pipes have no poll().

    A blocked write ends when the command exits, unless a background process
    it started still holds the pipe open. cancel() ends the write then.
    """

    def __init__(self, stdin):
        self.stdin = stdin
        self.stop = threading.Event()
        self.writing = threading.Lock()

    def write(self, data):
        """Write all of data. Return False if the command won't read it."""
        with self.writing:
            while data and not self.stop.is_set():
                try:
                    data = data[os.write(self.stdin.fileno(), data):]
                except OSError:
                    return False
            return not data

    def flush(self):
        pass

    def cancel(self, thread):
        """End the write that `thread` may be blocked in, and prevent others."""
        self.stop.set()
        if self.writing.acquire(timeout=0.1):
            self.writing.release()
            return
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.OpenThread.restype = ctypes.c_void_p
            kernel32.CancelSynchronousIo.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            THREAD_TERMINATE = 1
            handle = kernel32.OpenThread(THREAD_TERMINATE, False,
                                         thread.native_id)
            if not handle:
                return
            try:
                # A thread that is still alive now can't have passed its ID on
                # to another one. Try again in case the write only starts after
                # the first call, but never hold up the exit status for long.
                for _ in range(20):
                    if not thread.is_alive():
                        return
                    kernel32.CancelSynchronousIo(handle)
                    if self.writing.acquire(timeout=0.05):
                        self.writing.release()
                        return
            finally:
                kernel32.CloseHandle(handle)


class StreamTransfer:
    BUFFER_SIZE = 1024
    # Large enough to pass on most lines in one piece
    OUTPUT_BUFFER_SIZE = 32768
    # How long unfinished lines, such as prompts, may be held back
    LINE_WAIT = 0.01
    # How often to check for process exit while no stream is ready. Reaching
    # EOF on the output streams does not imply that the process has exited.
    POLL_INTERVAL = 0.01

    def __init__(self, ssh_channel, process):
        self.process = process
        self.channel = ssh_channel
        self.streams = [
            self.process_to_ssh(self.process.stdout, ssh_channel.sendall),
            self.process_to_ssh(self.process.stderr, ssh_channel.sendall_stderr),
        ]

    # Existing subclasses override or call the next two methods
    def ssh_to_process(self, channel, process_stream):
        return Stream(channel, lambda: channel.recv(self.BUFFER_SIZE),
                      process_stream.write, process_stream.flush)

    @staticmethod
    def process_to_ssh(process_stream, write_func):
        if hasattr(process_stream, "read1"):
            def read():
                return read_output(process_stream,
                                   StreamTransfer.OUTPUT_BUFFER_SIZE,
                                   StreamTransfer.LINE_WAIT)
        else:
            # A handler may start the command with unbuffered or text pipes
            read = process_stream.readline
        return Stream(process_stream, read, write_func)

    def run(self):
        if sys.platform == "win32":
            self._run_with_threads()
        else:
            self._run_with_selectors()

    def start_input(self, writer):
        """Pass SSH input to writer in a new thread, which then owns stdin.

        The thread ends at EOF, or when the channel is closed after the command
        exits.
        """
        thread = threading.Thread(target=copy_input,
                                  args=(self.ssh_to_process(self.channel,
                                                            writer),
                                        self.process.stdin.close),
                                  daemon=True)
        thread.start()
        # The thread now owns stdin, so Popen must not close it as well. Not
        # None, because existing handlers call process.stdin.close().
        self.process.stdin = io.BytesIO()
        return thread

    def _run_with_selectors(self):
        # Input has its own thread, because this one may be blocked sending
        # output to a client that is itself still sending input. The channel
        # must stay out of the selector: its fileno() creates a pipe that
        # Paramiko can write to after closing it if another thread is reading.
        stop = threading.Event()
        try:
            writer = PipeWriter(self.process.stdin, stop, self.POLL_INTERVAL)
            self.start_input(writer)

            with selectors.DefaultSelector() as selector:
                for stream in self.streams:
                    selector.register(stream.fd, selectors.EVENT_READ,
                                      data=stream)

                self.transfer(selector)
                stop.set()
                self.drain(selector)
        except Exception:
            # Popen waits for the command, which may be waiting for EOF. This
            # makes the thread close stdin. If the thread never started, Popen
            # still has stdin and closes it.
            self.channel.close()
            raise
        finally:
            stop.set()

    def _run_with_threads(self):
        # Never set a timeout on the channel: it would also apply to sending,
        # and so end the output of a command whose client reads slowly.
        stdout, stderr = self.streams
        errors = []
        writer = BlockingPipeWriter(self.process.stdin)
        input_thread = None

        def send_output(stream):
            try:
                stream.drain()
            except Exception as e:
                errors.append(e)
                # The command must not wait for room in a pipe that nobody
                # reads, nor for more input.
                stream.fd.close()
                self.close_channel()

        try:
            input_thread = self.start_input(writer)
            stdout_thread = threading.Thread(target=send_output,
                                             args=(stdout,), daemon=True)
            stdout_thread.start()
            send_output(stderr)
            stdout_thread.join()
            self.process.wait()
        except Exception:
            # As on POSIX: the command may be waiting for EOF
            self.close_channel()
            raise
        finally:
            if input_thread is not None:
                writer.cancel(input_thread)

        if errors:
            raise errors[0]

    def close_channel(self):
        try:
            self.channel.close()
        except (OSError, EOFError, paramiko.SSHException):
            pass  # The client disconnected

    @staticmethod
    def ready_streams(selector, timeout=0):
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
