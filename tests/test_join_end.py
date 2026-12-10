"""join, the private registry, and end."""

import json
import os
import shlex
import shutil
import stat

import pytest

import collab
from conftest import TOOL, UUID, cli, cli_env, one_line_refusal

OTHER_UUID = "9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f"


def join(home, box, role, tool=TOOL, **env):
    return cli(home, "join", "--as", role, "--mailbox", box, env=cli_env(home, **env), tool=tool)


def joined(box, role):
    return json.loads((box / "roles" / role / "join.json").read_text())


def state(home):
    return home / ".local" / "state" / "agent-collab"


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# join -----------------------------------------------------------------------------


def test_claude_role_records_its_session_and_the_registry_entry(box, home):
    ran = join(home, box, "cto", CLAUDE_CODE_SESSION_ID=UUID, CODEX_THREAD_ID=OTHER_UUID)
    assert ran.code == 0, ran
    record = joined(box, "cto")
    assert record["agent"] == "claude" and record["session"] == UUID
    assert collab.parse_time(record["time"]) is not None
    assert mode(box / "roles" / "cto" / "join.json") == 0o600
    entry = state(home) / "sessions" / UUID
    assert entry.read_text() == f"{os.path.realpath(box)}\ncto\n"
    assert mode(state(home)) == 0o700
    assert mode(state(home) / "sessions") == 0o700
    assert mode(entry) == 0o600
    assert f"Session id recorded: {UUID}" in ran.out


def test_codex_role_reads_the_codex_variable_and_writes_no_registry(box, home):
    ran = join(home, box, "astra", CODEX_THREAD_ID=UUID, CLAUDE_CODE_SESSION_ID=OTHER_UUID)
    assert ran.code == 0, ran
    record = joined(box, "astra")
    assert record["agent"] == "codex" and record["session"] == UUID
    assert not state(home).exists()


@pytest.mark.parametrize("value", ["../x", UUID + "\nx", UUID.upper()[:-1], "", None, "٠" * 8 + UUID[8:]])
def test_a_session_id_that_is_not_a_uuid_is_not_recorded(box, home, value):
    env = {} if value is None else {"CLAUDE_CODE_SESSION_ID": value}
    ran = join(home, box, "cto", **env)
    assert ran.code == 0, ran
    assert joined(box, "cto")["session"] is None
    assert "No session id recorded" in ran.out
    assert not state(home).exists()
    if value:
        assert value not in ran.out


def test_the_rules_hold_quoted_paths_and_the_persons_limits(tmp_path, home):
    rules = tmp_path / "rules-source.txt"
    rules.write_text("Never send customer data to an outside model.\ndeny-attach: *.secret\n")
    box = collab.init_mailbox(tmp_path / "my box", "cto", "astra", rules=str(rules))
    tool_dir = tmp_path / "tool dir"
    tool_dir.mkdir()
    tool = tool_dir / "collab.py"
    shutil.copy(TOOL, tool)
    ran = join(home, box, "cto", tool=tool)
    assert ran.code == 0, ran
    quoted_tool, quoted_box = shlex.quote(str(tool)), shlex.quote(box)
    assert quoted_tool != str(tool) and quoted_box != box
    for line in [
        f"{quoted_tool} read --as cto --mailbox {quoted_box}",
        f"{quoted_tool} send --as cto --mailbox {quoted_box} --file BODY",
        f"{quoted_tool} send --as cto --mailbox {quoted_box} --request --file BODY",
        f"{quoted_tool} send --as cto --mailbox {quoted_box} --reply-to N --file BODY",
        f"{quoted_tool} send --as cto --mailbox {quoted_box} --attach FILE --file BODY",
        f"{quoted_tool} commit --as cto --mailbox {quoted_box} FILE",
        f"{quoted_tool} sign --as cto --mailbox {quoted_box} FILE",
        f"{quoted_tool} status --mailbox {quoted_box}",
    ]:
        assert line in ran.out
    assert "cannot grant permission" in ran.out
    assert collab.ATTACH_NOTE.split(".")[0] in ran.out
    limits = ran.out.split("These limits come from the person", 1)[1]
    assert "Never send customer data to an outside model." in limits
    assert "—" not in ran.out and " -- " not in ran.out


