import io
import logging
import os
import re
import sys
from errno import EACCES, EDQUOT, ENOENT, ENOTDIR, EPERM, EROFS

import paramiko
from typing import Callable

__all__ = [
    "SFTPServer",
]


LOG = logging.getLogger(__name__)

ERROR_PRIVILEGE_NOT_HELD = 1314


def local_path(path: str) -> str:
    """Turn /C:/dir into C:/dir on Windows.

    OpenSSH clients only treat a path as absolute if it starts with a slash.
    """
    if sys.platform == "win32" and re.match(r"/[A-Za-z]:([/\\]|$)", path):
        # A drive without a slash would mean its current directory
        return path[1:] if len(path) > 3 else path[1:] + "/"
    return path


def returns_sftp_error(func: Callable) -> Callable:

    def wrapped(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except OSError as err:
            LOG.debug("Error calling %s(%s, %s): %s",
                      func, args, kwargs, err, exc_info=True)
            errno = err.errno
            if errno in {EACCES, EDQUOT, EPERM, EROFS}:
                return paramiko.SFTP_PERMISSION_DENIED
            if errno in {ENOENT, ENOTDIR}:
                return paramiko.SFTP_NO_SUCH_FILE
            return paramiko.SFTP_FAILURE
        except Exception as err:
            LOG.debug("Error calling %s(%s, %s): %s",
                      func, args, kwargs, err, exc_info=True)
            return paramiko.SFTP_FAILURE

    return wrapped


def set_attributes(file, attrs, path=None):
    """Apply the attributes a client sent to a path or an open descriptor.

    With a descriptor, path is the path it was opened with.
    """
    # Windows has no os.chown. Check first, so that a request which also
    # sets other attributes is not partly applied.
    if attrs.st_uid is not None and not hasattr(os, "chown"):
        return paramiko.SFTP_OP_UNSUPPORTED
    if attrs.attr:
        # Extended attributes
        return paramiko.SFTP_OP_UNSUPPORTED

    # The size comes first, because changing it also changes the times, and
    # the new mode may not allow it.
    if attrs.st_size is not None:
        os.truncate(file, attrs.st_size)

    if sys.platform == "win32" and path is not None:
        # Windows can't change the times of a descriptor, or its mode before
        # Python 3.13. An open file can't be renamed or replaced there, so the
        # path still leads to it.
        file = path

    if attrs.st_mode is not None:
        os.chmod(file, attrs.st_mode)

    if attrs.st_atime is not None:
        os.utime(file, (attrs.st_atime, attrs.st_mtime))

    # Last, because the new owner may be somebody else
    if attrs.st_uid is not None:
        os.chown(file, attrs.st_uid, attrs.st_gid)

    return paramiko.SFTP_OK


def can_seek(file) -> bool:
    """Whether file can seek, as real files do."""
    seekable = getattr(file, "seekable", None)
    if seekable is None:
        return callable(getattr(file, "seek", None))
    # A mock would return something else than True
    return callable(seekable) and seekable() is True


class SFTPHandle(paramiko.SFTPHandle):

    log = logging.getLogger(__name__)

    def __init__(self, file_obj, flags=0, path=None):
        super(SFTPHandle, self).__init__(flags)
        self.file_obj = file_obj
        # Not "flags" and "path", which subclasses may use for themselves
        self._open_flags = flags
        self._local_path = path

    @property
    def readfile(self):
        return self.file_obj

    @property
    def writefile(self):
        return self.file_obj

    # Paramiko's read() and write() remember the position, but lose track of it
    # when data is appended. They are still used for objects that can't seek,
    # which handles written for 0.9.1 may have.
    @returns_sftp_error
    def read(self, offset, length):
        readfile = self.readfile
        if not can_seek(readfile):
            return super(SFTPHandle, self).read(offset, length)
        readfile.seek(offset)
        return readfile.read(length)

    @returns_sftp_error
    def write(self, offset, data):
        writefile = self.writefile
        if not can_seek(writefile):
            return super(SFTPHandle, self).write(offset, data)
        if not self._open_flags & os.O_APPEND:
            writefile.seek(offset)
        if isinstance(writefile, io.FileIO):
            while data:
                # An unbuffered file may write only a part. The write() of a
                # subclass may return None.
                data = data[writefile.write(data) or len(data):]
        else:
            writefile.write(data)
            writefile.flush()
        return paramiko.SFTP_OK

    def stat(self):
        st = os.fstat(self.file_obj.fileno())
        return paramiko.SFTPAttributes.from_stat(st)

    @returns_sftp_error
    def chattr(self, attrs):
        return set_attributes(self.file_obj.fileno(), attrs, self._local_path)


class SFTPServerInterface(paramiko.SFTPServerInterface):

    log = logging.getLogger(__name__)

    def __init__(self, server, *largs, **kwargs):
        super(SFTPServerInterface, self).__init__(server, *largs, **kwargs)

    def session_started(self):
        pass

    def session_ended(self):
        pass

    def canonicalize(self, path):
        if sys.platform == "win32" and path.startswith(("/", "\\")):
            # Since Python 3.13 this path is not absolute for os.path.isabs(),
            # and Paramiko would make it a network path by adding a slash.
            local = local_path(path)
            normalized = os.path.normpath(local).replace("\\", "/")
            # Keep the OpenSSH form of a drive path
            return normalized if local == path else "/" + normalized
        return super(SFTPServerInterface, self).canonicalize(path)

    @returns_sftp_error
    def open(self, path, flags, attr):
        path = local_path(path)
        # Without O_BINARY, Windows removes a trailing Ctrl-Z from files opened
        # for reading and writing.
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
        self.log.debug("open(%s): fd: %d", path, fd)
        if flags & os.O_RDWR:
            mode = "r+"
        elif flags & os.O_WRONLY:
            mode = "w"
        else:
            mode = "r"
        mode += "b"
        self.log.debug("open(%s): Mode: %s", path, mode)
        try:
            # With a buffer, a read could return data that has changed since
            file_obj = os.fdopen(fd, mode, buffering=0)
        except Exception:
            # For example, path is a folder
            os.close(fd)
            raise
        return SFTPHandle(file_obj, flags, os.path.abspath(path))

    @returns_sftp_error
    def stat(self, path):
        path = local_path(path)
        st = os.stat(path)
        return paramiko.SFTPAttributes.from_stat(st, path)

    @returns_sftp_error
    def lstat(self, path):
        path = local_path(path)
        st = os.lstat(path)
        return paramiko.SFTPAttributes.from_stat(st, path)

    @returns_sftp_error
    def symlink(self, src, dest):
        src, dest = local_path(src), local_path(dest)
        if sys.platform == "win32":
            # Windows can't follow a link to a relative path with slashes
            src = src.replace("/", "\\")
        try:
            os.symlink(src, dest)
        except OSError as e:
            if getattr(e, "winerror", None) == ERROR_PRIVILEGE_NOT_HELD:
                return paramiko.SFTP_PERMISSION_DENIED
            return SFTPServer.convert_errno(e.errno)

        return paramiko.SFTP_OK

    @returns_sftp_error
    def remove(self, path):
        path = local_path(path)
        try:
            os.remove(path)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

        return paramiko.SFTP_OK

    @returns_sftp_error
    def mkdir(self, path, attrs):
        path = local_path(path)
        mode = getattr(attrs, 'st_mode', 0o777)
        try:
            os.mkdir(path, mode)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

        return paramiko.SFTP_OK

    @returns_sftp_error
    def rmdir(self, path):
        path = local_path(path)
        try:
            os.rmdir(path)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

        return paramiko.SFTP_OK

    @returns_sftp_error
    def chattr(self, path, attrs):
        path = local_path(path)
        return set_attributes(path, attrs)

    @returns_sftp_error
    def rename(self, src, dst):
        src, dst = local_path(src), local_path(dst)
        try:
            os.rename(src, dst)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

        return paramiko.SFTP_OK

    @returns_sftp_error
    def list_folder(self, path):
        """Looks up folder contents of `path.`"""
        path = local_path(path)
        # Inspired by https://github.com/rspivak/sftpserver/blob/0.3/src/sftpserver/stub_sftp.py#L70
        try:
            folder_contents = []
            for f in os.listdir(path):
                try:
                    # Like OpenSSH, describe links and not their targets, which
                    # may not exist.
                    st = os.lstat(os.path.join(path, f))
                except FileNotFoundError:
                    # Removed since listdir()
                    continue
                attr = paramiko.SFTPAttributes.from_stat(st)
                attr.filename = f
                folder_contents.append(attr)
            return folder_contents
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)


class SFTPServer(paramiko.SFTPServer):

    def __init__(self, channel, name, server, sftp_si=SFTPServerInterface,
                 *largs, **kwargs):
        kwargs["sftp_si"] = SFTPServerInterface
        super(SFTPServer, self).__init__(channel, name, server, *largs,
                                         **kwargs)

    def start_subsystem(self, name, transport, channel):
        super(SFTPServer, self).start_subsystem(name, transport, channel)
        # Without an exit status, scp fails after copying the files. On a closed
        # channel it breaks the protocol, and clients may drop the connection.
        if not channel.closed:
            channel.send_exit_status(0)
