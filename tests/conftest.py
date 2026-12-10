"""Shared test setup: make the tool importable and give each test a mailbox."""

import hashlib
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
    # Canonical, so private state under it is not reached through a link.
    fake = Path(os.path.realpath(tmp_path)) / "home" / "user"
    fake.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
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


UUID = "0b9c6a52-1d2e-4f3a-9b8c-7d6e5f4a3b2c"


def pin_file(home, box):
    """Where this side's pin for box lives under the test home."""
    key = hashlib.sha256(os.fsencode(os.path.realpath(box))).hexdigest()
    return Path(home) / ".local" / "state" / "agent-collab" / "pins" / key


def cli_env(home, **extra):
    """A small, known environment: no session ids leak in from the test run."""
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    env.update(extra)
    return env


class Ran:
    """A finished tool run. out and err are decoded; raw keeps the bytes."""

    def __init__(self, proc):
        self.code = proc.returncode
        self.raw = proc.stdout
        self.out = proc.stdout.decode("utf-8")
        self.err = proc.stderr.decode("utf-8", "replace")

    def __repr__(self):
        return f"Ran(code={self.code}, out={self.out!r}, err={self.err!r})"


def cli(home, *args, input=None, env=None, cwd=None, tool=TOOL):
    """Run the tool in isolated mode, the way it is installed."""
    import subprocess

    if isinstance(input, str):
        input = input.encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", str(tool), *map(str, args)],
        input=b"" if input is None else input,
        env=cli_env(home) if env is None else env,
        cwd=cwd,
        capture_output=True,
        timeout=60,
    )
    return Ran(proc)


def one_line_refusal(ran, *words):
    assert ran.code == 1, ran
    assert "Traceback" not in ran.err, ran
    assert ran.err.count("\n") == 1, ran
    for word in words:
        assert word in ran.err, ran
