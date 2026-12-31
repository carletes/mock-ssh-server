import errno
import io
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import paramiko
import pytest
from pytest import fixture, raises
from paramiko.sftp import CMD_FSETSTAT, CMD_READ, CMD_SETSTAT
from paramiko.sftp_attr import SFTPAttributes
from paramiko.sftp_client import SFTPClient

import mockssh.sftp
from mockssh.server import Handler

try:
    from paramiko.sftp import int64
except ImportError:  # Paramiko 2
    from paramiko.py3compat import long as int64  # type: ignore


def files_equal(fname1: str, fname2: str) -> bool:
    if os.stat(fname1).st_size == os.stat(fname2).st_size:
        with open(fname1, "rb") as f1, open(fname2, "rb") as f2:
            if f1.read() == f2.read():
                return True
    return False


def test_put(sftp_client: SFTPClient, tmp_dir: str):
    target_fname = os.path.join(tmp_dir, "foo")
    sftp_client.put(__file__, target_fname, confirm=True)
    assert files_equal(target_fname, __file__)


def test_get(sftp_client: SFTPClient, tmp_dir: str):
    target_fname = os.path.join(tmp_dir, "foo")
    sftp_client.get(__file__, target_fname)
    assert files_equal(target_fname, __file__)


@pytest.mark.parametrize("mode", ["r", "r+", "a", "a+"])
def test_open_keeps_trailing_ctrl_z(sftp_client: SFTPClient, tmp_dir: str, mode: str):
    # In text mode, Windows removes a trailing Ctrl-Z when it opens a file for
    # reading and writing.
    test_file = os.path.join(tmp_dir, "foo")
    with open(test_file, "wb") as f:
        f.write(b"abc\x1a")

    sftp_client.open(test_file, mode).close()

    with open(test_file, "rb") as f:
        assert f.read() == b"abc\x1a"


@fixture
def hello_file(tmp_dir: str) -> str:
    test_file = os.path.join(tmp_dir, "hello")
    with open(test_file, "wb") as f:
        f.write(b"hello world")
    return test_file


@pytest.mark.parametrize("mode", ["r+", "a+"])
def test_read_file_open_for_update(sftp_client: SFTPClient, hello_file: str, mode: str):
    with sftp_client.open(hello_file, mode) as f:
        f.seek(0)
        assert f.read() == b"hello world"


def test_mixed_reads_and_writes(sftp_client: SFTPClient, hello_file: str):
    with sftp_client.open(hello_file, "r+") as f:
        assert f.read(2) == b"he"
        f.seek(6)
        f.write(b"W")
        assert f.read(2) == b"or"
        f.seek(0)
        f.write(b"J")
        f.seek(0)
        assert f.read() == b"Jello World"
        f.truncate(5)
        f.seek(0)
        assert f.read() == b"Jello"
        f.seek(7)
        f.write(b"!")
        f.seek(0)
        assert f.read() == b"Jello\0\0!"


def test_append_and_read(sftp_client: SFTPClient, hello_file: str):
    with sftp_client.open(hello_file, "a+") as f:
        f.seek(0)
        assert f.read(3) == b"hel"
        f.write(b"!")
        # The position that Paramiko's own SFTPHandle would expect to be at
        f.seek(4)
        assert f.read(3) == b"o w"
        f.write(b"?")
        f.seek(0)
        assert f.read() == b"hello world!?"
    with open(hello_file, "rb") as local:
        assert local.read() == b"hello world!?"


def test_read_sees_later_changes(sftp_client: SFTPClient, hello_file: str):
    with sftp_client.open(hello_file, "r") as f:
        assert f.read(2) == b"he"
        with open(hello_file, "r+b") as local:
            local.write(b"HELLO")
        assert f.read(3) == b"LLO"


