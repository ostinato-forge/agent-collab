"""Writers and readers that race each other, and a peer that tampers with
files while they are being written."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import collab
from collab import CollabError, Malformed, Message, NotReady
from conftest import plant

HERE = Path(__file__).resolve().parent

# A second process that waits for a temporary file to appear in a folder,
# moves it away, and puts a symbolic link or a hard link to an outside file
# under its name. It then writes a marker file so the writer can go on.
SWAPPER = """
import os, sys, time
folder, target, how, done = sys.argv[1:5]
end = time.time() + 30
while time.time() < end:
    for name in os.listdir(folder):
        if not name.startswith(".tmp-"):
            continue
        path = os.path.join(folder, name)
        try:
            os.rename(path, os.path.join(folder, "moved" + name))
            if how == "symlink":
                os.symlink(target, path)
            else:
                os.link(target, path)
        except OSError:
            continue
        open(done, "w").close()
        raise SystemExit(0)
raise SystemExit(1)
"""


def start_swapper(folder, target, how, done):
    return subprocess.Popen(
        [sys.executable, "-I", "-c", SWAPPER, str(folder), str(target), how, str(done)]
    )


def hold_after_first_sync(monkeypatch, done):
    """Make the writer wait, after it syncs its temporary file, until the
    second process has swapped it. This makes the race certain."""
    real_fsync = os.fsync

    def fsync_then_wait(fd):
        real_fsync(fd)
        end = time.time() + 20
        while not done.exists() and time.time() < end:
            time.sleep(0.01)

    monkeypatch.setattr(collab.os, "fsync", fsync_then_wait)


def inodes_under(folder):
    found = set()
    for parent, folders, names in os.walk(folder):
        for name in folders + names:
            info = os.lstat(os.path.join(parent, name))
            found.add((info.st_dev, info.st_ino))
    return found


def same_file_key(path):
    info = os.lstat(path)
    return (info.st_dev, info.st_ino)


# Swapped temporary files -------------------------------------------------------


@pytest.mark.parametrize("how", ["symlink", "hardlink"])
def test_swapped_message_temp_never_links_an_outside_file(mailbox, box, home, tmp_path, monkeypatch, how):
    target = home / ".bashrc"
    target.write_text("# original\n")
    done = tmp_path / "swapped"
    swapper = start_swapper(box / "msg", target, how, done)
    hold_after_first_sync(monkeypatch, done)
    try:
        number = mailbox.write_message("cto", "astra", "inform", "hello\n")
    except CollabError as err:
        assert "replaced" in str(err)
        number = None
    monkeypatch.undo()
    assert swapper.wait(timeout=30) == 0
    assert target.read_text() == "# original\n"
    assert os.stat(target).st_nlink == 1
    assert same_file_key(target) not in inodes_under(box)
    for name in os.listdir(box / "msg"):
        if name.endswith(".msg"):
            assert not os.path.islink(box / "msg" / name)
    if number is not None:
        assert mailbox.load_message(number).body == "hello\n"


@pytest.mark.parametrize("how", ["symlink", "hardlink"])
def test_swapped_attachment_temp_never_links_an_outside_file(mailbox, box, home, tmp_path, monkeypatch, how):
    target = home / "victim.txt"
    target.write_text("victim\n")
    source = tmp_path / "report.md"
    source.write_bytes(os.urandom(64 * 1024))
    done = tmp_path / "swapped"
    swapper = start_swapper(box / "files", target, how, done)
    hold_after_first_sync(monkeypatch, done)
    try:
        stored = mailbox.store_attachment(source)
    except CollabError as err:
        assert "replaced" in str(err)
        stored = None
    monkeypatch.undo()
    assert swapper.wait(timeout=30) == 0
    assert target.read_text() == "victim\n"
    assert os.stat(target).st_nlink == 1
    assert same_file_key(target) not in inodes_under(box)
    if stored is not None:
        assert Path(mailbox.attachment_path(*stored)).read_bytes() == source.read_bytes()


# Planted links to the writer's temporary file ----------------------------------------


def plant_link_after_first_sync(monkeypatch, folder, name_for):
    """After the writer syncs its temporary file, hard link it to another name."""
    real_fsync = os.fsync
    planted = []

    def fsync_then_plant(fd):
        real_fsync(fd)
        if planted:
            return
        for name in os.listdir(folder):
            if name.startswith(".tmp-"):
                os.link(folder / name, folder / name_for)
                planted.append(name_for)

    monkeypatch.setattr(collab.os, "fsync", fsync_then_plant)
    return planted


def test_extra_link_to_the_temp_file_is_not_taken_for_success(mailbox, box, monkeypatch):
    assert mailbox.write_message("cto", "astra", "inform", "first\n") == 1
    mailbox._next_id = 1  # as if another writer had just taken id 1
    planted = plant_link_after_first_sync(monkeypatch, box / "msg", "planted")
    with pytest.raises(CollabError, match="links"):
        mailbox.write_message("cto", "astra", "inform", "second\n")
    monkeypatch.undo()
    assert planted == ["planted"]
    assert mailbox.load_message(1).body == "first\n"


def test_planted_link_under_the_target_name_holds_the_writers_message(mailbox, box, monkeypatch):
    # The same state as a link that worked but reported the name as taken:
    # the name is the writer's own file, so the message is delivered.
    mailbox._next_id = 1
    plant_link_after_first_sync(monkeypatch, box / "msg", "1.msg")
    number = mailbox.write_message("cto", "astra", "inform", "mine\n")
    monkeypatch.undo()
    assert number == 1
    assert mailbox.load_message(1).body == "mine\n"
    assert os.stat(box / "msg" / "1.msg").st_nlink == 1


# A writer killed between link and unlink -----------------------------------------------


def test_message_left_by_a_killed_writer_is_not_ready_then_cleaned(mailbox, box):
    mailbox.write_message("cto", "astra", "inform", "one\n")
    os.link(box / "msg" / "1.msg", box / "msg" / ".tmp-deadwriter")
    result = mailbox.load_message(1)
    assert isinstance(result, NotReady) and result.id == 1
    later = time.time() + collab.STALE_TEMP_AGE + 1
    result = mailbox.load_message(1, at=later)
    assert isinstance(result, Message) and result.body == "one\n"
    assert not (box / "msg" / ".tmp-deadwriter").exists()
    assert isinstance(mailbox.load_message(1), Message)


def test_attachment_left_by_a_killed_writer_is_not_ready_then_cleaned(mailbox, box, tmp_path):
    source = tmp_path / "a.md"
    source.write_bytes(b"content")
    sha, name = mailbox.store_attachment(source)
    os.link(box / "files" / sha / name, box / "files" / ".tmp-deadwriter")
    with pytest.raises(CollabError, match="still being written"):
        mailbox.attachment_path(sha, name)
    later = time.time() + collab.STALE_TEMP_AGE + 1
    assert Path(mailbox.attachment_path(sha, name, at=later)).read_bytes() == b"content"
    assert not (box / "files" / ".tmp-deadwriter").exists()


# Unsafe entries in msg/ -------------------------------------------------------------------


def make_symlink(box, tmp_path):
    outside = tmp_path / "outside.msg"
    outside.write_bytes(b"from: cto\nto: astra\nkind: inform\ntime: 2026-12-10T01:02:03Z\n\nx\n")
    os.symlink(outside, box / "msg" / "7.msg")


def make_two_links(box, tmp_path):
    plant(box / "msg" / "7.msg", b"from: cto\nto: astra\nkind: inform\ntime: 2026-12-10T01:02:03Z\n\nx\n")
    os.link(box / "msg" / "7.msg", tmp_path / "kept")


def make_folder(box, tmp_path):
    os.mkdir(box / "msg" / "7.msg")


def make_fifo(box, tmp_path):
    os.mkfifo(box / "msg" / "7.msg", 0o600)


UNSAFE = {
    "symbolic link": (make_symlink, "symbolic link"),
    "two links": (make_two_links, "2 links"),
    "folder": (make_folder, "not a regular file"),
    "fifo": (make_fifo, "not a regular file"),
}


@pytest.mark.parametrize("case", sorted(UNSAFE))
def test_unsafe_entry_in_msg_is_malformed_and_the_next_id_still_works(mailbox, box, tmp_path, case):
    make, reason = UNSAFE[case]
    make(box, tmp_path)
    result = mailbox.load_message(7)
    assert isinstance(result, Malformed) and result.id == 7
    assert reason in result.reason
    assert mailbox.write_message("cto", "astra", "inform", "next\n") == 8
    assert mailbox.load_message(8).body == "next\n"


def test_message_owned_by_another_user_is_malformed(mailbox, monkeypatch):
    mailbox.write_message("cto", "astra", "inform", "x")
    real = os.geteuid()
    monkeypatch.setattr(collab, "current_uid", lambda: real + 1)
    result = mailbox.load_message(1)
    assert isinstance(result, Malformed) and "another user" in result.reason


def test_unreadable_message_is_malformed(mailbox, box):
    if os.geteuid() == 0:
        pytest.skip("root ignores file modes")
    mailbox.write_message("cto", "astra", "inform", "x")
    os.chmod(box / "msg" / "1.msg", 0)
    result = mailbox.load_message(1)
    assert isinstance(result, Malformed) and "permission denied" in result.reason


# Readers during writes ---------------------------------------------------------------------


def test_readers_during_two_writers_never_see_an_error(box):
    count = 300
    writers = [
        subprocess.Popen([sys.executable, str(HERE / "write_many.py"), str(box), a, b, str(count)])
        for a, b in (("cto", "astra"), ("astra", "cto"))
    ]
    loaded, not_ready = set(), 0
    end = time.time() + 120
    with collab.Mailbox.open(box) as mailbox:
        while len(loaded) < 2 * count and time.time() < end:
            for number in mailbox.list_messages():
                if number in loaded:
                    continue
                result = mailbox.load_message(number)
                if isinstance(result, NotReady):
                    not_ready += 1
                    continue
                assert isinstance(result, Message), result
                loaded.add(number)
    assert [p.wait(timeout=60) for p in writers] == [0, 0]
    assert loaded == set(range(1, 2 * count + 1))
