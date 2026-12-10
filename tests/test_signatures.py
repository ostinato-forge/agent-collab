"""commit, sign and signatures."""

import hashlib
import os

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


def test_commit_reveal_sign_then_edit(box, home, draft):
    first = sha(draft)
    assert cli(home, "commit", "--as", "cto", "--mailbox", box, draft).code == 0  # 1
    assert cli(home, "send", "--as", "cto", "--mailbox", box, "--attach", draft, input="My draft\n").code == 0  # 2
    assert cli(home, "sign", "--as", "astra", "--mailbox", box, draft).code == 0  # 3

    out = signatures(home, box, draft)
    assert out[1] == f"sha256 {first}:"
    events = out[2:]
    assert [line.split(":")[0].strip() for line in events] == ["commit", "reveal", "sign"]
    assert events[0].startswith("  commit: message 1 by cto at ")
    assert events[1].startswith("  reveal: message 2 by cto at ")
    assert events[2].startswith("  sign: message 3 by astra at ")
    assert not any("after the reveal" in line for line in out)
    assert not any("Nothing signed" in line for line in out)

    draft.write_text("Draft two\n")
    second = sha(draft)
    edited = signatures(home, box, draft)
    assert f"Nothing signed this content: sha256 {second}" in edited
    assert not any(first in line for line in edited)

    assert cli(home, "send", "--as", "cto", "--mailbox", box, "--attach", draft, input="Second draft\n").code == 0  # 4
    assert cli(home, "commit", "--as", "cto", "--mailbox", box, draft).code == 0  # 5
    late = signatures(home, box, draft)
    assert late[1] == f"sha256 {second}:"
    assert late[2].startswith("  reveal: message 4 by cto at ")
    assert late[3].startswith("  commit: message 5 by cto at ") and late[3].endswith(", committed after the reveal")
    assert late[-1] == f"Nothing signed this content: sha256 {second}"

    everything = signatures(home, box)
    assert everything.index(f"sha256 {first}:") < everything.index(f"sha256 {second}:")


def test_signatures_of_an_empty_mailbox(box, home):
    assert signatures(home, box) == [signatures(home, box)[0], "No commits or signatures."]


def test_signatures_skip_bodies_that_do_not_match(box, home):
    with collab.Mailbox.open(box) as mailbox:
        mailbox.write_message("cto", "astra", "commit", "commit not-a-hash x\n")
        mailbox.write_message("cto", "astra", "sign", "sign\n")
    assert signatures(home, box)[1:] == ["No commits or signatures."]


def test_commit_and_sign_are_refused_on_a_closed_mailbox_and_signatures_still_work(box, home, draft):
    assert cli(home, "commit", "--as", "cto", "--mailbox", box, draft).code == 0
    assert cli(home, "end", "--mailbox", box).code == 0
    one_line_refusal(cli(home, "commit", "--as", "cto", "--mailbox", box, draft), "closed")
    one_line_refusal(cli(home, "sign", "--as", "astra", "--mailbox", box, draft), "closed")
    assert f"sha256 {sha(draft)}:" in signatures(home, box)