def test_failed_open_closes_descriptor(sftp_client: SFTPClient, hello_file: str, monkeypatch):
    # Opening a folder fails like this on POSIX systems
    opened, closed = [], []
    close = os.close

    def failing_fdopen(fd, *args, **kwargs):
        opened.append(fd)
        raise IsADirectoryError(errno.EISDIR, "Is a directory")

    def recording_close(fd):
        closed.append(fd)
        close(fd)

    monkeypatch.setattr(os, "fdopen", failing_fdopen)
    monkeypatch.setattr(os, "close", recording_close)
    with raises(IOError):
        sftp_client.open(hello_file)
    assert len(opened) == 1
    assert opened[0] in closed


def test_read_write_only_file(sftp_client: SFTPClient, hello_file: str):
    with sftp_client.open(hello_file, "a") as f:
        with raises(IOError):
            # The client itself refuses f.read()
            sftp_client._request(CMD_READ, f.handle, int64(0), 5)  # type: ignore[attr-defined]


def open_with(server, monkeypatch, open_file):
    """Make the server open files with open_file(path, flags)."""

    class Interface(mockssh.sftp.SFTPServerInterface):
        def open(self, path, flags, attr):
            return open_file(path, flags)

    class OwnHandler(Handler):
        def __init__(self, *args):
            super().__init__(*args)
            self.transport.set_subsystem_handler("sftp", paramiko.SFTPServer,
                                                 Interface)

    monkeypatch.setattr(server, "handler_cls", OwnHandler)
    return server.client(tuple(server.users)[0])


def test_buffered_handle_is_flushed(server, hello_file: str, monkeypatch):
    def open_file(path, flags):
        return mockssh.sftp.SFTPHandle(open(hello_file, "r+b"), flags)

    with open_with(server, monkeypatch, open_file) as client:
        with client.open_sftp().open(hello_file, "r+") as f:
            f.write(b"J")
            f.flush()
            with open(hello_file, "rb") as local:
                assert local.read() == b"Jello world"


@pytest.mark.parametrize("wrapped", [False, True])
def test_append_and_read_with_own_file(server, hello_file: str, monkeypatch,
                                       wrapped: bool):
    # Paramiko's own read() and write() would return the wrong part
    def open_file(path, flags):
        file_obj = open(hello_file, "a+b")
        if wrapped:
            # Has no seekable()
            file_obj = SimpleNamespace(**{  # type: ignore[assignment]
                name: getattr(file_obj, name)
                for name in ("read", "write", "seek", "tell", "flush", "close")})
        return mockssh.sftp.SFTPHandle(file_obj, flags)

    with open_with(server, monkeypatch, open_file) as client:
        with client.open_sftp().open(hello_file, "a+") as f:
            f.seek(0)
            assert f.read(3) == b"hel"
            f.write(b"!")
            f.seek(4)
            assert f.read(3) == b"o w"


def test_file_subclass_whose_write_returns_none(server, hello_file: str,
                                                monkeypatch):
    class Quiet(io.FileIO):
        def write(self, data):
            super().write(data)

    def open_file(path, flags):
        return mockssh.sftp.SFTPHandle(Quiet(hello_file, "r+"), flags)

    with open_with(server, monkeypatch, open_file) as client:
        sftp = client.open_sftp()
        channel = sftp.get_channel()
        assert channel is not None
        channel.settimeout(10)
        with sftp.open(hello_file, "r+") as f:
            f.write(b"J")
    with open(hello_file, "rb") as local:
        assert local.read() == b"Jello world"


class InMemory:
    """A file-like object that can't seek, with a write() as written in tests."""

    def __init__(self, data=b"", result=None):
        self.data, self.position, self.result = bytearray(data), 0, result

    def tell(self):
        return self.position

    def read(self, length):
        data = bytes(self.data[self.position:self.position + length])
        self.position += len(data)
        return data

    def write(self, data):
        self.data += data
        self.position += len(data)
        return self.result

    def flush(self):
        pass

    def close(self):
        pass


