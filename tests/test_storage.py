"""Safe storage: folder handles, checked opens and atomic writes."""

import os
import stat

import pytest

import collab
from collab import CollabError, Folder


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.fixture
def folder(tmp_path):
    base = tmp_path / "base"
    base.mkdir(mode=0o700)
    with Folder.open(base) as handle:
        yield handle


@pytest.mark.parametrize("umask", [0o000, 0o077, 0o022])
def test_folders_and_files_get_exact_modes_whatever_the_umask(tmp_path, umask):
    base = tmp_path / "base"
    base.mkdir()
    old = os.umask(umask)
    try:
        with Folder.open(base) as handle:
            with handle.make_folder("sub") as sub:
                sub.write("data.txt", b"hello")
    finally:
        os.umask(old)
    assert mode(base / "sub") == 0o700
    assert mode(base / "sub" / "data.txt") == 0o600


def test_write_is_atomic_and_leaves_no_temporary_file(folder):
    folder.write("a.txt", b"one")
    folder.write("a.txt", b"two")
    assert folder.read("a.txt", 100) == b"two"
    assert sorted(folder.names()) == ["a.txt"]


def test_read_stops_at_the_limit(folder):
    folder.write("a.txt", b"x" * 50)
    assert folder.read("a.txt", 10) == b"x" * 10


def test_symbolic_link_is_refused(folder, tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"secret")
    os.symlink(target, os.path.join(folder.path, "link"))
    with pytest.raises(CollabError, match="symbolic link"):
        folder.read("link", 100)


def test_symbolic_link_to_a_folder_is_refused(folder, tmp_path):
    os.symlink(tmp_path, os.path.join(folder.path, "dirlink"))
    with pytest.raises(CollabError, match="symbolic link|not a folder"):
        folder.subfolder("dirlink")


def test_hard_link_is_refused(folder, tmp_path):
    folder.write("a.txt", b"data")
    os.link(os.path.join(folder.path, "a.txt"), tmp_path / "other")
    with pytest.raises(CollabError, match="2 links"):
        folder.read("a.txt", 100)


def test_file_owned_by_another_user_is_refused(folder, monkeypatch):
    folder.write("a.txt", b"data")
    real = os.geteuid()
    monkeypatch.setattr(collab, "current_uid", lambda: real + 1)
    with pytest.raises(CollabError, match="another user"):
        folder.read("a.txt", 100)


def test_fifo_is_refused_without_blocking(folder):
    os.mkfifo(os.path.join(folder.path, "pipe"), 0o600)
    with pytest.raises(CollabError, match="not a regular file"):
        folder.read("pipe", 100)


def test_missing_file_error_names_the_file(folder):
    with pytest.raises(CollabError, match="nothing.txt"):
        folder.read("nothing.txt", 100)


def test_permission_denied_names_the_file_and_causes(folder):
    if os.geteuid() == 0:
        pytest.skip("root ignores file modes")
    folder.write("a.txt", b"data")
    os.chmod(os.path.join(folder.path, "a.txt"), 0o000)
    with pytest.raises(CollabError, match="a.txt.*SELinux"):
        folder.read("a.txt", 100)


def test_existing_folder_is_refused_by_make_folder(folder):
    folder.make_folder("sub").close()
    with pytest.raises(CollabError, match="already exists"):
        folder.make_folder("sub")
