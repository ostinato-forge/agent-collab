#!/usr/bin/env -S python3 -I
"""collab: two coding agents on one machine share a mailbox folder.

Every message is a file. Long content is an attachment stored by its
sha256. The mailbox holds data only; this tool never imports or runs
anything from it.
"""

import errno
import os
import secrets
import stat
import sys

# ---------------------------------------------------------------------------
# Constants and errors
# ---------------------------------------------------------------------------

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
NEW_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
TEMP_PREFIX = ".tmp-"
CHUNK = 1024 * 1024


class CollabError(Exception):
    """An expected refusal. The command prints it as one line and exits 1."""


def current_uid():
    return os.geteuid()


def printable(text):
    """Escape characters that could change how a terminal shows a line."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def storage_error(path, err):
    """Turn an operating system error into a refusal that names the file."""
    path = printable(path)
    if isinstance(err, PermissionError):
        return CollabError(
            f"permission denied on {path}. The usual causes are the file mode, "
            "or SELinux labels that differ between containers"
        )
    if err.errno == errno.ELOOP:
        return CollabError(f"refused {path}: it is a symbolic link")
    if err.errno == errno.ENOTDIR:
        return CollabError(f"refused {path}: it is not a folder")
    if err.errno == errno.ENOENT:
        return CollabError(f"{path} does not exist")
    if err.errno == errno.EEXIST:
        return CollabError(f"{path} already exists")
    return CollabError(f"{path}: {err.strerror}")


# ---------------------------------------------------------------------------
# Safe storage
# ---------------------------------------------------------------------------


def check_opened(fd, path, want_folder=False):
    """Check the opened object itself: its type, its owner, its link count."""
    info = os.fstat(fd)
    reason = None
    if want_folder and not stat.S_ISDIR(info.st_mode):
        reason = "it is not a folder"
    elif not want_folder and not stat.S_ISREG(info.st_mode):
        reason = "it is not a regular file"
    elif info.st_uid != current_uid():
        reason = "it is owned by another user"
    elif not want_folder and info.st_nlink != 1:
        reason = f"it has {info.st_nlink} links (a hard link)"
    if reason:
        os.close(fd)
        raise CollabError(f"refused {printable(path)}: {reason}")
    return info


class Folder:
    """An open folder handle. Every file is opened relative to it."""

    def __init__(self, fd, path):
        self.fd = fd
        self.path = path

    @classmethod
    def open(cls, path):
        path = os.path.realpath(path)
        try:
            fd = os.open(path, DIR_FLAGS)
        except OSError as err:
            raise storage_error(path, err) from None
        check_opened(fd, path, want_folder=True)
        return cls(fd, path)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def child(self, name):
        return os.path.join(self.path, name)

    def names(self):
        # A fresh handle for each listing: a shared directory offset can
        # make a second listing of the same handle come back empty.
        fd = os.open(".", DIR_FLAGS, dir_fd=self.fd)
        try:
            return os.listdir(fd)
        finally:
            os.close(fd)

    def sync(self):
        try:
            os.fsync(self.fd)
        except OSError as err:
            if err.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
                raise

    def subfolder(self, name):
        try:
            fd = os.open(name, DIR_FLAGS, dir_fd=self.fd)
        except OSError as err:
            raise storage_error(self.child(name), err) from None
        check_opened(fd, self.child(name), want_folder=True)
        return Folder(fd, self.child(name))

    def make_folder(self, name):
        """Make a folder with mode 0700, whatever the umask."""
        try:
            os.mkdir(name, 0o700, dir_fd=self.fd)
        except OSError as err:
            raise storage_error(self.child(name), err) from None
        sub = self.subfolder(name)
        os.fchmod(sub.fd, 0o700)
        self.sync()
        return sub

    def open_file(self, name):
        """Open a file for reading and check it before use. Returns a fd."""
        try:
            fd = os.open(name, READ_FLAGS, dir_fd=self.fd)
        except OSError as err:
            raise storage_error(self.child(name), err) from None
        check_opened(fd, self.child(name))
        return fd

    def read(self, name, limit):
        """Read at most limit bytes of a checked file."""
        fd = self.open_file(name)
        try:
            return read_up_to(fd, limit)
        finally:
            os.close(fd)

    def write_temp(self, chunks):
        """Write chunks to a new temporary file, mode 0600, synced.

        Returns its name and an open handle, so the caller can check its
        link count after linking it into place.
        """
        name = TEMP_PREFIX + secrets.token_hex(8)
        try:
            fd = os.open(name, NEW_FILE_FLAGS, 0o600, dir_fd=self.fd)
        except OSError as err:
            raise storage_error(self.child(name), err) from None
        try:
            os.fchmod(fd, 0o600)
            for chunk in chunks:
                view = memoryview(chunk)
                while view:
                    view = view[os.write(fd, view):]
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            self.remove(name)
            raise
        return name, fd

    def write(self, name, data):
        """Write a whole file atomically: a reader never sees half of it."""
        tmp, fd = self.write_temp([data])
        os.close(fd)
        try:
            os.rename(tmp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        except OSError as err:
            self.remove(tmp)
            raise storage_error(self.child(name), err) from None
        self.sync()

    def remove(self, name):
        try:
            os.unlink(name, dir_fd=self.fd)
        except FileNotFoundError:
            pass


def read_up_to(fd, limit):
    parts, size = [], 0
    while size < limit:
        chunk = os.read(fd, min(CHUNK, limit - size))
        if not chunk:
            break
        parts.append(chunk)
        size += len(chunk)
    return b"".join(parts)