# 0.9.1 ignored the result. 0 and True must not cause a second write.
@pytest.mark.parametrize("result", [None, 0, True])
def test_handle_with_own_files(server, hello_file: str, monkeypatch, result):
    source, target = InMemory(b"source"), InMemory(result=result)

    class OwnFiles(mockssh.sftp.SFTPHandle):
        def __init__(self, file_obj, flags, own_file):
            super().__init__(file_obj, flags)
            self.own_file = own_file
            # Names that used to be free
            self.flags = "rw"
            self.path = None

        readfile = property(lambda self: self.own_file)  # type: ignore[assignment]
        writefile = property(lambda self: self.own_file)  # type: ignore[assignment]

        def close(self):
            self.file_obj.close()
            super().close()

    def open_file(path, flags):
        own_file = target if flags & os.O_WRONLY else source
        return OwnFiles(open(hello_file, "rb"), flags, own_file)

    with open_with(server, monkeypatch, open_file) as client:
        sftp = client.open_sftp()
        channel = sftp.get_channel()
        assert channel is not None
        channel.settimeout(10)
        with sftp.open("any", "w") as f:
            f.write(b"one")
            f.write(b"two")
        with sftp.open("any", "r") as f:
            assert f.read(6) == b"source"
    assert target.data == b"onetwo"
    with open(hello_file, "rb") as local:
        assert local.read() == b"hello world"


def test_handle_without_files(server, hello_file: str, monkeypatch):
    def open_file(path, flags):
        return mockssh.sftp.SFTPHandle(None, flags)

    with open_with(server, monkeypatch, open_file) as client:
        sftp = client.open_sftp()
        with sftp.open("any", "r") as f:
            with raises(IOError, match="Operation unsupported"):
                f.read(1)
        with sftp.open("any", "w") as f:
            with raises(IOError, match="Operation unsupported"):
                f.write(b"x")


def test_handle_subclass_with_own_flags(server, hello_file: str, monkeypatch):
    class OwnFlags(mockssh.sftp.SFTPHandle):
        def __init__(self, file_obj, flags):
            super().__init__(file_obj, flags)
            self.flags = "rw"

    def open_file(path, flags):
        return OwnFlags(open(hello_file, "r+b", buffering=0), flags)

    with open_with(server, monkeypatch, open_file) as client:
        with client.open_sftp().open(hello_file, "r+") as f:
            f.write(b"J")
    with open(hello_file, "rb") as local:
        assert local.read() == b"Jello world"


windows_only = pytest.mark.skipif(sys.platform != "win32",
                                  reason="tests Windows behaviour")


@fixture
def symlinks(tmp_path):
    """Skips the test if this user may not create symlinks."""
    try:
        os.symlink("target", tmp_path / "link")
    except OSError as e:
        if getattr(e, "winerror", None) != 1314:
            raise
        pytest.skip("Windows requires a privilege to create symlinks")


def test_symlink(symlinks, sftp_client: SFTPClient, tmp_dir: str):
    foo = os.path.join(tmp_dir, "foo")
    bar = os.path.join(tmp_dir, "bar")

    open(foo, "w").write("foo")
    sftp_client.symlink(foo, bar)
    assert os.path.islink(bar)


def test_symlink_relative_target(symlinks, sftp_client: SFTPClient, tmp_dir: str):
    os.mkdir(os.path.join(tmp_dir, "dir"))
    with open(os.path.join(tmp_dir, "dir", "foo"), "w") as f:
        f.write("foo")
    link = os.path.join(tmp_dir, "link")

    sftp_client.symlink("dir/foo", link)

    with open(link) as f:
        assert f.read() == "foo"


@windows_only
def test_symlink_without_privilege(sftp_client: SFTPClient, tmp_dir: str, monkeypatch):
    def symlink(src, dst):
        raise OSError(errno.EINVAL, "A required privilege is not held by the client",
                      src, 1314, dst)

    monkeypatch.setattr(os, "symlink", symlink)
    with raises(PermissionError):
        sftp_client.symlink("foo", os.path.join(tmp_dir, "bar"))


