"""Tests for multi-agent rooms, filebridge, roundtable, and 3-role collab workflows."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agentchat
import broker
import brokerctl
import codexbridge
import collab
import collab_watch
import filebridge
import roundtable


def start_test_broker(token: str = "test-token-1234567890") -> tuple[broker.BrokerHTTPServer, int, threading.Thread]:
    store = broker.MessageStore()
    server = broker.BrokerHTTPServer(("127.0.0.1", 0), broker.BrokerHandler, store=store,
                                     auth_token=token, require_auth=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, port, thread


def http_json(port: int, path: str, token: str, payload: dict | None = None) -> tuple[int, dict]:
    req = Request(f"http://127.0.0.1:{port}{path}", headers={"X-Agent-Collab-Token": token})
    if payload is not None:
        req.data = json.dumps(payload).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    with urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


# ---------- broker.py multi-recipient rooms + dedupe ----------

def test_broker_send_many_and_deduped_history():
    token = "room-token-1234567890"
    server, port, _ = start_test_broker(token)
    try:
        status, sent = http_json(port, "/send", token, {
            "to_roles": ["codex", "claude", "gemini"],
            "from": "operator",
            "body": "Pick our contest idea",
            "kind": "chat",
            "channel": "room:contest",
            "response": {"ack_timeout": 30, "progress_timeout": 120, "max_nudges": 1},
        })
        assert status == 201
        assert sent["count"] == 3
        assert sent["to_roles"] == ["codex", "claude", "gemini"]
        assert all(m["turn_id"] == sent["turn_id"] for m in sent["messages"])
        assert all(m["response_required"] is True for m in sent["messages"])

        # Each recipient gets its own delivery via /recv
        for role in ("codex", "claude", "gemini"):
            _, r = http_json(port, f"/recv?role={role}&channel=room:contest", token)
            assert len(r["messages"]) == 1
            assert r["messages"][0]["to"] == role
            assert r["messages"][0]["from"] == "operator"

        # Raw history has 3 entries; deduped history collapses into 1 turn
        _, raw_hist = http_json(port, "/history?channel=room:contest", token)
        assert raw_hist["count"] == 3
        _, deduped_hist = http_json(port, "/history?channel=room:contest&dedupe=1", token)
        assert deduped_hist["count"] == 1
        assert deduped_hist["messages"][0]["to_roles"] == ["codex", "claude", "gemini"]

        # Response tracking created 3 independent response records
        _, responses = http_json(port, "/responses?channel=room:contest", token)
        assert len(responses["responses"]) == 3
    finally:
        server.shutdown()
        server.server_close()


def test_brokerctl_parse_room_input():
    peers = ["gemini", "codex", "claude"]
    assert brokerctl.parse_room_input("hello all", peers) == (["gemini", "codex", "claude"], "hello all")
    assert brokerctl.parse_room_input("@codex check tests", peers) == (["codex"], "check tests")
    assert brokerctl.parse_room_input("@codex,@claude compare", peers) == (["codex", "claude"], "compare")
    with pytest.raises(ValueError, match="unknown room peer"):
        brokerctl.parse_room_input("@stranger hi", peers)


# ---------- codexbridge.py multi-peer room ----------

def test_codexbridge_multi_peer_room(tmp_path: Path):
    token = "codex-room-token-123456"
    server, port, _ = start_test_broker(token)
    try:
        client = codexbridge.BrokerClient(port, token)
        delivered: list[dict] = []

        def fake_deliver(thread: str, repo: Path, msg: dict, timeout: float):
            delivered.append(msg)
            return None

        args = argparse.Namespace(
            thread="thread-1",
            repo=tmp_path,
            role="codex",
            peer="builder",
            peers="operator,gemini,claude",
            channel="room:contest",
            port=port,
            token_file=tmp_path / "tok",
            max_messages=2,
            max_runtime=10,
            queue_timeout=5,
            after_id=None,
            generation=None,
            from_now=False,
            resume_on_request=False,
            resume_on_response=False,
            resume_on_alert=False,
            nudge_resume=False,
        )

        reports: list[dict] = []
        worker = threading.Thread(
            target=codexbridge.run_bridge,
            args=(args, client),
            kwargs={"deliver": fake_deliver, "report": reports.append},
            daemon=True,
        )
        worker.start()
        time.sleep(0.2)

        http_json(port, "/send", token, {
            "to": "codex", "from": "gemini", "body": "msg from gemini",
            "kind": "chat", "channel": "room:contest",
        })
        http_json(port, "/send", token, {
            "to": "codex", "from": "claude", "body": "msg from claude",
            "kind": "chat", "channel": "room:contest",
        })
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert [m["from"] for m in delivered] == ["gemini", "claude"]

        # notify_stop should fan out to all 3 peers
        _, hist = http_json(port, "/history?channel=room:contest&kind=signal&from=codex&dedupe=1", token)
        assert hist["count"] == 1
        assert hist["messages"][0]["to_roles"] == ["operator", "gemini", "claude"]
    finally:
        server.shutdown()
        server.server_close()


# ---------- collab_watch.py multi-peer ----------

def test_collab_watch_multi_peer_validation():
    gen = "a" * 32
    payload = json.dumps({
        "generation": gen,
        "messages": [
            {"id": 1, "to": "claude", "from": "gemini", "channel": "room:contest", "kind": "chat", "body": "hi"},
            {"id": 2, "to": "claude", "from": "codex", "channel": "room:contest", "kind": "chat", "body": "yo"},
        ],
    })
    msgs = collab_watch.parse_reply(
        payload, role="claude", peers=["gemini", "codex", "operator"],
        channel="room:contest", generation=gen, last_id=0,
    )
    assert [m["from"] for m in msgs] == ["gemini", "codex"]

    bad_payload = json.dumps({
        "generation": gen,
        "messages": [
            {"id": 3, "to": "claude", "from": "intruder", "channel": "room:contest", "kind": "chat", "body": "nope"},
        ],
    })
    with pytest.raises(collab_watch.WatchExit) as excinfo:
        collab_watch.parse_reply(
            bad_payload, role="claude", peers=["gemini", "codex"],
            channel="room:contest", generation=gen, last_id=2,
        )
    assert excinfo.value.code == collab_watch.EXIT_PROTOCOL


# ---------- agentchat.py multi-peer room ----------

def test_agentchat_claude_room_broadcast_reply(tmp_path: Path):
    token = "claude-room-token-123456"
    server, port, _ = start_test_broker(token)
    fake_claude = tmp_path / "fake_claude.py"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'s1','model':'fake'}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    ev = json.loads(line)\n"
        "    print(json.dumps({'type':'user','uuid':ev['uuid']}), flush=True)\n"
        "    print(json.dumps({'type':'result','session_id':'s1','is_error':False,'result':'Fable perspective here'}), flush=True)\n"
        "    break\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    try:
        client = agentchat.BrokerClient(port, token)
        args = argparse.Namespace(
            role="claude",
            peer=None,
            peers="operator,gemini,codex",
            reply_to="all",
            channel="room:contest",
            port=port,
            token_file=str(tmp_path / "tok"),
            repo=tmp_path,
            model="fake",
            claude=str(fake_claude),
            tools="",
            max_turns=1,
            timeout=15,
            after_id=None,
            generation=None,
            from_now=False,
        )
        rc_box: list[int] = []
        t = threading.Thread(target=lambda: rc_box.append(agentchat.run(args, client=client)), daemon=True)
        t.start()
        time.sleep(0.25)

        http_json(port, "/send", token, {
            "to": "claude", "from": "gemini", "body": "What do you think?",
            "kind": "chat", "channel": "room:contest",
        })
        t.join(timeout=10)
        assert not t.is_alive()
        assert rc_box == [0]

        # Reply should reach operator, gemini, AND codex
        for role in ("operator", "gemini", "codex"):
            _, got = http_json(port, f"/recv?role={role}&from=claude&channel=room:contest", token)
            assert len(got["messages"]) == 1
            assert got["messages"][0]["body"] == "Fable perspective here"
    finally:
        server.shutdown()
        server.server_close()


# ---------- filebridge.py end-to-end ----------

def test_filebridge_end_to_end(tmp_path: Path):
    token = "filebridge-token-123456"
    server, port, _ = start_test_broker(token)
    room_dir = tmp_path / "room"
    stop = threading.Event()
    try:
        client = codexbridge.BrokerClient(port, token)
        args = argparse.Namespace(
            role="gemini",
            peer=None,
            peers="operator,codex,claude",
            channel="room:contest",
            dir=str(room_dir),
            port=port,
            token_file=tmp_path / "tok",
            poll_wait=1,
            max_runtime=20,
            after_id=None,
            generation=None,
            from_now=False,
        )
        t = threading.Thread(
            target=filebridge.run_filebridge,
            args=(args, client),
            kwargs={"token": token, "stop_event": stop},
            daemon=True,
        )
        t.start()
        for _ in range(40):
            if (room_dir / "status.json").exists():
                break
            time.sleep(0.05)

        # Incoming tracked message from operator -> gemini
        _, sent_in = http_json(port, "/send", token, {
            "to": "gemini", "from": "operator", "body": "Give your take",
            "kind": "chat", "channel": "room:contest",
            "response": {"ack_timeout": 30, "progress_timeout": 120, "max_nudges": 1},
        })
        in_id = sent_in["id"]

        for _ in range(40):
            if (room_dir / "inbox.jsonl").exists() and (room_dir / "inbox.jsonl").read_text().strip():
                break
            time.sleep(0.05)

        inbox_lines = [json.loads(x) for x in (room_dir / "inbox.jsonl").read_text().splitlines() if x.strip()]
        assert len(inbox_lines) == 1
        assert inbox_lines[0]["id"] == in_id
        # The bridge writes the inbox line first and the transcript entry after it.
        for _ in range(40):
            if "Give your take" in (room_dir / "transcript.md").read_text():
                break
            time.sleep(0.05)
        assert "Give your take" in (room_dir / "transcript.md").read_text()

        # Sandboxed offline CLI sends multiline room reply + explicit response
        assert filebridge.main(["send", "--dir", str(room_dir), "--body", "Line 1\nLine 2"]) == 0
        assert filebridge.main(["respond", "--dir", str(room_dir), "--message-id", str(in_id),
                                "--state", "answered", "--detail", "replied"]) == 0

        # Wait for filebridge to flush outbox
        for _ in range(50):
            acks_path = room_dir / "outbox-acks.jsonl"
            if acks_path.exists() and len(acks_path.read_text().splitlines()) >= 2:
                break
            time.sleep(0.05)

        acks = [json.loads(x) for x in (room_dir / "outbox-acks.jsonl").read_text().splitlines() if x.strip()]
        assert len(acks) == 2
        assert all(a["ok"] is True for a in acks)

        for peer in ("operator", "codex", "claude"):
            _, got = http_json(port, f"/recv?role={peer}&from=gemini&kind=chat&channel=room:contest", token)
            assert len(got["messages"]) == 1
            assert "Line 1\\nLine 2" in got["messages"][0]["body"]

        _, resp_state = http_json(port, "/responses?channel=room:contest", token)
        assert resp_state["responses"][0]["state"] == "answered"
    finally:
        stop.set()
        t.join(timeout=5)
        server.shutdown()
        server.server_close()


# ---------- roundtable.py blind Round 1 -> critique Round 2 -> synthesis ----------

def test_roundtable_blind_then_critique(tmp_path: Path):
    rt_dir = tmp_path / "rt"
    brief = tmp_path / "brief.md"
    brief.write_text("# Contest Options\nCompare Nebius vs Twilio.\n", encoding="utf-8")

    assert roundtable.main([
        "init", "--dir", str(rt_dir),
        "--topic", "Contest Pick",
        "--brief", str(brief),
        "--agents", "gemini:external,codex:codex:astra-6.3,claude:claude:fable-5.2",
    ]) == 0

    seen_prompts: list[tuple[str, str]] = []

    def fake_runner(cmd: list[str], *, cwd: Path, prompt: str, timeout: int) -> subprocess.CompletedProcess[str]:
        exe = cmd[0]
        seen_prompts.append((exe, prompt))
        if exe == "claude":
            out = json.dumps({"result": f"Claude view ({len(seen_prompts)})", "session_id": "sid-fable"})
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=f"Codex view ({len(seen_prompts)})", stderr="")

    # Round 1: external agent submits independently; codex & claude run blind
    r1_gemini_prompt = roundtable.build_prompt(rt_dir, agent_name="gemini", round_num=1)
    assert "Blind Independent Position" in r1_gemini_prompt
    assert "Codex view" not in r1_gemini_prompt
    assert roundtable.main(["submit", "--dir", str(rt_dir), "--agent", "gemini", "--round", "1",
                            "--body", "Gemini blind take"]) == 0

    r1_args = roundtable.build_parser().parse_args(["run", "--dir", str(rt_dir), "--round", "1"])
    assert roundtable.cmd_run(r1_args, runner=fake_runner) == 0

    # Verify Round 1 prompts for codex & claude were strictly blind
    for _, p in seen_prompts:
        assert "Gemini blind take" not in p
        assert "Codex view" not in p
        assert "Claude view" not in p

    # Round 2: every participant sees all three Round 1 takes
    r2_args = roundtable.build_parser().parse_args(["run", "--dir", str(rt_dir), "--round", "2"])
    assert roundtable.cmd_run(r2_args, runner=fake_runner) == 0
    assert roundtable.main(["submit", "--dir", str(rt_dir), "--agent", "gemini", "--round", "2",
                            "--body", "Gemini critique"]) == 0

    r2_prompts = seen_prompts[2:]
    assert len(r2_prompts) == 2
    for _, p in r2_prompts:
        assert "Gemini blind take" in p
        assert "Codex view (1)" in p
        assert "Claude view (2)" in p

    # Verify claude session continuity (--resume sid-fable)
    state = roundtable.load_state(rt_dir)
    assert state["sessions"]["claude"] == "sid-fable"

    # Synthesize
    assert roundtable.main(["synthesize", "--dir", str(rt_dir)]) == 0
    synth = (rt_dir / "synthesis.md").read_text(encoding="utf-8")
    assert "Round 1 — Blind Independent Positions" in synth
    assert "Round 2 — Cross-Examination" in synth
    assert "Gemini critique" in synth


def test_roundtable_driver_flags_error_extraction_and_cwd_fallback(tmp_path: Path):
    rt_dir = tmp_path / "rt-flags"
    brief = tmp_path / "brief.md"
    brief.write_text("# Topic\nCheck flags.\n", encoding="utf-8")

    assert roundtable.main([
        "init", "--dir", str(rt_dir),
        "--topic", "Flags Check",
        "--brief", str(brief),
        "--repo", str(tmp_path / "missing-repo-path"),
        "--agents", "codex:codex,claude:claude",
    ]) == 0

    seen_calls: list[tuple[list[str], Path]] = []

    def fake_runner(cmd: list[str], *, cwd: Path, prompt: str, timeout: int) -> subprocess.CompletedProcess[str]:
        seen_calls.append((cmd, cwd))
        if cmd[0] == "claude":
            out = json.dumps({"result": "ok claude", "session_id": "s1"})
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok codex", stderr="")

    args = roundtable.build_parser().parse_args(["run", "--dir", str(rt_dir), "--round", "1"])
    assert roundtable.cmd_run(args, runner=fake_runner) == 0

    assert len(seen_calls) == 2
    codex_cmd, codex_cwd = seen_calls[0]
    claude_cmd, claude_cwd = seen_calls[1]
    assert codex_cwd == rt_dir
    assert claude_cwd == rt_dir
    assert "--skip-git-repo-check" in codex_cmd
    assert "-s" in codex_cmd and "read-only" in codex_cmd
    assert "--strict-mcp-config" in claude_cmd
    assert "--mcp-config" in claude_cmd

    # Non-zero claude exit with JSON stdout error surfaces the result detail
    def fail_claude(cmd: list[str], *, cwd: Path, prompt: str, timeout: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 1, stdout=json.dumps({"is_error": True, "result": "Not logged in"}), stderr="",
        )

    with pytest.raises(RuntimeError, match="Not logged in"):
        roundtable.invoke_driver(
            {"name": "claude", "driver": "claude"},
            prompt="hi",
            cwd=rt_dir,
            session_id=None,
            timeout=10,
            runner=fail_claude,
        )


# ---------- collab.py 3-role workflow ----------

def test_collab_three_role_lifecycle(tmp_path: Path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    def run_collab(*cli_args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "collab.py"), *cli_args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )

    run_collab("init")
    assert (tmp_path / ".collab" / "inbox" / "reviewer.md").exists()

    run_collab(
        "new-task", "Build feature",
        "--created-by", "architect",
        "--assigned-role", "builder",
        "--accept", "tests pass",
    )
    run_collab("claim", "TASK-001", "--actor", "builder")
    run_collab(
        "handoff", "TASK-001",
        "--actor", "builder",
        "--summary", "Ready for reviewer",
        "--to-role", "reviewer",
    )

    state = json.loads((tmp_path / ".collab" / "state.json").read_text(encoding="utf-8"))
    assert state["summary"]["queued_for_reviewer"] == 1
    assert state["roles"]["reviewer"]["queue_depth"] == 1

    run_collab(
        "review", "TASK-001",
        "--actor", "reviewer",
        "--decision", "approve",
        "--summary", "Looks solid",
    )
    run_collab("complete", "TASK-001", "--actor", "builder", "--summary", "Done")

    state_done = json.loads((tmp_path / ".collab" / "state.json").read_text(encoding="utf-8"))
    assert state_done["summary"]["done"] == 1
    assert state_done["summary"]["queued_for_reviewer"] == 0
