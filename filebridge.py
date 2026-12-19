#!/usr/bin/env python3
"""Filesystem bridge between an authenticated agent-collab broker room and a host/sandboxed agent.

Run the `bridge` subcommand beside the broker (for example inside `oss-env` where
broker.py listens). A host or sandboxed agent without localhost network access can then
participate in the live room purely through files in `--dir`:

  transcript.md     append-only human/model readable room log
  inbox.jsonl       structured incoming room messages addressed to `--role`
  outbox.jsonl      append-only JSON lines written by the host agent to send/respond
  outbox-acks.jsonl delivery receipts and errors for each outbox line
  status.json       current generation, cursors, and route metadata

Helper subcommands (`send`, `respond`, `tail`) also work purely over `--dir` with zero
network access so any sandboxed agent can interact cleanly.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlencode

import broker
import brokerctl
from codexbridge import BrokerClient, BridgeError, DEFAULT_TOKEN_FILE, read_token, resolve_peers, snapshot, startup_cursor

MAX_OUTBOX_LINE_BYTES = 16 * 1024


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ensure_private_dir(path: Path, *, create: bool = True) -> Path:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise BridgeError(f"bridge dir must be a real directory: {path}")
    if os.name == "posix" and st.st_uid != os.getuid():
        raise BridgeError(f"bridge dir must be owned by current user: {path}")
    if os.name == "posix" and (st.st_mode & 0o077):
        os.chmod(path, 0o700)
    return path


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def append_line(path: Path, text: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()


def format_transcript_entry(message: dict[str, Any]) -> str:
    at = message.get("at", utc_now())
    sender = message.get("from", "?")
    targets = message.get("to_roles")
    if isinstance(targets, list) and targets:
        to_label = ",".join(str(r) for r in targets)
    else:
        to_label = str(message.get("to", "?"))
    mid = message.get("id", "?")
    kind = message.get("kind", "chat")
    flags = []
    if message.get("response_required"):
        flags.append("response_required=true")
    if "response_state" in message:
        flags.append(f"response_state={message['response_state']}")
    suffix = f" ({', '.join(flags)})" if flags else ""
    body = str(message.get("body", ""))
    return f"### [{at}] #{mid} `{sender}` -> `{to_label}` [{kind}]{suffix}\n\n{body}\n\n"


def sanitize_outbound_body(raw: str, token: str) -> str:
    cleaned = brokerctl.sanitize_terminal_text(raw).replace(token, "[redacted]").strip()
    encoded = cleaned.encode("utf-8")
    if len(encoded) > broker.MAX_BODY_BYTES:
        suffix = " [truncated]"
        cleaned = encoded[:broker.MAX_BODY_BYTES - len(suffix.encode())].decode("utf-8", "ignore") + suffix
    return cleaned


def load_status(bridge_dir: Path) -> dict[str, Any]:
    path = bridge_dir / "status.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def process_outbox_once(
    bridge_dir: Path,
    *,
    client: BrokerClient,
    role: str,
    peers: list[str],
    channel: str,
    generation: str,
    offset: int,
    token: str,
) -> int:
    outbox = bridge_dir / "outbox.jsonl"
    if not outbox.exists():
        return offset
    size = outbox.stat().st_size
    if size < offset:
        offset = 0
    if size == offset:
        return offset

    acks = bridge_dir / "outbox-acks.jsonl"
    transcript = bridge_dir / "transcript.md"
    peer_set = set(peers)

    with outbox.open("rb") as handle:
        handle.seek(offset)
        while True:
            line_start = handle.tell()
            raw = handle.readline(MAX_OUTBOX_LINE_BYTES + 1)
            if not raw:
                break
            if not raw.endswith(b"\n"):
                # Wait for writer to finish newline before advancing offset.
                handle.seek(line_start)
                break
            offset = handle.tell()
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                entry = json.loads(text)
                if not isinstance(entry, dict):
                    raise ValueError("outbox entry must be a JSON object")
                if "respond_to" in entry:
                    msg_id = int(entry["respond_to"])
                    state = str(entry.get("state", "answered"))
                    detail = sanitize_outbound_body(str(entry.get("detail", "")), token)
                    resp = client.post(
                        "/response",
                        {
                            "generation": generation,
                            "message_id": msg_id,
                            "actor": role,
                            "state": state,
                            "detail": detail,
                        },
                        timeout=10,
                    )
                    append_line(acks, json.dumps({"at": utc_now(), "ok": True, "kind": "response", "result": resp}) + "\n")
                    continue

                body = sanitize_outbound_body(str(entry.get("body", "")), token)
                if not body:
                    raise ValueError("outbox entry requires non-empty body")
                kind = str(entry.get("kind", "chat"))
                raw_targets = entry.get("to_roles")
                if raw_targets is None and entry.get("to"):
                    raw_targets = [str(entry["to"])]
                targets = [str(r) for r in raw_targets] if isinstance(raw_targets, list) and raw_targets else list(peers)
                for target in targets:
                    if not broker.valid_role(target) or target == role:
                        raise ValueError(f"invalid recipient role: {target}")
                    if target not in peer_set:
                        raise ValueError(f"recipient {target!r} is not in room peers {peers}")
                req: dict[str, Any] = {
                    "from": role,
                    "body": body,
                    "kind": kind,
                    "channel": channel,
                    "generation": generation,
                }
                if len(targets) == 1:
                    req["to"] = targets[0]
                else:
                    req["to_roles"] = targets
                if entry.get("require_response"):
                    req["response"] = {
                        "ack_timeout": int(entry.get("ack_timeout", 30)),
                        "progress_timeout": int(entry.get("progress_timeout", 120)),
                        "max_nudges": int(entry.get("max_nudges", 2)),
                    }
                sent = client.post("/send", req, timeout=10)
                first_msg = sent["messages"][0] if isinstance(sent.get("messages"), list) and sent["messages"] else sent
                append_line(transcript, format_transcript_entry(first_msg))
                append_line(acks, json.dumps({"at": utc_now(), "ok": True, "kind": "send", "result": sent}) + "\n")
            except Exception as exc:
                append_line(
                    acks,
                    json.dumps({"at": utc_now(), "ok": False, "error": str(exc), "raw": text[:300]}) + "\n",
                )
    return offset


def run_filebridge(
    args: argparse.Namespace,
    client: BrokerClient,
    *,
    token: str,
    stop_event: threading.Event | None = None,
    clock=time.monotonic,
) -> int:
    bridge_dir = ensure_private_dir(Path(args.dir), create=True)
    peers = resolve_peers(args)
    peer_set = set(peers)
    stop = stop_event or threading.Event()
    deadline = clock() + args.max_runtime

    generation, cursor = snapshot(client.get("/status", timeout=min(5, args.max_runtime)))
    high_water = cursor
    cursor = startup_cursor(args, client, generation, cursor)

    transcript = bridge_dir / "transcript.md"
    inbox = bridge_dir / "inbox.jsonl"
    outbox = bridge_dir / "outbox.jsonl"
    if not transcript.exists():
        append_line(
            transcript,
            f"# Agent-Collab Room `{args.channel}` (bridged role: `{args.role}`, peers: `{', '.join(peers)}`)\n\n",
        )
    if not outbox.exists():
        outbox.touch(mode=0o600)

    prev = load_status(bridge_dir)
    if prev.get("generation") == generation and isinstance(prev.get("outbox_offset"), int):
        outbox_offset = prev["outbox_offset"]
    else:
        outbox_offset = outbox.stat().st_size if getattr(args, "from_now", False) else 0

    def write_status(state: str, error: str | None = None) -> None:
        payload: dict[str, Any] = {
            "state": state,
            "role": args.role,
            "peers": peers,
            "channel": args.channel,
            "generation": generation,
            "last_received_id": cursor,
            "outbox_offset": outbox_offset,
            "updated_at": utc_now(),
        }
        if error:
            payload["error"] = error
        atomic_write_json(bridge_dir / "status.json", payload)

    write_status("listening")
    print(json.dumps({"state": "listening", "role": args.role, "peers": peers,
                      "channel": args.channel, "dir": str(bridge_dir),
                      "generation": generation, "after_id": cursor}), flush=True)

    received_count = 0
    try:
        while not stop.is_set():
            remaining = deadline - clock()
            if remaining <= 0:
                write_status("stopped", "runtime limit")
                return received_count

            outbox_offset = process_outbox_once(
                bridge_dir, client=client, role=args.role, peers=peers,
                channel=args.channel, generation=generation,
                offset=outbox_offset, token=token,
            )
            write_status("listening")

            wait = min(args.poll_wait, max(1, int(remaining)))
            params: dict[str, Any] = {"role": args.role}
            if len(peers) == 1:
                params["from"] = peers[0]
            params.update({
                "channel": args.channel,
                "after_id": cursor,
                "wait": wait,
                "generation": generation,
            })
            payload = client.get("/recv?" + urlencode(params), timeout=min(wait + 5, remaining + 2))
            cur_gen, total = snapshot(payload)
            if cur_gen != generation or total < high_water:
                raise BridgeError("broker restarted or cleared; restart filebridge explicitly")
            high_water = total

            for message in payload.get("messages", []):
                if (not isinstance(message, dict) or type(message.get("id")) is not int
                        or not cursor < message["id"] <= total
                        or message.get("to") != args.role
                        or message.get("from") not in peer_set
                        or message.get("channel") != args.channel):
                    raise BridgeError("broker returned an invalid room message")
                cursor = message["id"]
                received_count += 1
                record = {**message, "generation": generation}
                append_line(inbox, json.dumps(record, ensure_ascii=True) + "\n")
                append_line(transcript, format_transcript_entry(message))
                print(json.dumps({"state": "received", "message_id": cursor, "from": message["from"]}), flush=True)
            write_status("listening")
        write_status("stopped", "signal")
        return received_count
    except BridgeError as exc:
        write_status("error", str(exc))
        raise


def cmd_enqueue_send(args: argparse.Namespace) -> int:
    bridge_dir = ensure_private_dir(Path(args.dir), create=False)
    body = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else args.body
    if not body or not body.strip():
        raise SystemExit("body must not be empty")
    entry: dict[str, Any] = {"body": body, "kind": args.kind}
    if args.to:
        entry["to_roles"] = [r.strip() for r in args.to.split(",") if r.strip()]
    if args.require_response:
        entry["require_response"] = True
        if args.ack_timeout is not None:
            entry["ack_timeout"] = args.ack_timeout
        if args.progress_timeout is not None:
            entry["progress_timeout"] = args.progress_timeout
        if args.max_nudges is not None:
            entry["max_nudges"] = args.max_nudges
    append_line(bridge_dir / "outbox.jsonl", json.dumps(entry, ensure_ascii=True) + "\n")
    print(json.dumps({"queued_to_outbox": True, "dir": str(bridge_dir)}))
    return 0


def cmd_enqueue_respond(args: argparse.Namespace) -> int:
    bridge_dir = ensure_private_dir(Path(args.dir), create=False)
    entry = {"respond_to": args.message_id, "state": args.state, "detail": args.detail}
    append_line(bridge_dir / "outbox.jsonl", json.dumps(entry, ensure_ascii=True) + "\n")
    print(json.dumps({"queued_response": True, "message_id": args.message_id, "state": args.state}))
    return 0


def cmd_tail(args: argparse.Namespace) -> int:
    bridge_dir = ensure_private_dir(Path(args.dir), create=False)
    transcript = bridge_dir / "transcript.md"
    if not transcript.exists():
        print("(empty transcript)")
        return 0
    text = transcript.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    if args.lines and len(lines) > args.lines:
        lines = lines[-args.lines:]
    print("\n".join(lines))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run the live broker <-> filesystem bridge")
    run_p.add_argument("--role", required=True)
    run_p.add_argument("--peer")
    run_p.add_argument("--peers", help="Comma-separated room peer roles")
    run_p.add_argument("--channel", required=True)
    run_p.add_argument("--dir", required=True, help="Shared private directory (mode 0700)")
    run_p.add_argument("--port", type=int, default=broker.DEFAULT_PORT)
    run_p.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    run_p.add_argument("--poll-wait", type=int, default=2,
                       help="Broker long-poll seconds between outbox checks (1 to 30, default 2)")
    run_p.add_argument("--max-runtime", type=int, default=3600)
    run_p.add_argument("--after-id", type=int)
    run_p.add_argument("--generation")
    run_p.add_argument("--from-now", action="store_true")

    send_p = sub.add_parser("send", help="Append an outbound room message to outbox.jsonl (offline-safe)")
    send_p.add_argument("--dir", required=True)
    send_p.add_argument("--to", help="Optional comma-separated subset of room peers (default: all peers)")
    send_p.add_argument("--body", default="")
    send_p.add_argument("--body-file", help="Read message body from a file")
    send_p.add_argument("--kind", choices=("chat", "signal"), default="chat")
    send_p.add_argument("--require-response", action="store_true")
    send_p.add_argument("--ack-timeout", type=int)
    send_p.add_argument("--progress-timeout", type=int)
    send_p.add_argument("--max-nudges", type=int)

    resp_p = sub.add_parser("respond", help="Append an explicit response receipt to outbox.jsonl (offline-safe)")
    resp_p.add_argument("--dir", required=True)
    resp_p.add_argument("--message-id", type=int, required=True)
    resp_p.add_argument("--state", required=True, choices=("acknowledged", "working", "answered", "failed"))
    resp_p.add_argument("--detail", default="")

    tail_p = sub.add_parser("tail", help="Print the latest lines of transcript.md")
    tail_p.add_argument("--dir", required=True)
    tail_p.add_argument("--lines", type=int, default=80)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "send":
        return cmd_enqueue_send(args)
    if args.command == "respond":
        return cmd_enqueue_respond(args)
    if args.command == "tail":
        return cmd_tail(args)

    peers = resolve_peers(args)
    if (not broker.valid_role(args.role) or not peers
            or not all(broker.valid_role(p) for p in peers)
            or args.role in peers or not broker.valid_channel(args.channel)):
        parser.error("use distinct valid roles and a valid channel")
    if not 1 <= args.poll_wait <= 30:
        parser.error("--poll-wait must be 1 to 30 seconds")

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        token = read_token(args.token_file)
        client = BrokerClient(args.port, token)
        run_filebridge(args, client, token=token, stop_event=stop)
        return 0
    except KeyboardInterrupt:
        return 130
    except BridgeError as exc:
        print(f"filebridge: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