def test_lstat(symlinks, sftp_client: SFTPClient, tmp_dir: str):
    foo = os.path.join(tmp_dir, "foo")
    bar = os.path.join(tmp_dir, "bar")

    open(foo, "w").write("foo")
    os.symlink(foo, bar)

    stat = sftp_client.stat(bar)
    lstat = sftp_client.lstat(bar)
    assert stat.st_size != lstat.st_size


def test_listdir(sftp_client: SFTPClient, tmp_dir: str):
    open(os.path.join(tmp_dir, "foo"), "w").write("foo")
    open(os.path.join(tmp_dir, "bar"), "w").write("bar")

    dir_contents = sftp_client.listdir(tmp_dir)
    assert sorted(dir_contents) == ["bar", "foo"]

    with raises(IOError):
        sftp_client.listdir("/123_no_dir")


def test_listdir_with_symlinks(symlinks, sftp_client: SFTPClient, tmp_dir: str):
    os.mkdir(os.path.join(tmp_dir, "dir"))
    os.symlink("dir", os.path.join(tmp_dir, "link"), target_is_directory=True)
    os.symlink("nonexistent", os.path.join(tmp_dir, "broken"))

    modes = {a.filename: a.st_mode or 0 for a in sftp_client.listdir_attr(tmp_dir)}

    assert sorted(modes) == ["broken", "dir", "link"]
    assert stat.S_ISDIR(modes["dir"])
    assert stat.S_ISLNK(modes["link"])
    assert stat.S_ISLNK(modes["broken"])


def test_listdir_while_file_is_removed(sftp_client: SFTPClient, tmp_dir: str, monkeypatch):
    open(os.path.join(tmp_dir, "foo"), "w").close()
    listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda path: listdir(path) + ["gone"])
    assert sftp_client.listdir(tmp_dir) == ["foo"]


def test_remove(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "x")
    open(test_file, "w").write("X")
    sftp_client.remove(test_file)
    assert not os.listdir(tmp_dir)


def test_unlink(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "x")
    open(test_file, "w").write("X")
    sftp_client.unlink(test_file)
    assert not os.listdir(tmp_dir)


def test_mkdir(sftp_client: SFTPClient, tmp_dir: str):
    target_dir = os.path.join(tmp_dir, "foo")
    sftp_client.mkdir(target_dir)
    assert os.path.exists(target_dir)
    assert os.path.isdir(target_dir)


def test_rmdir(sftp_client: SFTPClient, tmp_dir: str):
    target_dir = os.path.join(tmp_dir, "foo")
    os.makedirs(target_dir)
    sftp_client.rmdir(target_dir)
    assert not os.path.exists(target_dir)
    assert not os.path.isdir(target_dir)


