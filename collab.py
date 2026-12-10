#!/usr/bin/env -S python3 -I
"""collab: two coding agents on one machine share a mailbox folder.

Every message is a file. Long content is an attachment stored by its
sha256. The mailbox holds data only; this tool never imports or runs
anything from it.
"""

import errno
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Constants and errors
# ---------------------------------------------------------------------------

FORMAT_VERSION = 1
BODY_LIMIT = 8000  # bytes; set to what each agent sees uncut
HEADER_LIMIT = 4096  # bytes, including the newline that ends the last line
ATTACH_LIMIT = 20 * 1024 * 1024  # bytes per attachment
ATTACH_COUNT_LIMIT = 20  # attachments per message
SEND_LIMIT = 60  # messages from one role
SEND_WINDOW = 3600  # seconds
MAILBOX_SIZE_LIMIT = 500 * 1024 * 1024  # bytes
RULES_LIMIT = 16 * 1024  # bytes
META_LIMIT = 64 * 1024  # bytes
MAX_ID = 999_999_999

KINDS = ("request", "inform", "reply", "commit", "sign")
HEADER_KEYS = ("from", "to", "kind", "reply-to", "time", "attach")
RESERVED_ROLES = {"user", "human", "system", "operator", "admin", "assistant", "root"}

ROLE_RE = re.compile(r"[a-z][a-z0-9-]{0,31}", re.ASCII)
ID_RE = re.compile(r"[1-9][0-9]{0,8}", re.ASCII)
TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)
SAFE_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", re.ASCII)
ATTACH_RE = re.compile(r"([0-9a-f]{64}) (" + SAFE_NAME_RE.pattern + ")", re.ASCII)
HEADER_LINE_RE = re.compile(r"([a-z-]{1,16}): ([\x21-\x7e][\x20-\x7e]*)", re.ASCII)
MESSAGE_NAME_RE = re.compile(r"(" + ID_RE.pattern + r")\.msg", re.ASCII)
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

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


# ---------------------------------------------------------------------------
# Message format
# ---------------------------------------------------------------------------


@dataclass
class Message:
    """A well-formed message. The id is its file name and nothing else."""

    sender: str
    to: str
    kind: str
    time: str
    body: str
    reply_to: int | None = None
    attach: list = field(default_factory=list)  # (sha256, stored name) pairs
    id: int | None = field(default=None, compare=False)


@dataclass
class Malformed:
    """A message file that breaks the format. It is never shown."""

    reason: str
    id: int | None = None


def format_time(seconds):
    return datetime.fromtimestamp(int(seconds), timezone.utc).strftime(TIME_FORMAT)


def parse_time(text):
    """Seconds since the epoch for a valid time header, else None."""
    if not TIME_RE.fullmatch(text):
        return None
    try:
        when = datetime.strptime(text, TIME_FORMAT)
    except ValueError:
        return None
    return when.replace(tzinfo=timezone.utc).timestamp()


def format_message(message):
    """Build the file bytes. Refuses anything the parser would not accept."""
    lines = [f"from: {message.sender}", f"to: {message.to}", f"kind: {message.kind}"]
    if message.reply_to is not None:
        lines.append(f"reply-to: {message.reply_to}")
    lines.append(f"time: {message.time}")
    lines += [f"attach: {sha} {name}" for sha, name in message.attach]
    header = "".join(line + "\n" for line in lines)
    try:
        data = header.encode("ascii") + b"\n" + message.body.encode("utf-8")
    except UnicodeError:
        raise CollabError("the message header must be ASCII and the body UTF-8") from None
    result = parse_message(data)
    if isinstance(result, Malformed):
        raise CollabError(f"refused to write a malformed message: {result.reason}")
    return data


def parse_message(data):
    """Return a Message, or Malformed with a reason. Never raises on content."""
    end = data.find(b"\n\n", 0, HEADER_LIMIT + 1)
    if end < 0:
        if len(data) > HEADER_LIMIT:
            return Malformed(f"header is longer than {HEADER_LIMIT} bytes")
        return Malformed("no blank line after the header")
    raw, body = data[:end], data[end + 2:]
    if b"\0" in raw:
        return Malformed("NUL byte in the header")
    if b"\r" in raw:
        return Malformed("carriage return in the header")
    try:
        header = raw.decode("ascii")
    except UnicodeDecodeError:
        return Malformed("header is not ASCII")
    fields = {}
    for line in header.split("\n"):
        match = HEADER_LINE_RE.fullmatch(line)
        if not match:
            return Malformed("a header line is not 'key: value'")
        key, value = match.groups()
        if key not in HEADER_KEYS:
            return Malformed(f"unknown header key '{key}'")
        if key in fields and key != "attach":
            return Malformed(f"repeated header key '{key}'")
        fields.setdefault(key, []).append(value)
    missing = [k for k in ("from", "to", "kind", "time") if k not in fields]
    if missing:
        return Malformed("missing header key " + ", ".join(missing))
    one = {key: values[0] for key, values in fields.items()}
    for key in ("from", "to"):
        if not ROLE_RE.fullmatch(one[key]):
            return Malformed(f"'{key}' is not a valid role name")
    if one["kind"] not in KINDS:
        return Malformed("'kind' is not one of " + ", ".join(KINDS))
    reply_to = None
    if one["kind"] == "reply":
        if "reply-to" not in one or not ID_RE.fullmatch(one["reply-to"]):
            return Malformed("a reply needs 'reply-to' with a message id")
        reply_to = int(one["reply-to"])
    elif "reply-to" in one:
        return Malformed("'reply-to' is only allowed on a reply")
    if parse_time(one["time"]) is None:
        return Malformed("'time' is not a UTC time like 2026-12-10T01:02:03Z")
    attach = []
    for value in fields.get("attach", []):
        match = ATTACH_RE.fullmatch(value)
        if not match:
            return Malformed("an 'attach' line is not '<sha256> <safe name>'")
        attach.append(match.groups())
    if len(attach) > ATTACH_COUNT_LIMIT:
        return Malformed(f"more than {ATTACH_COUNT_LIMIT} 'attach' lines")
    if len(body) > BODY_LIMIT:
        return Malformed(f"body is longer than {BODY_LIMIT} bytes")
    if b"\0" in body:
        return Malformed("NUL byte in the body")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return Malformed("body is not valid UTF-8")
    return Message(
        one["from"], one["to"], one["kind"], one["time"], text, reply_to, attach
    )