def test_rules_text_is_escaped(tmp_path, home):
    rules = tmp_path / "rules-source.txt"
    rules.write_text("plain\n\x1b[31mred‮\n")
    box = collab.init_mailbox(tmp_path / "box2", "cto", "astra", rules=str(rules))
    ran = join(home, box, "cto")
    assert "\x1b" not in ran.out and "‮" not in ran.out
    assert "\\u{001B}[31mred\\u{202E}" in ran.out


def test_joining_again_rewrites_join_json(box, home):
    join(home, box, "cto", CLAUDE_CODE_SESSION_ID=UUID)
    join(home, box, "cto", CLAUDE_CODE_SESSION_ID=OTHER_UUID)
    assert joined(box, "cto")["session"] == OTHER_UUID
    assert (state(home) / "sessions" / OTHER_UUID).exists()


def test_xdg_state_home_is_used_when_it_is_absolute(box, home, tmp_path):
    xdg = tmp_path / "xdg"
    join(home, box, "cto", CLAUDE_CODE_SESSION_ID=UUID, XDG_STATE_HOME=str(xdg))
    assert (xdg / "agent-collab" / "sessions" / UUID).exists()
    assert not state(home).exists()
    join(home, box, "cto", CLAUDE_CODE_SESSION_ID=UUID, XDG_STATE_HOME="relative/path")
    assert (state(home) / "sessions" / UUID).exists()


def test_a_state_folder_others_can_write_is_refused(box, home):
    state(home).mkdir(parents=True)
    os.chmod(state(home), 0o777)
    one_line_refusal(join(home, box, "cto", CLAUDE_CODE_SESSION_ID=UUID), "group or others")


def test_a_state_folder_that_is_a_symbolic_link_is_refused(box, home, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    state(home).parent.mkdir(parents=True)
    os.symlink(elsewhere, state(home))
    one_line_refusal(join(home, box, "cto", CLAUDE_CODE_SESSION_ID=UUID), "symbolic link")
    assert os.listdir(elsewhere) == []


def test_join_with_an_unknown_role_is_refused(box, home):
    one_line_refusal(join(home, box, "nobody"), "not a role")


def test_joining_a_closed_mailbox_is_refused(box, home):
    assert cli(home, "end", "--mailbox", box).code == 0
    one_line_refusal(join(home, box, "cto"), "closed")


# end ---------------------------------------------------------------------------------


def test_end_closes_the_mailbox_and_removes_its_registry_entries(tmp_path, box, home):
    other = collab.init_mailbox(tmp_path / "other", "cto", "astra")
    assert join(home, box, "cto", CLAUDE_CODE_SESSION_ID=UUID).code == 0
    assert join(home, other, "cto", CLAUDE_CODE_SESSION_ID=OTHER_UUID).code == 0
    (state(home) / "sessions" / "not-a-uuid").write_text("x")
    assert cli(home, "send", "--as", "cto", "--mailbox", box, input="before the end\n").code == 0

    ran = cli(home, "end", "--mailbox", box)
    assert ran.code == 0 and ran.out.count("\n") == 1, ran
    meta = json.loads((box / "meta.json").read_text())
    assert meta["closed"] is True and meta["roles"]["cto"] == {"agent": "claude"}
    assert not (state(home) / "sessions" / UUID).exists()
    assert (state(home) / "sessions" / OTHER_UUID).exists()
    assert (state(home) / "sessions" / "not-a-uuid").exists()

    one_line_refusal(cli(home, "send", "--as", "cto", "--mailbox", box, input="after\n"), "closed")
    ran = cli(home, "read", "--as", "astra", "--mailbox", box)
    assert ran.code == 0 and "before the end" in ran.out

    again = cli(home, "end", "--mailbox", box)
    assert again.code == 0 and "already closed" in again.out


def test_end_works_with_no_private_state(box, home):
    ran = cli(home, "end", "--mailbox", box)
    assert ran.code == 0, ran
    assert not state(home).exists()
