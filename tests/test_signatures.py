"""commit, sign and signatures."""

import hashlib
import os
import re

import pytest

import collab
from conftest import cli, one_line_refusal

CLAIMS = "These records are claims by the roles, not proof."


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def message(box, number):
    with collab.Mailbox.open(box, require_open=False) as mailbox:
        return mailbox.load_message(number)


def signatures(home, box, *extra):
    ran = cli(home, "signatures", "--mailbox", box, *extra)
    assert ran.code == 0, ran
    assert ran.out.split("\n")[0].startswith(CLAIMS)
    return ran.out.rstrip("\n").split("\n")


@pytest.fixture
def draft(tmp_path):
    path = tmp_path / "draft.md"
    path.write_text("Draft one\n")
    return path


def test_commit_sends_only_the_hash_and_name(box, home, draft):
    ran = cli(home, "commit", "--as", "cto", "--mailbox", box, draft)
    assert ran.code == 0 and ran.out == "sent 1\n", ran
    sent = message(box, 1)
    assert (sent.kind, sent.sender, sent.to) == ("commit", "cto", "astra")
    assert sent.body == f"commit {sha(draft)} draft.md"
    assert sent.attach == []
    assert os.listdir(box / "files") == []


def test_commit_uses_a_safe_name(box, home, tmp_path):
    odd = tmp_path / "$(touch x) plan.md"
    odd.write_text("x")
    assert cli(home, "commit", "--as", "cto", "--mailbox", box, odd).code == 0
    assert message(box, 1).body == f"commit {sha(odd)} __touch_x__plan.md"


def test_sign_stores_the_file_and_names_its_hash(box, home, draft):
    ran = cli(home, "sign", "--as", "astra", "--mailbox", box, draft)
    assert ran.code == 0 and ran.out == "sent 1\n", ran
    sent = message(box, 1)
    assert (sent.kind, sent.sender, sent.to) == ("sign", "astra", "cto")
    assert sent.body == f"sign {sha(draft)} draft.md"
    assert sent.attach == [(sha(draft), "draft.md")]
    assert (box / "files" / sha(draft) / "draft.md").read_bytes() == draft.read_bytes()


def test_sign_refuses_a_hidden_home_file(box, home):
    (home / ".ssh").mkdir()
    key = home / ".ssh" / "known_hosts"
    key.write_text("x")
    one_line_refusal(cli(home, "sign", "--as", "astra", "--mailbox", box, key), "hidden folder")


@pytest.mark.parametrize("command", ["commit", "sign"])
def test_unknown_role_is_refused(box, home, draft, command):
    one_line_refusal(cli(home, command, "--as", "nobody", "--mailbox", box, draft), "not a role")


EVENT_RE = re.compile(r"(\d+) ([a-z][a-z0-9-]*) (\S+Z) (commit|reveal|sign) ([0-9a-f]{12}) (\S+)(, .*)?")
IGNORED_RE = re.compile(r"(\d+) ([a-z][a-z0-9-]*) (\S+Z) ignored (commit|sign): (.+)")


def events(lines):
    """(id, role, event, short hash, name, note) for each timeline line."""
    found = []
    for line in lines:
        match = EVENT_RE.fullmatch(line)
        if match:
            number, role, _, event, short, name, note = match.groups()
            found.append((int(number), role, event, short, name, (note or "")[2:]))
    return found


def ignored(lines):
    return [(int(m.group(1)), m.group(4), m.group(5)) for m in map(IGNORED_RE.fullmatch, lines) if m]


