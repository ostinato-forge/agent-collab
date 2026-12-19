#!/usr/bin/env python3
"""collab_watch.py: persistent agent-collab intake for one role, for Claude Code's Monitor tool.

Each stdout line is one event that the watcher EMITS. Emitting a line does not prove that Monitor
delivered it or that the model read it. Only the model's explicit `respond` on the broker proves
model receipt.

Event lines:
  WATCH_START role=... peer=... channel=... generation=... after_id=...
  MSG id=N from=... kind=... ch=... [response_required=..] [nudge_for=N]
      [response_update_for=N response_state=S] body=...
  COLLAB_ERROR n=K/3 reason=... detail=...     retryable failure; backoff, then retry
  WATCH_EXIT reason=... code=N detail=...       watcher stopped; see exit codes

Exit codes:
  2  three consecutive retryable failures (transport, timeout, oversized or malformed reply)
  3  protocol violation (bad route, bad or non-increasing ID, bad field); fail-stop, no retry
  4  another watcher holds the lock for this state directory
  5  broker generation differs from the cursor; fail-stop. An operator must approve `rebind`.
  6  state problem (missing cursor, unsafe directory or file, corrupt cursor)
  7  cleanup failed: the owned broker child could not be killed or reaped in time; the detail
     names the owned PID. Inspect that PID by hand before re-arming.
  1  internal error; 143 terminated by a signal

Subcommands:
  run      watch (needs a cursor; never creates or resets one)
  init     create the first cursor: --generation G --after-id N (refuses if a cursor exists)
  rebind   replace the cursor after a generation change, only with operator approval:
           --from-generation OLD --generation NEW --after-id N (OLD must match the cursor)
  show     print the cursor

Delivery from broker to stdout is at least once. The cursor is written after a batch is emitted,
so a crash between the two re-emits that batch on the next run. Readers must ignore an ID they
have already handled.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

MAX_REPLY_BYTES = 1_048_576
MAX_CURSOR_BYTES = 256
MAX_ERROR_SHOWN = 300
MAX_BODY_SHOWN = 400
MAX_FAILURES = 3
DEFAULT_BACKOFF = (5.0, 10.0, 20.0)
DEFAULT_WAIT = 25            # brokerctl's HTTP timeout is 65 s
SUBPROCESS_GRACE = 20        # seconds allowed beyond --wait for podman and Python startup
KINDS = {"chat", "signal"}
RESPONSE_SIGNALS = {
    "response_update_for": {"acknowledged", "working", "answered"},
    "response_alert_for": {"failed", "timed_out"},
}
GEN_RE = re.compile(r"[0-9a-f]{32}")
CURSOR_RE = re.compile(r"([0-9a-f]{32}) (0|[1-9][0-9]{0,17})\n")
ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
CHANNEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
DEFAULT_BROKER_CMD = "python3 brokerctl.py --port {port}"

EXIT_FAILURES, EXIT_PROTOCOL, EXIT_LOCKED, EXIT_GENERATION, EXIT_STATE, EXIT_CLEANUP = 2, 3, 4, 5, 6, 7
REAP_TIMEOUT = 5  # seconds per reap attempt; two attempts at most


class WatchExit(Exception):
    """Stop the watcher with a reason and exit code."""

    def __init__(self, reason: str, code: int, detail: str = "") -> None:
        super().__init__(reason)
        self.reason, self.code, self.detail = reason, code, detail


class Retryable(Exception):
    """A failure that may succeed on retry: transport, timeout, size, or parse."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def esc(value: object, limit: int | None = None) -> str:
    """Escape control characters so no value can start a new event line."""
    raw = str(value)
    out = "".join(c if 32 <= ord(c) != 127 else "\\x%02x" % ord(c) for c in raw)
    if limit is not None and len(out) > limit:
        out = out[:limit] + " [truncated, %d chars]" % len(out)
    return out


def emit(line: str) -> None:
    print(line, flush=True)


# ---------- protected state ----------

