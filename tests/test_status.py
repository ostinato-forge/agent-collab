"""status, and a full exchange through the command line."""

import json
import os
import re
import subprocess
import sys

import pytest

import collab
from conftest import ROOT, UUID, cli, cli_env, plant


def status(home, box):
    ran = cli(home, "status", "--mailbox", box)
    assert ran.code == 0, ran
    assert "Traceback" not in ran.err
    return ran.out


def lines(out):
    return out.rstrip("\n").split("\n")


def test_status_of_a_new_mailbox(box, home):
    out = status(home, box)
    assert lines(out)[:4] == [
        f"mailbox {box}",
        "state: open",
        f"format: {collab.FORMAT_VERSION}",
        lines(out)[3],
    ]
    assert re.fullmatch(r"size: \d+ bytes", lines(out)[3])
    assert "astra: agent codex, not joined, not listening, 0 unread" in lines(out)
    assert "cto: agent claude, not joined, not listening, 0 unread" in lines(out)
    assert "open requests: none" in lines(out)
    assert "malformed files: none" in lines(out)


def test_status_lists_roles_in_a_stable_order(box, home):
    out = lines(status(home, box))
    assert out.index("astra: agent codex, not joined, not listening, 0 unread") < out.index(
        "cto: agent claude, not joined, not listening, 0 unread"
    )
    assert status(home, box) == status(home, box)


def test_status_shows_listening_when_a_lock_is_held(box, home):
    code = (
        "import fcntl, sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "import collab\n"
        f"with collab.Mailbox.open({str(box)!r}) as m:\n"
        "    fd = m.open_lock('cto', create=True)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('ready', flush=True)\n"
        "sys.stdin.read()\n"
    )
    helper = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert helper.stdout.readline() == "ready\n"
        assert "cto: agent claude, not joined, listening, 0 unread" in lines(status(home, box))
    finally:
        helper.stdin.close()
        helper.wait(timeout=30)
    assert "cto: agent claude, not joined, not listening, 0 unread" in lines(status(home, box))


def test_status_lists_malformed_and_not_ready_files(box, home):
    plant(box / "msg" / "1.msg", b"garbage")
    plant(box / "msg" / "2.msg", b"from: cto\nto: astra\nkind: inform\ntime: 2026-12-10T01:02:03Z\n\nx\n")
    os.link(box / "msg" / "2.msg", box / "msg" / ".tmp-writer")
    out = lines(status(home, box))
    assert "malformed 1: no blank line after the header" in out
    assert "not ready 2: still being written" in out


STATE_FILES = {
    "missing": None,
    "empty": b"",
    "not JSON": b"{trouble",
    "deep list": b"[" * 100000,
    "deep trouble": b'{"trouble": ' + b"[" * 5000 + b"]" * 5000 + b"}",
    "a list": b"[1, 2]",
    "not UTF-8": b'{"trouble": "\xff"}',
    "large": b'{"trouble": "' + b"x" * (200 * 1024) + b'"}',
}


@pytest.mark.parametrize("case", sorted(STATE_FILES))
def test_status_tolerates_any_state_json(box, home, case):
    if STATE_FILES[case] is not None:
        plant(box / "roles" / "astra" / "state.json", STATE_FILES[case])
    out = status(home, box)
    assert "astra: agent codex" in out


def test_status_shows_trouble_escaped(box, home):
    plant(box / "roles" / "astra" / "state.json", json.dumps(
        {"alive": "2026-12-10T01:02:03Z", "trouble": "no shown for 12 minutes\x1b[2J\nfake line"}
    ).encode())
    out = lines(status(home, box))
    trouble = [line for line in out if line.startswith("astra trouble: ")]
    assert len(trouble) == 1
    assert "no shown for 12 minutes" in trouble[0] and "\x1b" not in trouble[0]
    assert "fake line" in trouble[0]


def test_status_works_on_a_closed_mailbox(box, home):
    assert cli(home, "end", "--mailbox", box).code == 0
    assert "state: closed" in lines(status(home, box))


def read_body(out):
    """The body read printed: after the rule line, up to the first
    attachment line or the end line."""
    token = re.match(r"\[collab ([0-9a-f]{16}) begin\]", out).group(1)
    after = out.split(collab.READ_RULE + "\n", 1)[1]
    end = after.rindex(f"[collab {token} end]")
    body = after[:end]
    cut = body.find("attachment: ")
    return body if cut < 0 else body[:cut]


def test_full_exchange(tmp_path, home):
    env = cli_env(home)
    init = cli(home, "init", tmp_path / "box", "--me", "cto", "--peer", "astra")
    assert init.code == 0, init
    box = os.path.realpath(tmp_path / "box")
    assert cli(home, "join", "--as", "cto", "--mailbox", box,
               env={**env, "CLAUDE_CODE_SESSION_ID": UUID}).code == 0
    assert cli(home, "join", "--as", "astra", "--mailbox", box,
               env={**env, "CODEX_THREAD_ID": UUID}).code == 0

    attachment = tmp_path / "design-v3.md"
    attachment.write_bytes(bytes(range(256)) * 40 + "caf\u00e9\n".encode())
    body = "Review design v3\nPlease check section 4.\n\tIndented line, caf\u00e9.\n"
    body_file = tmp_path / "body.md"
    body_file.write_text(body)
    sent = cli(home, "send", "--as", "cto", "--mailbox", box, "--request",
               "--attach", attachment, "--file", body_file)
    assert sent.code == 0 and sent.out == "sent 1\n", sent

    before = lines(status(home, box))
    assert "astra: agent codex, joined at " in "\n".join(before)
    assert any(re.fullmatch(r"astra: agent codex, joined at \S+Z, not listening, 1 unread", line) for line in before)
    assert any(re.fullmatch(r"open request 1: from cto to astra, \d+ minutes old: Review design v3", line)
               for line in before)

    got = cli(home, "read", "--as", "astra", "--mailbox", box)
    assert got.code == 0, got
    assert read_body(got.out) == body
    paths = re.findall(r"^attachment: (\S+), (\d+) bytes, sha256 ([0-9a-f]{64})", got.out, re.M)
    assert len(paths) == 1
    path, size, sha = paths[0]
    assert open(path, "rb").read() == attachment.read_bytes()
    assert int(size) == attachment.stat().st_size
    assert "Unread messages left for astra: 0" in got.out

    reply = "Looks good\nOne note on section 4.\n"
    replied = cli(home, "send", "--as", "astra", "--mailbox", box, "--reply-to", "1", input=reply)
    assert replied.code == 0 and replied.out == "sent 2\n", replied

    back = cli(home, "read", "--as", "cto", "--mailbox", box)
    assert back.code == 0
    assert "message 2 from astra to cto, kind reply" in back.out and ", reply to 1" in back.out
    assert read_body(back.out) == reply

    after = lines(status(home, box))
    assert "open requests: none" in after
    assert any(re.fullmatch(r"astra: agent codex, joined at \S+Z, not listening, 0 unread", line) for line in after)
    assert any(re.fullmatch(r"cto: agent claude, joined at \S+Z, not listening, 0 unread", line) for line in after)
    assert "malformed files: none" in after
