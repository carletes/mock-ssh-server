import io
import os
import select
import sys
import threading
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


def copy_input(stream, channel, close):
    """Pass on SSH input until EOF or until the channel is closed.

    Input that can't be written is read and discarded. Otherwise a client that
    sends all its input before reading any output could wait forever for room in
    the SSH window.
    """
    try:
        try:
            stream.drain()
        except (OSError, ValueError):
            # From a stream of a subclass. Our own writer raises no errors.
            close()
            while channel.recv(StreamTransfer.BUFFER_SIZE):
                pass
    except (OSError, EOFError, paramiko.SSHException):
        pass  # The client disconnected
    finally:
        close()


class InputPipe:
    """Takes the place of a command's stdin, which it owns from then on.

    The input thread writes to it. Handlers written for 0.9.1 may also use it,
    as process.stdin, for example to close it.
    """

    def __init__(self, stdin):
        self.stdin = stdin
        # Popen.communicate() needs these for text pipes
        self.encoding = getattr(stdin, "encoding", None)
        self.errors = getattr(stdin, "errors", None)
        self.stop = threading.Event()
        # Held to write and to close. Otherwise a write could use a descriptor
        # that already belongs to another file.
        self.writing = threading.Lock()
        try:
            # What a handler has written before
            stdin.flush()
        except OSError:
            pass  # The command won't read it

    def encode(self, data):
        """Return data as bytes, as a handler may use text pipes."""
        if isinstance(data, str):
            return data.encode(self.encoding or "utf-8", self.errors or "strict")
        return data

    @property
    def closed(self):
        return self.stdin.closed

    def fileno(self):
        return self.stdin.fileno()

    def flush(self):
        pass  # Nothing is buffered

    def close(self):
        """Close stdin, or let a write that is still blocked do it."""
        self.stop.set()
        if self.writing.acquire(timeout=0.1):
            try:
                self.stdin.close()
            except OSError:
                pass  # It is closed anyway
            finally:
                self.writing.release()


class PipeWriter(InputPipe):
    """Writes to a command's stdin, giving up when `stop` is set.

    A plain blocking write could wait forever if the command exits while
    a background process it started still holds the pipe open.
    """

    def __init__(self, stdin, poll_interval):
        super().__init__(stdin)
        self.poll_ms = poll_interval * 1000
        os.set_blocking(stdin.fileno(), False)
        self.poller = select.poll()
        self.poller.register(stdin.fileno(), select.POLLOUT)

    def write(self, data):
        """Write all of data. Return False if the command won't read it."""
        data = self.encode(data)
        while data:
            with self.writing:
                if self.stop.is_set():
                    break
                try:
                    data = data[os.write(self.stdin.fileno(), data):]
                    continue
                except BlockingIOError:
                    pass
                except OSError:
                    break
            self.poller.poll(self.poll_ms)
        if data or self.stop.is_set():
            # Also if close() gave up waiting for this
            self.close()
        return not data


class BlockingPipeWriter(InputPipe):
    """Writes to a command's stdin on Windows, where pipes have no poll().

    A blocked write ends when the command exits, unless a background process
    it started still holds the pipe open. cancel() ends the write then.
    """

    def write(self, data):
        """Write all of data. Return False if the command won't read it."""
        data = self.encode(data)
        with self.writing:
            while data and not self.stop.is_set():
                try:
                    data = data[os.write(self.stdin.fileno(), data):]
                except OSError:
                    break
        if data or self.stop.is_set():
            # Also if close() gave up waiting for this
            self.close()
        return not data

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
    # How often to check for process exit while no stream is ready. Reaching
    # EOF on the output streams does not imply that the process has exited.
    POLL_INTERVAL = 0.01

    def __init__(self, ssh_channel, process):
        self.process = process
        self.channel = ssh_channel
        if sys.platform == "win32":
            self._input_pipe = BlockingPipeWriter(process.stdin)
        else:
            self._input_pipe = PipeWriter(process.stdin, self.POLL_INTERVAL)
        process.stdin = self._input_pipe
        self.streams = [
            self.ssh_to_process(ssh_channel, process.stdin),
            self.process_to_ssh(process.stdout, ssh_channel.sendall),
            self.process_to_ssh(process.stderr, ssh_channel.sendall_stderr),
        ]

    # Subclasses written for 0.9.1 override or call the methods below, and may
    # have their own run() that uses self.streams.
    def ssh_to_process(self, channel, process_stream):
        return Stream(channel, lambda: channel.recv(self.BUFFER_SIZE),
                      process_stream.write, process_stream.flush)

    @classmethod
    def process_to_ssh(cls, process_stream, write_func):
        if hasattr(process_stream, "read1"):
            def read():
                return process_stream.read1(cls.OUTPUT_BUFFER_SIZE)
        elif isinstance(process_stream, io.RawIOBase):
            # From a handler that starts the command with unbuffered pipes
            def read():
                return process_stream.read(cls.OUTPUT_BUFFER_SIZE)
        else:
            # Text pipes
            read = process_stream.readline
        return Stream(process_stream, read, write_func)

    def run(self):
        if sys.platform == "win32":
            self._run_with_threads()
        else:
            self._run_with_selectors()

    def start_input(self):
        """Pass SSH input to the command in a new thread.

        The thread ends at EOF, or when the channel is closed after the command
        exits.
        """
        thread = threading.Thread(target=copy_input,
                                  args=(self.streams[0], self.channel,
                                        self._input_pipe.close),
                                  daemon=True)
        thread.start()
        return thread

    def _run_with_selectors(self):
        # Input has its own thread, because this one may be blocked sending
        # output to a client that is itself still sending input. The channel
        # must stay out of the selector: its fileno() creates a pipe that
        # Paramiko can write to after closing it if another thread is reading.
        try:
            self.start_input()

            with selectors.DefaultSelector() as selector:
                for stream in self.streams[1:]:
                    selector.register(stream.fd, selectors.EVENT_READ,
                                      data=stream)

                self.transfer(selector)
                self._input_pipe.stop.set()
                self.drain(selector)
        except Exception:
            # Popen waits for the command, which may be waiting for EOF. This
            # makes the thread close stdin. If the thread never started, Popen
            # closes it.
            self.channel.close()
            raise
        finally:
            self._input_pipe.stop.set()

    def _run_with_threads(self):
        # Never set a timeout on the channel: it would also apply to sending,
        # and so end the output of a command whose client reads slowly.
        stdout, stderr = self.streams[1:]
        errors = []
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
            input_thread = self.start_input()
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
                self._input_pipe.cancel(input_thread)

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
            # Waits here, as ready_streams() of a subclass may take no timeout
            selector.select(self.POLL_INTERVAL)
            for stream in self.ready_streams(selector):
                if not stream.transfer():
                    selector.unregister(stream.fd)
                    # Only a run() copied from 0.9.1 registers the input too
                    if stream.fd is self.channel:
                        self._input_pipe.close()

    def drain(self, selector):
        for stream in self.ready_streams(selector):
            # The EOF of the input may never come. See transfer().
            if stream.fd is not self.channel:
                stream.drain()