def test_commit_reveal_sign_then_edit(box, home, draft):
    first = sha(draft)
    assert cli(home, "commit", "--as", "cto", "--mailbox", box, draft).code == 0  # 1
    assert cli(home, "send", "--as", "cto", "--mailbox", box, "--attach", draft, input="My draft\n").code == 0  # 2
    assert cli(home, "sign", "--as", "astra", "--mailbox", box, draft).code == 0  # 3

    out = signatures(home, box, draft)
    assert f"sha256 {first}" in out[1]
    assert events(out) == [
        (1, "cto", "commit", first[:12], "draft.md", ""),
        (2, "cto", "reveal", first[:12], "draft.md", ""),
        (3, "astra", "sign", first[:12], "draft.md", ""),
    ]
    assert not any("Nothing signed" in line for line in out)

    draft.write_text("Draft two\n")
    second = sha(draft)
    edited = signatures(home, box, draft)
    assert f"Nothing signed this content: sha256 {second}" in edited
    assert events(edited) == []

    assert cli(home, "send", "--as", "cto", "--mailbox", box, "--attach", draft, input="Second draft\n").code == 0  # 4
    assert cli(home, "commit", "--as", "cto", "--mailbox", box, draft).code == 0  # 5
    late = signatures(home, box, draft)
    assert events(late) == [
        (4, "cto", "reveal", second[:12], "draft.md", ""),
        (5, "cto", "commit", second[:12], "draft.md", "committed after the reveal"),
    ]
    assert late[-1] == f"Nothing signed this content: sha256 {second}"

    everything = events(signatures(home, box))
    assert [number for number, *_ in everything] == [1, 2, 3, 4, 5]


def test_a_sign_before_any_reveal_is_marked(box, home, draft):
    assert cli(home, "sign", "--as", "astra", "--mailbox", box, draft).code == 0  # 1
    assert cli(home, "commit", "--as", "cto", "--mailbox", box, draft).code == 0  # 2
    assert cli(home, "sign", "--as", "cto", "--mailbox", box, draft).code == 0  # 3
    short = sha(draft)[:12]
    assert events(signatures(home, box)) == [
        (1, "astra", "reveal", short, "draft.md", ""),
        (1, "astra", "sign", short, "draft.md", "signed before any reveal"),
        (2, "cto", "commit", short, "draft.md", "committed after the reveal"),
        (3, "cto", "sign", short, "draft.md", ""),
    ]


def test_signatures_of_an_empty_mailbox(box, home):
    assert signatures(home, box)[1:] == ["No commits or signatures."]


def test_a_sign_whose_body_does_not_match_its_attachment_is_ignored(box, home, draft, tmp_path):
    other = tmp_path / "other.md"
    other.write_text("Other\n")
    with collab.Mailbox.open(box) as mailbox:
        stored = mailbox.store_attachment(other)
        mailbox.write_message("astra", "cto", "sign", f"sign {sha(draft)} draft.md", attach=[stored])  # 1
        mailbox.write_message("cto", "astra", "commit", "commit not-a-hash x\n")  # 2
        mailbox.write_message("cto", "astra", "sign", "sign\n")  # 3
        mailbox.write_message("cto", "astra", "commit", f"commit {sha(draft)} draft.md\n")  # 4: not the exact form
    out = signatures(home, box)
    assert events(out) == [(1, "astra", "reveal", sha(other)[:12], "other.md", "")]
    assert [(number, kind) for number, kind, _ in ignored(out)] == [(1, "sign"), (2, "commit"), (3, "sign"), (4, "commit")]
    assert "attachment" in ignored(out)[0][2]
    assert f"Nothing signed this content: sha256 {sha(draft)}" in signatures(home, box, draft)


@pytest.mark.parametrize("source", ["/proc/self/environ", "/dev/null"])
def test_commit_runs_the_source_checks(box, home, source):
    one_line_refusal(cli(home, "commit", "--as", "cto", "--mailbox", box, source), "under /")
    assert os.listdir(box / "msg") == []


def test_commit_refuses_a_hidden_home_file(box, home):
    (home / ".ssh").mkdir()
    key = home / ".ssh" / "known_hosts"
    key.write_text("synthetic host key\n")
    one_line_refusal(cli(home, "commit", "--as", "cto", "--mailbox", box, key), "hidden folder")
    assert os.listdir(box / "msg") == []


def test_commit_and_sign_are_refused_on_a_closed_mailbox_and_signatures_still_work(box, home, draft):
    assert cli(home, "commit", "--as", "cto", "--mailbox", box, draft).code == 0
    assert cli(home, "end", "--mailbox", box).code == 0
    one_line_refusal(cli(home, "commit", "--as", "cto", "--mailbox", box, draft), "closed")
    one_line_refusal(cli(home, "sign", "--as", "astra", "--mailbox", box, draft), "closed")
    assert events(signatures(home, box)) == [(1, "cto", "commit", sha(draft)[:12], "draft.md", "")]
