import errno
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