def check_state_dir(path: str, *, create: bool = False) -> None:
    if create:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, mode=0o700, exist_ok=True)  # missing parents are created private
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise WatchExit("state_dir_missing", EXIT_STATE, path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise WatchExit("state_dir_unsafe", EXIT_STATE, "not a real directory: " + path)
    if st.st_uid != os.getuid():
        raise WatchExit("state_dir_unsafe", EXIT_STATE, "not owned by this user: " + path)
    if st.st_mode & 0o077:
        raise WatchExit("state_dir_unsafe", EXIT_STATE, "mode %o allows other users: %s" % (st.st_mode & 0o777, path))


def _open_regular(path: str, flags: int, mode: int = 0o600) -> int:
    # O_NONBLOCK: opening a FIFO must not block before fstat can reject it.
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WatchExit("state_file_unsafe", EXIT_STATE, "symlink: " + path)
        if exc.errno == errno.ENXIO:  # write-only open of a FIFO with no reader
            raise WatchExit("state_file_unsafe", EXIT_STATE, "not a regular file: " + path)
        raise
    st = os.fstat(fd)
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
            or st.st_mode & 0o077):
        os.close(fd)
        raise WatchExit("state_file_unsafe", EXIT_STATE,
                        "need a regular file, owned by this user, one link, mode 0600 or tighter: " + path)
    os.set_blocking(fd, True)
    return fd


