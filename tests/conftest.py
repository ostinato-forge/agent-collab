"""Shared test setup: make the tool importable and give each test a mailbox."""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "collab.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import collab  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake = tmp_path / "home" / "user"
    fake.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake))
    return fake


@pytest.fixture
def box(tmp_path, home):
    return Path(collab.init_mailbox(tmp_path / "box", "cto", "astra"))


@pytest.fixture
def mailbox(box):
    with collab.Mailbox.open(box) as handle:
        yield handle


def plant(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
