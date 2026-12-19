#!/usr/bin/env python3
"""Regression tests for collab_watch.py. Run: python3 -I tests/test_collab_watch.py -v"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

if sys.platform != "linux":
    raise unittest.SkipTest("Monitor watcher requires Linux process ownership and /proc checks")

HERE = Path(__file__).resolve().parent
MODULE = HERE.parent / "collab_watch.py"
spec = importlib.util.spec_from_file_location("collab_watch", MODULE)
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)

G1 = "a" * 32
G2 = "b" * 32
ROUTE = dict(role="host-builder", peer="architect", channel="dm:architect:host-builder")


def msg(mid, body="hi", **extra):
    m = {"id": mid, "to": "host-builder", "from": "architect", "channel": "dm:architect:host-builder",
         "kind": "chat", "body": body}
    m.update(extra)
    return m


def reply(*msgs, gen=G1):
    return json.dumps({"generation": gen, "messages": list(msgs)})


class Harness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        os.mkdir(self.state, 0o700)
        self.lines: list[str] = []
        self.sleeps: list[float] = []
        self.calls: list[int] = []

    def tearDown(self):
        self._tmp.cleanup()

    def cursor(self):
        return (self.state / "cursor").read_text()

    def set_cursor(self, gen, last):
        cw.write_cursor(str(self.state), gen, last)

    def run_watch(self, replies, max_loops=None):
        """replies: list of str (returned) or Exception (raised). Returns the WatchExit or None."""
        it = iter(replies)

        def call(last_id):
            self.calls.append(last_id)
            r = next(it)
            if isinstance(r, BaseException):
                raise r
            return r

        try:
            cw.watch(state_dir=str(self.state), wait=25, call=call, backoff=(1, 2, 4),
                     sleep=self.sleeps.append, out=self.lines.append,
                     max_loops=max_loops if max_loops is not None else len(replies), **ROUTE)
        except cw.WatchExit as exc:
            return exc
        return None

    def msg_lines(self):
        return [l for l in self.lines if l.startswith("MSG ")]


class TestFindings(Harness):
    # Finding: malformed replies reset the error count and loop forever (reviewer: 12 calls / 4 s).
    def test_malformed_replies_stop_after_three_with_backoff(self):
        self.set_cursor(G1, 9)
        exc = self.run_watch(["not json", "{}", json.dumps({"messages": []}), reply(msg(10))])
        self.assertEqual((exc.reason, exc.code), ("consecutive_failures", 2))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.sleeps, [1, 2])
        self.assertEqual([l.split()[1] for l in self.lines if l.startswith("COLLAB_ERROR")],
                         ["n=1/3", "n=2/3", "n=3/3"])
        self.assertEqual(self.cursor(), G1 + " 9\n")

    def test_transport_and_parse_errors_share_one_counter(self):
        self.set_cursor(G1, 9)
        exc = self.run_watch([cw.Retryable("timeout"), "bad", cw.Retryable("broker_exit_1", "x")])
        self.assertEqual(exc.code, 2)

    def test_success_resets_counter(self):
        self.set_cursor(G1, 9)
        exc = self.run_watch(["bad", "bad", reply(), "bad", "bad"])
        self.assertIsNone(exc)
        self.assertEqual(self.sleeps, [1, 2, 1, 2])

    # Finding: stale STATE.new replaced the cursor after a bad reply (reviewer: 9 -> 99).
    def test_stale_temp_files_never_adopted(self):
        self.set_cursor(G1, 9)
        for name in ("cursor.new", ".cursor.stale.tmp", "collab-watch.cursor.new"):
            (self.state / name).write_text(G1 + " 99\n")
        self.run_watch(["not json", reply()])
        self.assertEqual(self.cursor(), G1 + " 9\n")
        self.run_watch([reply(msg(10))])
        self.assertEqual(self.cursor(), G1 + " 10\n")

    def test_failed_write_leaves_no_temp_file(self):
        self.set_cursor(G1, 9)
        with self.assertRaises(cw.WatchExit):
            cw.write_cursor(str(self.state), "not-a-generation", 5)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["cursor"])

    # Finding: a symlinked .new overwrote an unrelated file.
    def test_symlinked_cursor_refused_and_victim_untouched(self):
        victim = self.root / "victim"
        victim.write_text("keep me\n")
        os.symlink(victim, self.state / "cursor")
        exc = self.run_watch([reply(msg(1))])
        self.assertEqual((exc.reason, exc.code), ("state_file_unsafe", 6))
        self.assertEqual(victim.read_text(), "keep me\n")

    def test_write_replaces_symlink_without_following_it(self):
        victim = self.root / "victim"
        victim.write_text("keep me\n")
        os.symlink(victim, self.state / "cursor")
        cw.write_cursor(str(self.state), G1, 5)  # rename replaces the link itself
        self.assertEqual(victim.read_text(), "keep me\n")
        self.assertFalse((self.state / "cursor").is_symlink())

    def test_symlinked_lock_refused(self):
        self.set_cursor(G1, 1)
        victim = self.root / "victim"
        victim.write_text("keep me\n")
        os.symlink(victim, self.state / "lock")
        exc = self.run_watch([reply()])
        self.assertEqual(exc.reason, "state_file_unsafe")
        self.assertEqual(victim.read_text(), "keep me\n")

    def test_symlinked_or_shared_state_dir_refused(self):
        link = self.root / "link"
        os.symlink(self.state, link)
        with self.assertRaises(cw.WatchExit) as ctx:
            cw.check_state_dir(str(link))
        self.assertEqual(ctx.exception.reason, "state_dir_unsafe")
        os.chmod(self.state, 0o770)
        with self.assertRaises(cw.WatchExit):
            cw.check_state_dir(str(self.state))

    def test_hardlinked_cursor_refused(self):
        self.set_cursor(G1, 1)
        os.link(self.state / "cursor", self.root / "other")
        exc = self.run_watch([reply()])
        self.assertEqual(exc.reason, "state_file_unsafe")

    # Finding: no single-watcher lock.
    def test_second_watcher_refused(self):
        self.set_cursor(G1, 1)
        proc = subprocess.Popen([sys.executable, "-I", "-c",
                                 "import fcntl,os,sys,time; fd=os.open(sys.argv[1], os.O_RDWR|os.O_CREAT, 0o600);"
                                 "fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(30)",
                                 str(self.state / "lock")], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), "locked")
            exc = self.run_watch([reply()])
            self.assertEqual((exc.reason, exc.code), ("already_running", 4))
            self.assertEqual(self.calls, [])
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()

    # Finding: IDs and routes not validated before output or persist (reviewer: wrong route printed).
    def test_wrong_route_fail_stops_before_output(self):
        self.set_cursor(G1, 9)
        for bad in (dict(to="builder"), {"from": "d1builder"}, dict(channel="dm:architect:builder")):
            self.lines.clear()
            exc = self.run_watch([reply(msg(10), msg(11, **bad))])
            self.assertEqual((exc.reason, exc.code), ("protocol_violation", 3), bad)
            self.assertEqual(self.msg_lines(), [], bad)  # whole batch rejected, even valid id 10
            self.assertEqual(self.cursor(), G1 + " 9\n")

    def test_bad_ids_fail_stop(self):
        for bad in ("10", True, 0, -3, 9, 1.5, None):
            self.set_cursor(G1, 9)
            exc = self.run_watch([reply(msg(bad))])
            self.assertEqual(exc.code, 3, repr(bad))
            self.assertEqual(self.cursor(), G1 + " 9\n")

    def test_non_increasing_ids_in_batch_fail_stop(self):
        self.set_cursor(G1, 9)
        exc = self.run_watch([reply(msg(12), msg(11))])
        self.assertEqual(exc.code, 3)
        self.assertEqual(self.msg_lines(), [])

    def test_bad_kind_and_fields_fail_stop(self):
        for extra in (dict(kind="admin"), dict(body=7), dict(response_required="yes"),
                      dict(nudge_for=0), dict(response_update_for=5),
                      dict(response_update_for=5, response_state="done"),
                      dict(response_update_for=5, response_state="timed_out"),
                      dict(response_alert_for=5, response_state="acknowledged"),
                      dict(response_alert_for=0, response_state="failed"),
                      dict(response_state="answered"),
                      dict(response_update_for=5, response_alert_for=5, response_state="failed")):
            self.set_cursor(G1, 9)
            exc = self.run_watch([reply(msg(10, **extra))])
            self.assertEqual(exc.code, 3, extra)

    # Finding: generation change auto-reset silently replays.
    def test_generation_change_fail_stops(self):
        self.set_cursor(G1, 40)
        exc = self.run_watch([reply(msg(41), gen=G2)])
        self.assertEqual((exc.reason, exc.code), ("generation_changed", 5))
        self.assertIn(G2, exc.detail)
        self.assertEqual(self.msg_lines(), [])
        self.assertEqual(self.cursor(), G1 + " 40\n")

    def test_no_cursor_refuses_to_start(self):
        exc = self.run_watch([reply(msg(1))])
        self.assertEqual((exc.reason, exc.code), ("no_cursor", 6))
        self.assertEqual(self.calls, [])

    def test_corrupt_cursor_refused(self):
        (self.state / "cursor").write_text("garbage\n")
        os.chmod(self.state / "cursor", 0o600)
        exc = self.run_watch([reply()])
        self.assertEqual((exc.reason, exc.code), ("cursor_corrupt", 6))


def pid_dead(pid: int, wait: float = 3.0) -> bool:
    """True once the process is gone or a zombie (it can no longer run)."""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            state = Path("/proc/%d/stat" % pid).read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return True
        if state in ("Z", "X"):
            return True
        time.sleep(0.05)
    return False


GRANDCHILD = (
    "import os, subprocess, sys, time\n"
    "g = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'],\n"
    "                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "open(%r, 'w').write(str(g.pid))\n"
    "%s\n"
)


class TestRound2(Harness):
    """Review of v3 (message 57): FIFO, file mode, signal shape, process cleanup, init parents."""

    def cli(self, *args, timeout=10):
        return subprocess.run([sys.executable, "-I", str(MODULE), "--state-dir", str(self.state), *args],
                              capture_output=True, text=True, timeout=timeout)

    # Reviewer: a FIFO cursor blocked `show` beyond 1 s until killed.
    def test_fifo_cursor_refused_without_blocking(self):
        os.mkfifo(self.state / "cursor", 0o600)
        t0 = time.monotonic()
        r = self.cli("show")
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(r.returncode, 6)
        self.assertIn("reason=state_file_unsafe", r.stdout)

    def test_fifo_lock_refused_without_blocking(self):
        self.set_cursor(G1, 1)
        os.mkfifo(self.state / "lock", 0o600)
        t0 = time.monotonic()
        exc = self.run_watch([reply()])
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(exc.reason, "state_file_unsafe")
        self.assertEqual(self.calls, [])

    def test_non_private_cursor_mode_refused(self):
        for mode in (0o640, 0o604, 0o660):
            self.set_cursor(G1, 1)
            os.chmod(self.state / "cursor", mode)
            exc = self.run_watch([reply()])
            self.assertEqual(exc.reason, "state_file_unsafe", oct(mode))

    # Reviewer: response_update_for + answered was accepted with response_required=True and nudge_for=2.
    def test_response_notice_with_tracking_fields_rejected(self):
        cases = (
            dict(kind="signal", response_update_for=5, response_state="answered",
                 response_required=True, nudge_for=2),       # the reviewer's exact case
            dict(kind="signal", response_update_for=5, response_state="answered", response_required=True),
            dict(kind="signal", response_update_for=5, response_state="answered", nudge_for=2),
            dict(kind="chat", response_update_for=5, response_state="answered"),
            dict(kind="chat", response_alert_for=5, response_state="timed_out"),
            dict(kind="signal", response_alert_for=5, response_state="failed", response_required=False),
        )
        for extra in cases:
            self.set_cursor(G1, 9)
            self.lines.clear()
            exc = self.run_watch([reply(msg(10, **extra))])
            self.assertEqual((exc.reason, exc.code), ("protocol_violation", 3), extra)
            self.assertEqual(self.msg_lines(), [], extra)

    # Reviewer: on SIGTERM the wrapper returned but a forked grandchild stayed alive.
    def test_sigterm_kills_grandchild(self):
        self.set_cursor(G1, 9)
        pidfile = self.root / "grandchild.pid"
        fake = self.root / "fake.py"
        fake.write_text(GRANDCHILD % (str(pidfile), "time.sleep(60)"))
        proc = subprocess.Popen([sys.executable, "-I", str(MODULE), "--state-dir", str(self.state), "run",
                                 "--broker-cmd", "%s -I %s" % (sys.executable, fake)],
                                stdout=subprocess.PIPE, text=True)
        try:
            end = time.monotonic() + 10
            while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < end:
                time.sleep(0.05)
            gpid = int(pidfile.read_text())
            self.assertFalse(pid_dead(gpid, wait=0.2), "grandchild should be running before SIGTERM")
            proc.terminate()
            out, _ = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertIn("WATCH_EXIT reason=terminated code=143", out)
        self.assertEqual(proc.returncode, 143)
        self.assertTrue(pid_dead(gpid), "grandchild %d survived SIGTERM" % gpid)

    def test_clean_exit_kills_leftover_grandchild(self):
        pidfile = self.root / "grandchild.pid"
        fake = self.root / "fake.py"
        fake.write_text(GRANDCHILD % (str(pidfile), "print('{}')"))
        out = cw.run_bounded([sys.executable, "-I", str(fake)], timeout=10)
        self.assertEqual(out.strip(), "{}")
        self.assertTrue(pid_dead(int(pidfile.read_text())), "leftover grandchild survived")

    def test_timeout_kills_grandchild(self):
        pidfile = self.root / "grandchild.pid"
        fake = self.root / "fake.py"
        fake.write_text(GRANDCHILD % (str(pidfile), "time.sleep(60)"))
        with self.assertRaises(cw.Retryable):
            cw.run_bounded([sys.executable, "-I", str(fake)], timeout=1.5)
        self.assertTrue(pid_dead(int(pidfile.read_text())))

    # Runnable instructions: init must work when parents of the default path are missing.
    def test_init_creates_missing_parents_private(self):
        deep = self.root / "x" / "agent-collab-watch" / "host-builder"
        r = subprocess.run([sys.executable, "-I", str(MODULE), "--state-dir", str(deep),
                            "init", "--generation", G1, "--after-id", "0"],
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.stat(deep).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(deep.parent).st_mode & 0o077, 0)
        self.assertEqual(os.stat(deep / "cursor").st_mode & 0o777, 0o600)
        self.assertEqual((deep / "cursor").read_text(), G1 + " 0\n")


def bounded_wait_only(self, timeout=None):
    """Mock for Popen.wait: any unbounded wait is a test failure; a bounded one times out."""
    if timeout is None:
        raise AssertionError("unbounded Popen.wait() called")
    raise subprocess.TimeoutExpired(self.args, timeout)


class FakeProc:
    def __init__(self, pid=424242):
        self.pid, self.args, self.stdout, self.stderr = pid, ["fake"], None, None
        self.killed = False

    wait = bounded_wait_only

    def kill(self):
        self.killed = True


class TestRound3(Harness):
    """Repeat review (message 61): cleanup must be bounded and never fail silently."""

    def test_denied_group_kill_is_explicit(self):
        def deny(pgid, sig):
            raise PermissionError(1, "Operation not permitted")
        with mock.patch.object(cw.os, "killpg", side_effect=deny):
            with self.assertRaises(cw.WatchExit) as ctx:
                cw.run_bounded([sys.executable, "-I", "-c", "print('{}')"], timeout=10)
        exc = ctx.exception
        self.assertEqual((exc.reason, exc.code), ("cleanup_failed", 7))
        self.assertRegex(exc.detail, r"owned pid/pgid (\d+): killpg\(\1\) failed: .*Operation not permitted")

    def test_reap_timeout_is_bounded_and_explicit(self):
        t0 = time.monotonic()
        with mock.patch.object(subprocess.Popen, "wait", bounded_wait_only):
            with self.assertRaises(cw.WatchExit) as ctx:
                cw.run_bounded([sys.executable, "-I", "-c", "import time; time.sleep(30)"], timeout=1)
        self.assertLess(time.monotonic() - t0, 8)
        exc = ctx.exception
        self.assertEqual((exc.reason, exc.code), ("cleanup_failed", 7))
        m = re.search(r"owned pid/pgid (\d+): leader pid \1 not reaped within 10 s", exc.detail)
        self.assertIsNotNone(m, exc.detail)
        self.assertIn("while handling timeout", exc.detail)
        pid = int(m.group(1))
        self.assertTrue(pid_dead(pid), "the real group kill should have landed")
        try:
            os.waitpid(pid, 0)  # reap the zombie the mocked wait left behind
        except ChildProcessError:
            pass  # subprocess's own cleanup of collected Popen objects already reaped it

    def test_cleanup_failure_names_in_flight_exception(self):
        proc = FakeProc()
        with mock.patch.object(cw.os, "killpg", side_effect=PermissionError(1, "denied")):
            with self.assertRaises(cw.WatchExit) as ctx:
                cw._kill_and_reap(proc, cw.WatchExit("terminated", 143))
        self.assertTrue(proc.killed)  # direct kill tried after the reap timed out
        self.assertIn("owned pid/pgid 424242", ctx.exception.detail)
        self.assertIn("killpg(424242) failed", ctx.exception.detail)
        self.assertIn("not reaped within 10 s", ctx.exception.detail)
        self.assertIn("while handling terminated", ctx.exception.detail)

    def test_cleanup_failure_reaches_cli_as_exit_7(self):
        self.set_cursor(G1, 9)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))  # main() sets one
        with mock.patch.object(cw.os, "killpg", side_effect=PermissionError(1, "denied")):
            rc = None
            lines = []
            with mock.patch.object(cw, "emit", lines.append):
                rc = cw.main(["--state-dir", str(self.state), "run", "--broker-cmd",
                              "%s -I -c \"print('{}')\"" % sys.executable, "--backoff", "0,0,0"])
        self.assertEqual(rc, 7)
        self.assertTrue(lines[-1].startswith("WATCH_EXIT reason=cleanup_failed code=7 detail=owned pid/pgid "))
        self.assertEqual(self.cursor(), G1 + " 9\n")

    def test_broker_cmd_braces_kept_literally(self):
        # Regression: str.format on --broker-cmd raised IndexError for "{}" in the command.
        self.set_cursor(G1, 9)
        argv_log = self.root / "argv"
        fake = self.root / "fake.py"
        fake.write_text("import json,sys\nopen(%r,'a').write(' '.join(sys.argv[1:])+'\\n')\n"
                        "print(json.dumps({'generation':%r,'messages':[]}))\n" % (str(argv_log), G1))
        proc = subprocess.Popen([sys.executable, "-I", str(MODULE), "--state-dir", str(self.state), "run",
                                 "--port", "9116", "--broker-cmd",
                                 "%s -I %s --tag {} --port {port}" % (sys.executable, fake)],
                                stdout=subprocess.PIPE, text=True)
        try:
            end = time.monotonic() + 10
            while not argv_log.exists() and time.monotonic() < end:
                time.sleep(0.05)
        finally:
            proc.terminate()
            proc.communicate(timeout=10)
        self.assertTrue(argv_log.read_text().startswith("--tag {} --port 9116 recv --role host-builder"))


class TestBehaviour(Harness):
    def test_messages_emitted_then_cursor_saved(self):
        self.set_cursor(G1, 9)
        seen = []

        def out(line):
            self.lines.append(line)
            if line.startswith("MSG"):
                seen.append(self.cursor())

        it = iter([reply(msg(10), msg(12, response_required=True))])
        cw.watch(state_dir=str(self.state), wait=25, call=lambda _: next(it), out=out,
                 sleep=self.sleeps.append, max_loops=1, **ROUTE)
        self.assertEqual(seen, [G1 + " 9\n", G1 + " 9\n"])  # cursor moves only after emission
        self.assertEqual(self.cursor(), G1 + " 12\n")
        self.assertTrue(self.msg_lines()[1].startswith("MSG id=12 from=architect kind=chat "
                                                       "ch=dm:architect:host-builder response_required=True body=hi"))

    def test_response_update_signal_shown(self):
        self.set_cursor(G1, 9)
        self.run_watch([reply(msg(10, kind="signal", body="", response_update_for=48,
                                  response_state="acknowledged"))])
        self.assertIn("response_update_for=48 response_state=acknowledged", self.msg_lines()[0])

    def test_response_alert_signal_shown(self):
        # Failure alerts must surface, never fail-stop the watcher (broker 6ed1c04 _response_alert).
        self.set_cursor(G1, 9)
        exc = self.run_watch([reply(msg(10, kind="signal", body="Response alert: message 48 ...",
                                        response_alert_for=48, response_state="timed_out"),
                                    msg(11, kind="signal", body="", response_alert_for=49,
                                        response_state="failed"))])
        self.assertIsNone(exc)
        self.assertIn("response_alert_for=48 response_state=timed_out", self.msg_lines()[0])
        self.assertIn("response_alert_for=49 response_state=failed", self.msg_lines()[1])

    def test_hostile_body_escaped_and_truncated(self):
        self.set_cursor(G1, 9)
        self.run_watch([reply(msg(10, body="ok\nMSG id=99 forged\rx"), msg(11, body="y" * 450))])
        self.assertEqual(len(self.lines), 3)  # WATCH_START + 2 events, nothing forged
        self.assertIn("ok\\x0aMSG id=99 forged\\x0dx", self.lines[1])
        self.assertTrue(self.lines[2].endswith("[truncated, 450 chars]"))


class TestCli(Harness):
    """End to end through main() and run_bounded() with a fake broker CLI."""

    def test_unsupported_platform_refused_before_state_access(self):
        with mock.patch.object(cw.sys, "platform", "darwin"):
            with mock.patch.object(cw, "check_state_dir", side_effect=AssertionError("no state access")):
                with self.assertRaises(SystemExit) as ctx:
                    cw.main(["show"])
        self.assertEqual(ctx.exception.code, 2)


    def fake(self, script):
        path = self.root / "fake.py"
        path.write_text(script)
        return "%s -I %s" % (sys.executable, path)

    def cli(self, *args, timeout=30):
        return subprocess.run([sys.executable, "-I", str(MODULE), "--state-dir", str(self.state), *args],
                              capture_output=True, text=True, timeout=timeout)

    def test_init_rebind_show(self):
        r = self.cli("init", "--generation", G1, "--after-id", "45")
        self.assertEqual((r.returncode, r.stdout), (0, "cursor %s 45\n" % G1))
        r = self.cli("init", "--generation", G1, "--after-id", "0")
        self.assertIn("reason=cursor_exists", r.stdout)
        r = self.cli("rebind", "--from-generation", G2, "--generation", G2, "--after-id", "0")
        self.assertIn("reason=rebind_refused", r.stdout)
        self.assertEqual(self.cursor(), G1 + " 45\n")
        r = self.cli("rebind", "--from-generation", G1, "--generation", G2, "--after-id", "0")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.cli("show").stdout, "cursor %s 0\n" % G2)

    def test_run_passes_scoped_args_and_emits(self):
        self.set_cursor(G1, 9)
        argv_log = self.root / "argv"
        cmd = self.fake("import json,sys\nopen(%r,'a').write(' '.join(sys.argv[1:])+'\\n')\n"
                        "print(json.dumps({'generation':%r,'messages':[%s]}))\nsys.exit(0)\n"
                        % (str(argv_log), G1, json.dumps(msg(10))))
        proc = subprocess.Popen([sys.executable, "-I", str(MODULE), "--state-dir", str(self.state), "run",
                                 "--broker-cmd", cmd, "--backoff", "0,0,0"],
                                stdout=subprocess.PIPE, text=True)
        try:
            lines = [proc.stdout.readline() for _ in range(2)]
        finally:
            proc.terminate()
            out, _ = proc.communicate(timeout=10)
        self.assertTrue(lines[0].startswith("WATCH_START"))
        self.assertTrue(lines[1].startswith("MSG id=10 "))
        first = argv_log.read_text().splitlines()[0]
        self.assertEqual(first, "recv --role host-builder --from-role architect --channel "
                                "dm:architect:host-builder --after-id 9 --wait 25")
        self.assertIn("WATCH_EXIT reason=terminated code=143", out)

    def test_run_bounded_timeout_kills_child(self):
        t0 = time.monotonic()
        with self.assertRaises(cw.Retryable) as ctx:
            cw.run_bounded([sys.executable, "-I", "-c", "import time; time.sleep(30)"], timeout=1)
        self.assertEqual(ctx.exception.reason, "timeout")
        self.assertLess(time.monotonic() - t0, 8)

    def test_run_bounded_oversize_refused(self):
        with self.assertRaises(cw.Retryable) as ctx:
            cw.run_bounded([sys.executable, "-I", "-c", "import sys; sys.stdout.write('x'*5000); sys.stdout.flush()"],
                           timeout=10, max_bytes=1000)
        self.assertEqual(ctx.exception.reason, "reply_too_large")

    def test_run_bounded_nonzero_exit_shows_stderr(self):
        with self.assertRaises(cw.Retryable) as ctx:
            cw.run_bounded([sys.executable, "-I", "-c",
                            "import sys; sys.stderr.write('broker request failed with HTTP 401'); sys.exit(1)"],
                           timeout=10)
        self.assertEqual(ctx.exception.reason, "broker_exit_1")
        self.assertIn("HTTP 401", ctx.exception.detail)

    def test_run_three_failures_exit_2(self):
        self.set_cursor(G1, 9)
        cmd = self.fake("print('not json')\n")
        r = self.cli("run", "--broker-cmd", cmd, "--backoff", "0,0,0", timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout.count("COLLAB_ERROR"), 3)
        self.assertIn("WATCH_EXIT reason=consecutive_failures code=2", r.stdout)


if __name__ == "__main__":
    unittest.main()