def read_cursor(state_dir: str) -> tuple[str, int] | None:
    path = os.path.join(state_dir, "cursor")
    try:
        fd = _open_regular(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        raw = os.read(fd, MAX_CURSOR_BYTES + 1)
    finally:
        os.close(fd)
    m = CURSOR_RE.fullmatch(raw.decode("ascii", "replace"))
    if len(raw) > MAX_CURSOR_BYTES or not m:
        raise WatchExit("cursor_corrupt", EXIT_STATE, esc(raw[:64]))
    return m.group(1), int(m.group(2))


def write_cursor(state_dir: str, generation: str, last_id: int) -> None:
    if not GEN_RE.fullmatch(generation) or not isinstance(last_id, int) or last_id < 0:
        raise WatchExit("cursor_invalid", EXIT_STATE, "%r %r" % (generation, last_id))
    # A fresh, uniquely named temp file per write: a leftover from a crash is never adopted.
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".cursor.", suffix=".tmp")
    try:
        os.write(fd, ("%s %d\n" % (generation, last_id)).encode("ascii"))
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, os.path.join(state_dir, "cursor"))
        dfd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def acquire_lock(state_dir: str) -> int:
    fd = _open_regular(os.path.join(state_dir, "lock"), os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise WatchExit("already_running", EXIT_LOCKED, "another watcher holds " + state_dir)
    os.ftruncate(fd, 0)
    os.write(fd, b"%d\n" % os.getpid())
    return fd  # held until the process exits


# ---------- bounded broker call ----------

def _kill_and_reap(proc: subprocess.Popen, in_flight: BaseException | None = None) -> None:
    """Kill the owned process group, then reap the leader, both bounded.

    The leader is still unreaped when this starts (running or zombie), so its PID, and with it
    the group ID, cannot be reused: killpg can reach only processes this watcher started.
    Any cleanup failure is raised as WatchExit(cleanup_failed), naming the owned PID. It is
    never suppressed, and it replaces an exception already in flight (named in the detail).
    """
    problems = []
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # group already empty
    except OSError as exc:
        problems.append("killpg(%d) failed: %s" % (proc.pid, exc))
    try:
        proc.wait(timeout=REAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()  # direct child only, in case the group kill did not land
        except OSError as exc:
            problems.append("kill(%d) failed: %s" % (proc.pid, exc))
        try:
            proc.wait(timeout=REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            problems.append("leader pid %d not reaped within %d s" % (proc.pid, 2 * REAP_TIMEOUT))
    finally:
        for f in (proc.stdout, proc.stderr):
            if f is not None:
                f.close()
    if problems:
        if in_flight is not None:
            name = getattr(in_flight, "reason", None) or type(in_flight).__name__
            problems.append("while handling %s" % name)
        raise WatchExit("cleanup_failed", EXIT_CLEANUP,
                        "owned pid/pgid %d: %s" % (proc.pid, "; ".join(problems)))


def run_bounded(argv: list[str], timeout: float, max_bytes: int = MAX_REPLY_BYTES) -> str:
    """Run argv; return stdout. Raise Retryable on timeout, oversize, or non-zero exit."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        raise Retryable("spawn_failed", str(exc))
    sel = selectors.DefaultSelector()
    bufs = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    for f in bufs:
        os.set_blocking(f.fileno(), False)
        sel.register(f, selectors.EVENT_READ)
    deadline = time.monotonic() + timeout
    failure: Retryable | None = None
    clean = False  # True only when output ended normally with no failure and no exception
    in_flight: BaseException | None = None
    try:
        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                failure = Retryable("timeout", "no reply within %.0f s" % timeout)
                break
            for key, _ in sel.select(left):
                chunk = key.fileobj.read(65536)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                bufs[key.fileobj] += chunk
                if len(bufs[key.fileobj]) > max_bytes:
                    failure = Retryable("reply_too_large", "over %d bytes" % max_bytes)
                    break
            if failure:
                break
        clean = failure is None
    except BaseException as exc:
        in_flight = exc
        raise
    finally:
        # Runs on success, failure, SIGTERM (WatchExit) and any other exception.
        sel.close()
        try:
            if clean:
                # Wait for the leader to exit WITHOUT reaping it (WNOWAIT), at most 5 s.
                end = time.monotonic() + 5
                while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                    if time.monotonic() > end:
                        failure = Retryable("timeout", "child kept running after closing its output")
                        break
                    time.sleep(0.02)
        except BaseException as exc:
            in_flight = in_flight or exc
            raise
        finally:
            # Also runs if SIGTERM lands during the wait above.
            _kill_and_reap(proc, in_flight or failure)
    if failure:
        raise failure
    if proc.returncode != 0:
        detail = (bytes(bufs[proc.stderr]) or bytes(bufs[proc.stdout])).decode("utf-8", "replace")
        raise Retryable("broker_exit_%d" % proc.returncode, detail)
    return bytes(bufs[proc.stdout]).decode("utf-8", "replace")


# ---------- strict reply validation ----------

def _pos_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def parse_reply(raw: str, *, role: str, peer: str = "", channel: str,
                generation: str, last_id: int,
                peers: set[str] | list[str] | tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    """Validate the whole reply before anything is emitted or saved."""
    allowed_peers = set(peers) if peers is not None else {peer}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise Retryable("bad_json", str(exc))
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise Retryable("bad_reply_shape", "no messages list")
    reply_gen = data.get("generation")
    if not isinstance(reply_gen, str) or not GEN_RE.fullmatch(reply_gen):
        raise Retryable("bad_reply_shape", "bad generation field")
    if reply_gen != generation:
        raise WatchExit("generation_changed", EXIT_GENERATION,
                        "cursor=%s broker=%s; operator must approve rebind" % (generation, reply_gen))
    prev = last_id
    for m in data["messages"]:
        if not isinstance(m, dict):
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "message is not an object")
        mid = m.get("id")
        if not _pos_int(mid):
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "bad id %s" % esc(repr(mid), 40))
        if mid <= prev:
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "id %d not above %d" % (mid, prev))
        prev = mid
        route = (m.get("to"), m.get("from"), m.get("channel"))
        if m.get("to") != role or m.get("from") not in allowed_peers or m.get("channel") != channel:
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "id %d bad route %s" % (mid, esc(route, 120)))
        if m.get("kind") not in KINDS or not isinstance(m.get("body", ""), str):
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "id %d bad kind or body" % mid)
        if "response_required" in m and not isinstance(m["response_required"], bool):
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "id %d bad response_required" % mid)
        for k in ("nudge_for", "response_update_for", "response_alert_for"):
            if k in m and not _pos_int(m[k]):
                raise WatchExit("protocol_violation", EXIT_PROTOCOL, "id %d bad %s" % (mid, k))
        # Broker 6ed1c04: an update (acknowledged/working/answered) or an alert (failed/timed_out),
        # never both, and response_state only with one of them.
        kinds = [k for k in RESPONSE_SIGNALS if k in m]
        if len(kinds) > 1 or bool(kinds) != ("response_state" in m):
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "id %d malformed response signal" % mid)
        if kinds and m["response_state"] not in RESPONSE_SIGNALS[kinds[0]]:
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "id %d bad response_state for %s" % (mid, kinds[0]))
        # Response notices are untracked signals: no tracking or nudge fields on them.
        if kinds and (m["kind"] != "signal" or "response_required" in m or "nudge_for" in m):
            raise WatchExit("protocol_violation", EXIT_PROTOCOL, "id %d response notice with tracking fields" % mid)
    return data["messages"]


def format_event(m: dict[str, Any]) -> str:
    tags = []
    for k in ("response_required", "nudge_for", "response_update_for", "response_alert_for", "response_state"):
        if k in m:
            tags.append("%s=%s" % (k, esc(m[k])))
    return "MSG id=%d from=%s kind=%s ch=%s %sbody=%s" % (
        m["id"], esc(m["from"]), esc(m["kind"]), esc(m["channel"]),
        "".join(t + " " for t in tags), esc(m.get("body", ""), MAX_BODY_SHOWN))


# ---------- watch loop ----------

def watch(*, state_dir: str, role: str, peer: str = "", channel: str, wait: int,
          call: Callable[[int], str], backoff: tuple[float, ...] = DEFAULT_BACKOFF,
          sleep: Callable[[float], None] = time.sleep, out: Callable[[str], None] = emit,
          max_loops: int | None = None,
          peers: set[str] | list[str] | tuple[str, ...] | None = None) -> None:
    check_state_dir(state_dir)
    lock_fd = acquire_lock(state_dir)
    try:
        _watch_locked(state_dir=state_dir, role=role, peer=peer, peers=peers, channel=channel,
                      call=call, backoff=backoff, sleep=sleep, out=out, max_loops=max_loops)
    finally:
        os.close(lock_fd)


def _watch_locked(*, state_dir: str, role: str, peer: str, channel: str,
                  call: Callable[[int], str], backoff: tuple[float, ...],
                  sleep: Callable[[float], None], out: Callable[[str], None],
                  max_loops: int | None,
                  peers: set[str] | list[str] | tuple[str, ...] | None = None) -> None:
    cursor = read_cursor(state_dir)
    if cursor is None:
        raise WatchExit("no_cursor", EXIT_STATE, "run init first")
    generation, last_id = cursor
    peer_label = ",".join(peers) if peers is not None else peer
    out("WATCH_START role=%s peer=%s channel=%s generation=%s after_id=%d at=%s" % (
        role, peer_label, channel, generation, last_id, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
    failures = 0
    loops = 0
    while max_loops is None or loops < max_loops:
        loops += 1
        try:
            msgs = parse_reply(call(last_id), role=role, peer=peer, peers=peers, channel=channel,
                               generation=generation, last_id=last_id)
        except Retryable as exc:
            failures += 1
            out("COLLAB_ERROR n=%d/%d reason=%s detail=%s" % (
                failures, MAX_FAILURES, exc.reason, esc(exc.detail, MAX_ERROR_SHOWN)))
            if failures >= MAX_FAILURES:
                raise WatchExit("consecutive_failures", EXIT_FAILURES, exc.reason)
            sleep(backoff[min(failures, len(backoff)) - 1])
            continue
        failures = 0
        if not msgs:
            continue
        for m in msgs:
            out(format_event(m))
        last_id = msgs[-1]["id"]
        write_cursor(state_dir, generation, last_id)  # after emission: at least once


# ---------- CLI ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    p.add_argument("--state-dir", default=os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
        "agent-collab-watch", "host-builder"))
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--role", default="host-builder")
    run.add_argument("--peer", default="architect")
    run.add_argument("--peers", help="comma-separated peer roles for a multi-agent room (overrides --peer)")
    run.add_argument("--channel", default="dm:architect:host-builder")
    run.add_argument("--port", type=int, default=9115)
    run.add_argument("--wait", type=int, default=DEFAULT_WAIT)
    run.add_argument("--broker-cmd", help="override the broker CLI (tests); {port} is substituted")
    run.add_argument("--backoff", default=",".join("%g" % b for b in DEFAULT_BACKOFF))
    init = sub.add_parser("init")
    init.add_argument("--generation", required=True)
    init.add_argument("--after-id", type=int, required=True)
    rebind = sub.add_parser("rebind")
    rebind.add_argument("--from-generation", required=True)
    rebind.add_argument("--generation", required=True)
    rebind.add_argument("--after-id", type=int, required=True)
    sub.add_parser("show")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("the Monitor watcher currently supports Linux only")
    def on_term(signum: int, frame: object) -> None:
        raise WatchExit("terminated", 143)  # unwinds through run_bounded's cleanup

    signal.signal(signal.SIGTERM, on_term)
    try:
        if args.command == "run":
            peer_list = [p.strip() for p in args.peers.split(",") if p.strip()] if args.peers else [args.peer]
            if not ROLE_RE.fullmatch(args.role) or not peer_list or not all(ROLE_RE.fullmatch(p) for p in peer_list) or args.role in peer_list:
                raise WatchExit("bad_argument", EXIT_STATE, "role or peer")
            if not CHANNEL_RE.fullmatch(args.channel) or not 1 <= args.wait <= 55:
                raise WatchExit("bad_argument", EXIT_STATE, "channel or wait")
            # Only the literal {port} is substituted; other braces in the command stay as written.
            base = shlex.split((args.broker_cmd or DEFAULT_BROKER_CMD).replace("{port}", str(args.port)))
            backoff = tuple(float(x) for x in args.backoff.split(","))

            def call(last_id: int) -> str:
                cmd = base + ["recv", "--role", args.role]
                if len(peer_list) == 1:
                    cmd.extend(["--from-role", peer_list[0]])
                cmd.extend(["--channel", args.channel, "--after-id", str(last_id),
                            "--wait", str(args.wait)])
                return run_bounded(cmd, timeout=args.wait + SUBPROCESS_GRACE)

            watch(state_dir=args.state_dir, role=args.role, peer=peer_list[0],
                  peers=peer_list if len(peer_list) > 1 else None, channel=args.channel,
                  wait=args.wait, call=call, backoff=backoff)
            return 0
        if args.command in ("init", "rebind"):
            check_state_dir(args.state_dir, create=args.command == "init")
            acquire_lock(args.state_dir)  # refuses while a watcher runs
            if not GEN_RE.fullmatch(args.generation) or args.after_id < 0:
                raise WatchExit("bad_argument", EXIT_STATE, "generation or after-id")
            current = read_cursor(args.state_dir)
            if args.command == "init" and current is not None:
                raise WatchExit("cursor_exists", EXIT_STATE, "use rebind with operator approval")
            if args.command == "rebind":
                if current is None or current[0] != args.from_generation:
                    raise WatchExit("rebind_refused", EXIT_STATE,
                                    "cursor generation is %s" % (current[0] if current else "missing"))
            write_cursor(args.state_dir, args.generation, args.after_id)
            print("cursor %s %d" % (args.generation, args.after_id))
            return 0
        check_state_dir(args.state_dir)
        cur = read_cursor(args.state_dir)
        print("cursor missing" if cur is None else "cursor %s %d" % cur)
        return 0
    except WatchExit as exc:
        emit("WATCH_EXIT reason=%s code=%d detail=%s" % (exc.reason, exc.code, esc(exc.detail, MAX_ERROR_SHOWN)))
        return exc.code
    except Exception as exc:  # visible, never silent
        emit("WATCH_EXIT reason=internal_error code=1 detail=%s" % esc(repr(exc), MAX_ERROR_SHOWN))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
