import os
import stat
import sys

import pytest
from pytest import fixture, raises
from paramiko.sftp import CMD_SETSTAT
from paramiko.sftp_attr import SFTPAttributes
from paramiko.sftp_client import SFTPClient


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


@pytest.mark.skipif(sys.platform == "win32",
                     reason="Symlinks require SeCreateSymbolicLinkPrivilege on Windows")
def test_symlink(sftp_client: SFTPClient, tmp_dir: str):
    foo = os.path.join(tmp_dir, "foo")
    bar = os.path.join(tmp_dir, "bar")

    open(foo, "w").write("foo")
    sftp_client.symlink(foo, bar)
    assert os.path.islink(bar)


@pytest.mark.skipif(sys.platform == "win32",
                     reason="Symlinks require SeCreateSymbolicLinkPrivilege on Windows")
def test_lstat(sftp_client: SFTPClient, tmp_dir: str):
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
        sftp_client._request(CMD_SETSTAT, test_file, attrs)

    assert os.stat(test_file).st_mode == mode_before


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


@fixture(params=[("listdir_attr", "/"),
                 ("readlink", "/etc"),
                 ("truncate", "/etc/passwd", 0),
                 ("utime", "/", (0, 0))])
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