def test_chmod(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").write("X")
    sftp_client.chmod(test_file, 0o600)
    if sys.platform != "win32":
        st = os.stat(test_file)
        check_bits = stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO
        assert st.st_mode & check_bits == 0o600


@pytest.mark.skipif(sys.platform == "win32",
                     reason="Windows has no os.chown")
def test_chown(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").write("X")
    sftp_client.chown(test_file, os.getuid(), os.getgid())


@fixture
def no_os_chown(monkeypatch):
    # Already missing on Windows; removed elsewhere to get the same behaviour.
    monkeypatch.delattr(os, "chown", raising=False)


def test_chown_unsupported(no_os_chown, sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").close()

    with raises(IOError, match="Operation unsupported"):
        sftp_client.chown(test_file, 0, 0)


def test_chown_unsupported_keeps_mode(no_os_chown, sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").close()
    mode_before = os.stat(test_file).st_mode

    attrs = SFTPAttributes()
    attrs.st_mode = 0o444
    attrs.st_uid = attrs.st_gid = 0
    # SFTPClient has no public method that sends the mode and owner together.
    with raises(IOError):
        sftp_client._request(CMD_SETSTAT, test_file, attrs)  # type: ignore[attr-defined]

    assert os.stat(test_file).st_mode == mode_before


@fixture(params=["path", "handle"])
def attribute_target(request, sftp_client: SFTPClient, tmp_dir: str):
    """The object and the leading arguments to change attributes of a file"""
    test_file = os.path.join(tmp_dir, "foo")
    with open(test_file, "wb") as f:
        f.write(b"hello world")
    if request.param == "path":
        yield test_file, sftp_client, (test_file,)
    else:
        with sftp_client.open(test_file, "r+") as handle:
            yield test_file, handle, ()


def test_utime(attribute_target):
    test_file, target, args = attribute_target
    target.utime(*args, (1000, 2000))
    st = os.stat(test_file)
    assert (st.st_atime, st.st_mtime) == (1000, 2000)


@pytest.mark.parametrize("size, expected", [
    (3, b"hel"),
    (0, b""),
    (13, b"hello world\0\0"),
])
def test_truncate(attribute_target, size: int, expected: bytes):
    test_file, target, args = attribute_target
    target.truncate(*args, size)
    with open(test_file, "rb") as f:
        assert f.read() == expected


def test_change_mode(attribute_target):
    # Windows only has a read-only flag
    test_file, target, args = attribute_target
    for mode in (0o444, 0o666):
        target.chmod(*args, mode)
        assert stat.S_IMODE(os.stat(test_file).st_mode) == mode


def test_all_attributes_at_once(attribute_target, sftp_client: SFTPClient):
    test_file, target, args = attribute_target
    attrs = SFTPAttributes()
    attrs.st_size = 3
    attrs.st_mode = 0o444
    attrs.st_atime, attrs.st_mtime = 1000, 2000
    if sys.platform != "win32":
        attrs.st_uid, attrs.st_gid = os.getuid(), os.getgid()

    if args:
        sftp_client._request(CMD_SETSTAT, test_file, attrs)  # type: ignore[attr-defined]
    else:
        sftp_client._request(CMD_FSETSTAT, target.handle, attrs)  # type: ignore[attr-defined]

    st = os.stat(test_file)
    assert (st.st_size, st.st_mtime) == (3, 2000)
    assert stat.S_IMODE(st.st_mode) == 0o444
    # Windows can't remove read-only files
    os.chmod(test_file, 0o666)


def test_extended_attribute_unsupported(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").close()
    attrs = SFTPAttributes()
    attrs.st_mtime = attrs.st_atime = 1000
    attrs.attr = {"foo@example.com": "bar"}

    with raises(IOError, match="Operation unsupported"):
        sftp_client._request(CMD_SETSTAT, test_file, attrs)  # type: ignore[attr-defined]
    assert os.stat(test_file).st_mtime != 1000


def test_truncate_read_only_handle(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    with open(test_file, "w") as f:
        f.write("foo")
    with sftp_client.open(test_file, "r") as handle:
        with raises(IOError):
            handle.truncate(0)
    assert os.path.getsize(test_file) == 3


def test_write_after_truncate(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    with sftp_client.open(test_file, "w") as handle:
        handle.write(b"hello world")
        handle.flush()
        handle.truncate(3)
        handle.seek(3)
        handle.write(b"p")
    with open(test_file, "rb") as f:
        assert f.read() == b"help"


def test_utime_after_write(sftp_client: SFTPClient, tmp_dir: str):
    # What scp -p does
    test_file = os.path.join(tmp_dir, "foo")
    with sftp_client.open(test_file, "w") as handle:
        handle.write(b"hello world")
        handle.flush()
        handle.utime((1000, 2000))
    assert os.stat(test_file).st_mtime == 2000


@fixture
def scp(server, user_key_path: str, tmp_path):
    """Runs scp, or skips the test if there is none that uses SFTP."""
    if shutil.which("scp") is None:
        pytest.skip("requires scp")
    # Without -s, OpenSSH before 9.0 does not use SFTP
    usage = subprocess.run(["scp", "-s"], capture_output=True, text=True)
    if "option -- s" in usage.stderr:
        pytest.skip("this scp does not support SFTP")

    # OpenSSH refuses keys that other users can read
    key = tmp_path / "key"
    shutil.copyfile(user_key_path, key)
    key.chmod(0o600)

    def run(*args):
        return subprocess.run([
            "scp", "-s", "-F", os.devnull, "-i", str(key), "-P", str(server.port),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=" + os.devnull,
            *args], capture_output=True, text=True, timeout=60)

    return run


@pytest.mark.skipif(sys.platform == "win32",
                    reason="requires a POSIX OpenSSH client")
@pytest.mark.parametrize("options", [[], ["-p"], ["-r", "-p"]],
                         ids=["plain", "preserve", "recursive"])
@pytest.mark.parametrize("direction", ["upload", "download"])
def test_scp(scp, tmp_dir: str, options, direction: str):
    source = os.path.join(tmp_dir, "source")
    target = os.path.join(tmp_dir, "target")
    copied = target
    if "-r" in options:
        os.mkdir(source)
        copied = os.path.join(target, "file")
    original = os.path.join(source, "file") if "-r" in options else source
    shutil.copyfile(__file__, original)
    os.chmod(original, 0o640)
    os.utime(original, (1000, 2000))

    remote = "sample-user@127.0.0.1:"
    if direction == "upload":
        result = scp(*options, source, remote + target)
    else:
        result = scp(*options, remote + source, target)

    assert result.returncode == 0, result.stderr
    assert files_equal(original, copied)
    if "-p" in options:
        st = os.stat(copied)
        assert st.st_mtime == 2000
        assert stat.S_IMODE(st.st_mode) == 0o640


def test_no_exit_status_on_closed_channel(server, monkeypatch):
    start_subsystem = paramiko.SFTPServer.start_subsystem
    finished = threading.Event()
    closed = []
    statuses = []

    def start_and_wait_for_close(self, name, transport, channel):
        # Only watch this session: one of an earlier test may still be ending
        finish_subsystem = self.finish_subsystem

        def finish():
            finish_subsystem()
            finished.set()

        self.finish_subsystem = finish
        channel.send_exit_status = statuses.append

        start_subsystem(self, name, transport, channel)
        deadline = time.monotonic() + 30
        while not channel.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        closed.append(channel.closed)

    monkeypatch.setattr(paramiko.SFTPServer, "start_subsystem", start_and_wait_for_close)

    with server.client("sample-user") as c:
        c.open_sftp().close()
        assert finished.wait(timeout=40)
    assert closed == [True]
    assert statuses == []


def test_handle_stat(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").write("X")

    handle = sftp_client.open(test_file)
    # only test if no exception occurs
    handle.stat()


def test_rename(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").write("X")
    renamed_test_file = os.path.join(tmp_dir, "bar")
    sftp_client.rename(test_file, renamed_test_file)
    assert os.path.exists(renamed_test_file)
    assert not os.path.exists(test_file)


@windows_only
def test_rename_onto_existing_file(sftp_client: SFTPClient, tmp_dir: str):
    # An error in the SFTP draft, too. POSIX systems overwrite the file.
    foo, bar = os.path.join(tmp_dir, "foo"), os.path.join(tmp_dir, "bar")
    for name in (foo, bar):
        with open(name, "w") as f:
            f.write(name)

    with raises(OSError, match="Failure"):
        sftp_client.rename(foo, bar)

    for name in (foo, bar):
        with open(name) as f:
            assert f.read() == name


@windows_only
def test_remove_read_only_file(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").close()
    sftp_client.chmod(test_file, 0o400)
    with raises(PermissionError):
        sftp_client.remove(test_file)

    sftp_client.chmod(test_file, 0o600)
    sftp_client.remove(test_file)
    assert not os.path.exists(test_file)


@windows_only
def test_remove_or_rename_open_file(sftp_client: SFTPClient, tmp_dir: str):
    test_file = os.path.join(tmp_dir, "foo")
    open(test_file, "w").close()
    with sftp_client.open(test_file):
        with raises(PermissionError):
            sftp_client.remove(test_file)
        with raises(PermissionError):
            sftp_client.rename(test_file, test_file + "2")

    sftp_client.remove(test_file)
    assert not os.path.exists(test_file)


def test_normalize(sftp_client: SFTPClient):
    assert sftp_client.normalize("/") == "/"
    assert sftp_client.normalize("/foo/../bar") == "/bar"
    assert sftp_client.normalize("foo") == "/foo"


def test_chdir_to_root(sftp_client: SFTPClient):
    sftp_client.chdir("/")
    assert sftp_client.getcwd() == "/"
    assert sftp_client.stat(".").st_mode == os.stat("/").st_mode


@windows_only
@pytest.mark.parametrize("path, expected", [
    ("C:\\foo\\..\\bar", "C:/bar"),
    ("C:/foo/../bar", "C:/bar"),
    ("C:/foo/../../bar", "C:/bar"),
    ("C:/..", "C:/"),
    ("/C:/foo/../bar", "/C:/bar"),
    # ".." must not leave the drive
    ("/C:/foo/../../bar", "/C:/bar"),
    ("/C:/..", "/C:/"),
    ("/C:/", "/C:/"),
    ("/C:", "/C:/"),
])
def test_normalize_drive_path(sftp_client: SFTPClient, path: str, expected: str):
    assert sftp_client.normalize(path) == expected
    assert sftp_client.normalize(expected) == expected


@windows_only
@pytest.mark.parametrize("prefix", ["", "/"], ids=["plain", "openssh"])
def test_drive_path(symlinks, sftp_client: SFTPClient, tmp_dir: str, prefix: str):
    root = prefix + tmp_dir.replace("\\", "/")
    sftp_client.mkdir(root + "/dir")
    sftp_client.chdir(root + "/dir")
    sftp_client.put(__file__, "foo", confirm=True)
    sftp_client.chdir(None)
    sftp_client.chmod(root + "/dir/foo", 0o600)
    sftp_client.rename(root + "/dir/foo", root + "/dir/bar")
    assert files_equal(os.path.join(tmp_dir, "dir", "bar"), __file__)
    sftp_client.symlink(root + "/dir/bar", root + "/link")
    assert files_equal(os.path.join(tmp_dir, "link"), __file__)
    assert sftp_client.lstat(root + "/link").st_mode != sftp_client.stat(root + "/link").st_mode
    sftp_client.remove(root + "/link")
    assert sftp_client.listdir(root + "/dir") == ["bar"]
    sftp_client.remove(root + "/dir/bar")
    sftp_client.rmdir(root + "/dir")
    assert sftp_client.listdir(root) == []


@windows_only
def test_drive_root(sftp_client: SFTPClient):
    drive = os.path.splitdrive(os.path.abspath(os.sep))[0]
    expected = sorted(os.listdir(drive + "/"))
    for path in (drive + "/", "/" + drive + "/", "/" + drive):
        assert sorted(sftp_client.listdir(path)) == expected


@fixture(params=[("listdir_attr", "/"),
                 ("readlink", "/etc")])
def unsupported_call(request):
    return request.param


def _test_sftp_unsupported_calls(server, unsupported_call):
    for uid in server.users:
        with server.client(uid) as c:
            meth, args = unsupported_call[0], unsupported_call[1:]
            sftp = c.open_sftp()
            with raises(IOError) as exc:
                getattr(sftp, meth)(*args)
            assert str(exc.value) == "Operation unsupported"
