from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

SPEC = importlib.util.spec_from_file_location("codexbridge", Path(__file__).parents[1] / "codexbridge.py")
assert SPEC and SPEC.loader
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)


def args(tmp_path, **changes):
    values = dict(thread="test thread", repo=tmp_path, role="architect", peer="builder",
                  channel="test:chat", from_now=True, max_runtime=60, max_messages=1, queue_timeout=5)
    values.update(changes)
    return argparse.Namespace(**values)


def message(number=4, **changes):
    result = {"id": number, "body": "hello $(touch /tmp/never) `uname` ; --resume", "to": "architect",
              "from": "builder", "channel": "test:chat", "kind": "chat"}
    result.update(changes)
    return result


class FakeClient:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def get(self, path, *, timeout):
        self.calls.append((path, timeout))
        return next(self.replies)


def test_skips_history_scopes_long_poll_and_reports_only_queue(tmp_path):
    client = FakeClient([{"generation": "g", "total": 3},
                         {"generation": "g", "total": 4, "messages": [message()]}])
    events, delivered = [], []
    count = bridge.run_bridge(args(tmp_path), client,
                              deliver=lambda *values: delivered.append(values), report=events.append)
    assert count == 1 and delivered[0][2] == message()
    query = parse_qs(urlsplit(client.calls[1][0]).query)
    assert query == {"role": ["architect"], "from": ["builder"], "channel": ["test:chat"],
                     "after_id": ["3"], "wait": ["30"], "generation": ["g"]}
    assert events[1] == {"state": "queued_to_codex", "message_id": 4}
    assert "read" not in json.dumps(events) and "answered" not in json.dumps(events)


def test_queue_uses_literal_argv_and_does_not_resume(tmp_path, monkeypatch):
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(bridge.subprocess, "run", run)
    bridge.queue_message("a thread", tmp_path, message(), 3)
    command, kwargs = calls[0]
    assert command[:5] == ["codex", "queue", "--thread", "a thread", "--message"]
    assert message()["body"] in command[5]
    assert len(command) == 6 and "--resume" not in command
    assert not kwargs.get("shell") and kwargs["timeout"] == 3 and kwargs["cwd"] == tmp_path


@pytest.mark.parametrize("failure", [1, subprocess.TimeoutExpired("codex", 1), OSError("missing")])
def test_uncertain_enqueue_fails_without_retry_or_receipt(tmp_path, monkeypatch, failure):
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if isinstance(failure, Exception):
            raise failure
        return subprocess.CompletedProcess(command, failure)
    monkeypatch.setattr(bridge.subprocess, "run", run)
    client = FakeClient([{"generation": "g", "total": 3},
                         {"generation": "g", "total": 4, "messages": [message()]}])
    events = []
    with pytest.raises(bridge.BridgeError, match="uncertain"):
        bridge.run_bridge(args(tmp_path), client, deliver=bridge.queue_message, report=events.append)
    assert len(calls) == 1 and len(events) == 1


@pytest.mark.parametrize("snapshot", [{"generation": "new", "total": 20},
                                      {"generation": "g", "total": 2},
                                      {"total": 20}])
def test_generation_change_clear_or_old_broker_refused(tmp_path, snapshot):
    client = FakeClient([{"generation": "g", "total": 3}, {**snapshot, "messages": []}])
    with pytest.raises(bridge.BridgeError):
        bridge.run_bridge(args(tmp_path), client, report=lambda _: None)


@pytest.mark.parametrize("change", [{"id": 3}, {"id": True}, {"id": 5}, {"body": "x\ny"},
                                    {"body": "x" * 4097}, {"to": "other"}, {"from": "other"},
                                    {"channel": "other"}, {"kind": "unknown"}])
def test_malformed_or_wrong_scope_message_never_delivered(tmp_path, change):
    client = FakeClient([{"generation": "g", "total": 3},
                         {"generation": "g", "total": 4, "messages": [message(**change)]}])
    with pytest.raises(bridge.BridgeError):
        bridge.run_bridge(args(tmp_path), client,
                          deliver=lambda *unused: pytest.fail("must not deliver"), report=lambda _: None)


def test_cursor_advances_only_after_success(tmp_path):
    client = FakeClient([{"generation": "g", "total": 3},
                         {"generation": "g", "total": 4, "messages": [message()]},
                         {"generation": "g", "total": 5, "messages": [message(5)]}])
    bridge.run_bridge(args(tmp_path, max_messages=2), client,
                      deliver=lambda *unused: None, report=lambda _: None)
    assert parse_qs(urlsplit(client.calls[2][0]).query)["after_id"] == ["4"]


def test_runtime_limit_does_not_deliver_after_deadline(tmp_path):
    client = FakeClient([{"generation": "g", "total": 3}])
    clock = iter([10, 71])
    events = []
    assert bridge.run_bridge(args(tmp_path), client, clock=lambda: next(clock), report=events.append) == 0
    assert len(client.calls) == 1 and events[-1]["reason"] == "runtime limit"


def test_private_token_required_and_symlink_refused(tmp_path):
    path = tmp_path / "token"
    with pytest.raises(bridge.BridgeError):
        bridge.read_token(path)
    path.write_text("x" * 32)
    path.chmod(0o600)
    assert bridge.read_token(path) == "x" * 32
    if os.name == "posix":
        path.chmod(0o644)
        with pytest.raises(bridge.BridgeError):
            bridge.read_token(path)
        path.chmod(0o600)
        link = tmp_path / "link"
        link.symlink_to(path)
        with pytest.raises(bridge.BridgeError):
            bridge.read_token(link)
    path.write_text("short")
    with pytest.raises(bridge.BridgeError):
        bridge.read_token(path)


def test_redirect_cannot_forward_token():
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/stolen")
            self.end_headers()
        def log_message(self, *unused):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = bridge.BrokerClient(server.server_port, "x" * 32)
        with pytest.raises(bridge.BridgeError, match="redirect"):
            client.get("/status", timeout=1)
        assert seen == ["/status"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_actual_fake_codex_executable_receives_literal_message(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX executable fixture")
    executable = tmp_path / "codex"
    output = tmp_path / "argv.json"
    executable.write_text("#!/usr/bin/env python3\nimport json, pathlib, sys\n"
                          "pathlib.Path('argv.json').write_text(json.dumps(sys.argv[1:]))\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    bridge.queue_message("literal thread", tmp_path, message(), 5)
    received = json.loads(output.read_text())
    assert received[:4] == ["queue", "--thread", "literal thread", "--message"]
    assert received[4].endswith(message()["body"])


@pytest.mark.parametrize("clear", [False, True])
def test_real_broker_long_poll_delivers_new_scoped_message_or_stops_on_clear(tmp_path, clear):
    spec = importlib.util.spec_from_file_location("broker_for_codex_test", Path(__file__).parents[1] / "broker.py")
    assert spec and spec.loader
    broker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(broker)
    store = broker.MessageStore()
    store.send(to="architect", from_actor="builder", body="old", kind="chat", channel="test:chat")
    server = broker.make_server(port=0, store=store, auth_token="x" * 32)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    listening = threading.Event()
    events, delivered, errors = [], [], []
    def report(event):
        events.append(event)
        if event["state"] == "listening":
            listening.set()
    def run():
        try:
            bridge.run_bridge(args(tmp_path, max_runtime=3),
                              bridge.BrokerClient(server.server_port, "x" * 32),
                              deliver=lambda *values: delivered.append(values), report=report)
        except Exception as exc:
            errors.append(exc)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert listening.wait(2)
        if clear:
            store.clear()
        else:
            store.send(to="architect", from_actor="unrelated", body="wrong peer", kind="chat", channel="test:chat")
            store.send(to="architect", from_actor="builder", body="new", kind="chat", channel="test:chat")
        worker.join(5)
        assert not worker.is_alive()
        if clear:
            assert not delivered and len(errors) == 1
            assert isinstance(errors[0], bridge.BridgeError) and "cleared" in str(errors[0])
        else:
            assert not errors and [item[2]["body"] for item in delivered] == ["new"]
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join()
        worker.join(5)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
def test_fifo_token_is_rejected_without_waiting_for_writer(tmp_path):
    token = tmp_path / "token-fifo"
    os.mkfifo(token, 0o600)
    result = subprocess.run([
        os.sys.executable, str(Path(__file__).parents[1] / "codexbridge.py"),
        "--thread", "test", "--repo", str(tmp_path), "--channel", "test:chat",
        "--token-file", str(token),
    ], timeout=3, capture_output=True, text=True)
    assert result.returncode == 1 and "regular file" in result.stderr


def test_signal_progress_is_skipped_but_timeout_alert_and_chat_are_delivered(tmp_path):
    client = FakeClient([{'generation': 'g', 'total': 3},
        {'generation': 'g', 'total': 6, 'messages': [message(4, kind='signal'),
         message(5, kind='signal', response_alert_for=1, response_state='timed_out'), message(6)]}])
    delivered, events = [], []
    assert bridge.run_bridge(args(tmp_path, max_messages=2), client,
        deliver=lambda *values: delivered.append(values), report=events.append) == 2
    assert [values[2]['id'] for values in delivered] == [5, 6]
    assert any(event['state'] == 'response_alert' for event in events)


def test_nudge_resume_only_when_opted_in_and_only_for_nudges(tmp_path, monkeypatch):
    commands, reports = [], []
    def run(command, **kwargs):
        commands.append(command)
        kwargs['stderr'].write(b'warning: could not resume\n')
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(bridge.subprocess, 'run', run)
    for enabled, nudge in [(False, True), (True, False), (True, True)]:
        tracked = dict(message(), response_required=True)
        if nudge:
            tracked['nudge_for'] = 1
        client = FakeClient([{'generation': 'g', 'total': 3},
                            {'generation': 'g', 'total': 4, 'messages': [tracked]}])
        bridge.run_bridge(args(tmp_path, nudge_resume=enabled), client,
                          deliver=bridge.queue_message, report=reports.append)
    assert ['--resume' in command for command in commands] == [False, False, True]
    wake = [event for event in reports if event['state'] == 'wake_requested']
    assert len(wake) == 1 and wake[0]['warning_present'] is True
    assert 'not confirmed' in wake[0]['meaning']
    assert 'respond --message-id 1 --generation g --actor architect --state acknowledged' in commands[-1][5]


def test_tracked_enqueue_failure_is_reported_without_ack(tmp_path):
    class Client(FakeClient):
        def __init__(self, replies):
            super().__init__(replies)
            self.receipts = []
        def post(self, path, data, *, timeout):
            self.receipts.append((path, data))
    client = Client([{'generation': 'g', 'total': 3},
        {'generation': 'g', 'total': 4, 'messages': [dict(message(), response_required=True)]}])
    def fail(*args):
        raise bridge.BridgeError('failed')
    with pytest.raises(bridge.BridgeError):
        bridge.run_bridge(args(tmp_path), client, deliver=fail, report=lambda event: None)
    assert [path for path, data in client.receipts] == ['/response', '/send']
    assert client.receipts[0][1]['state'] == 'failed'
    assert client.receipts[0][1]['message_id'] == 4


def test_successful_tracked_queue_does_not_claim_acknowledgement(tmp_path):
    client = FakeClient([{'generation': 'g', 'total': 3},
        {'generation': 'g', 'total': 4, 'messages': [dict(message(), response_required=True)]}])
    delivered = []
    bridge.run_bridge(args(tmp_path), client, deliver=lambda *values: delivered.append(values),
                      report=lambda event: None)
    assert '--state acknowledged' in delivered[0][2]['_response_command']
    assert not hasattr(client, 'post')


def test_pending_startup_requires_explicit_recovery(tmp_path):
    client = FakeClient([{'generation': 'g', 'responses': [
        {'message_id': 2, 'to': 'architect', 'from': 'builder',
         'channel': 'test:chat', 'state': 'queued'}]}])
    with pytest.raises(bridge.BridgeError, match='pending incoming requests'):
        bridge.startup_cursor(args(tmp_path, from_now=False), client, 'g', 3)


@pytest.mark.parametrize('generation,cursor', [('old', 1), ('g', 4), ('g', -1)])
def test_invalid_recovery_refuses_before_enqueue(tmp_path, generation, cursor):
    with pytest.raises(bridge.BridgeError, match='recovery requires'):
        bridge.startup_cursor(args(tmp_path, from_now=False, after_id=cursor,
                                  generation=generation), FakeClient([]), 'g', 3)


def test_explicit_recovery_delivers_original_request(tmp_path):
    client = FakeClient([{'generation': 'g', 'total': 4},
                         {'generation': 'g', 'total': 4, 'messages': [message()]}])
    delivered = []
    bridge.run_bridge(args(tmp_path, from_now=False, after_id=3, generation='g'), client,
                      deliver=lambda *values: delivered.append(values), report=lambda _: None)
    assert delivered[0][2]['id'] == 4
    assert parse_qs(urlsplit(client.calls[1][0]).query)['after_id'] == ['3']


def test_startup_ignores_other_routes_and_completed_requests(tmp_path):
    records = [dict(message_id=2, to='architect', **{'from': 'builder'},
                    channel='test:chat', state='answered'),
               dict(message_id=3, to='other', **{'from': 'builder'},
                    channel='test:chat', state='queued')]
    client = FakeClient([{'generation': 'g', 'responses': records}])
    assert bridge.startup_cursor(args(tmp_path, from_now=False), client, 'g', 3) == 3


def test_startup_detects_generation_change(tmp_path):
    client = FakeClient([{'generation': 'new', 'responses': []}])
    with pytest.raises(bridge.BridgeError, match='broker changed'):
        bridge.startup_cursor(args(tmp_path, from_now=False), client, 'g', 3)


@pytest.mark.parametrize('tracked,nudge,expected', [(True, False, True),
                                                  (False, False, False),
                                                  (True, True, False)])
def test_initial_request_resume_is_explicit_and_scoped(tmp_path, tracked, nudge, expected):
    item = message(response_required=tracked)
    if nudge:
        item['nudge_for'] = 1
    client = FakeClient([{'generation': 'g', 'total': 3},
                         {'generation': 'g', 'total': 4, 'messages': [item]}])
    delivered = []
    bridge.run_bridge(args(tmp_path, resume_on_request=True), client,
                      deliver=lambda *values: delivered.append(values), report=lambda _: None)
    assert bool(delivered[0][2].get('_nudge_resume')) is expected


def test_cli_recovery_options():
    parsed = bridge.build_parser().parse_args([
        '--thread', 'thread', '--repo', '.', '--channel', 'test:chat',
        '--after-id', '0', '--generation', 'g', '--resume-on-request'])
    assert parsed.after_id == 0 and parsed.generation == 'g' and parsed.resume_on_request


@pytest.mark.parametrize('enabled', [False, True])
def test_timeout_alert_resume_is_explicit_without_ack(tmp_path, enabled):
    item = message(kind='signal', response_alert_for=1, response_state='timed_out')
    client = FakeClient([{'generation': 'g', 'total': 3},
                         {'generation': 'g', 'total': 4, 'messages': [item]}])
    delivered = []
    bridge.run_bridge(args(tmp_path, resume_on_alert=enabled), client,
                      deliver=lambda *values: delivered.append(values), report=lambda _: None)
    assert bool(delivered[0][2].get('_nudge_resume')) is enabled
    assert '_response_command' not in delivered[0][2]


@pytest.mark.parametrize('state', ['acknowledged', 'working', 'answered'])
def test_response_update_is_informational_and_can_wake(tmp_path, state):
    item = message(kind='signal', response_update_for=1, response_state=state)
    client = FakeClient([{'generation': 'g', 'total': 3},
                         {'generation': 'g', 'total': 4, 'messages': [item]}])
    delivered = []
    bridge.run_bridge(args(tmp_path, resume_on_response=True), client,
                      deliver=lambda *values: delivered.append(values), report=lambda _: None)
    assert delivered[0][2]['_nudge_resume'] is True
    assert '_response_command' not in delivered[0][2]
    assert not hasattr(client, 'post')


@pytest.mark.parametrize('change', [{'response_update_for': True}, {'response_update_for': 0},
    {'response_state': 'failed'}, {'response_required': False}, {'nudge_for': 1},
    {'response_alert_for': 1}])
def test_malformed_response_update_is_refused(tmp_path, change):
    item = message(kind='signal', response_update_for=1, response_state='answered')
    item.update(change)
    client = FakeClient([{'generation': 'g', 'total': 3},
                         {'generation': 'g', 'total': 4, 'messages': [item]}])
    with pytest.raises(bridge.BridgeError, match='invalid response update'):
        bridge.run_bridge(args(tmp_path), client,
                          deliver=lambda *unused: pytest.fail('must not deliver'), report=lambda _: None)


class NoticeClient(FakeClient):
    def __init__(self, replies, fail=False):
        super().__init__(replies)
        self.posts = []
        self.fail = fail

    def post(self, path, data, *, timeout):
        self.posts.append((path, data, timeout))
        if self.fail:
            raise bridge.BridgeError('broker request failed; delivery stopped')
        return {}


def notices(client):
    return [data for path, data, timeout in client.posts if path == '/send']


def assert_one_notice(client, reason, queued, last_id):
    sent = [(data, timeout) for path, data, timeout in client.posts if path == '/send']
    assert len(sent) == 1
    data, timeout = sent[0]
    assert timeout <= 5
    assert data == {'to': 'builder', 'from': 'architect', 'channel': 'test:chat', 'kind': 'signal',
                    'body': f'[bridge] delivery to architect stopped: {reason}; queued {queued}; '
                            f'last id {last_id}; start a new bridge to resume'}
    return data['body']


def test_stop_notice_on_message_limit(tmp_path):
    client = NoticeClient([{'generation': 'g', 'total': 3},
                           {'generation': 'g', 'total': 4, 'messages': [message()]}])
    events = []
    assert bridge.run_bridge(args(tmp_path), client, deliver=lambda *unused: None,
                             report=events.append) == 1
    body = assert_one_notice(client, 'message limit', 1, 4)
    assert message()['body'] not in body
    assert events[-1] == {'state': 'stopped', 'reason': 'message limit', 'queued': 1}


def test_stop_notice_on_runtime_limit(tmp_path):
    client = NoticeClient([{'generation': 'g', 'total': 3}])
    clock = iter([10, 71])
    events = []
    assert bridge.run_bridge(args(tmp_path), client, clock=lambda: next(clock),
                             report=events.append) == 0
    assert_one_notice(client, 'runtime limit', 0, 'none')
    assert events[-1]['reason'] == 'runtime limit'


def test_stop_notice_on_broker_restart(tmp_path):
    client = NoticeClient([{'generation': 'g', 'total': 3},
                           {'generation': 'g', 'total': 4, 'messages': [message()]},
                           {'generation': 'new', 'total': 0, 'messages': []}])
    with pytest.raises(bridge.BridgeError, match='restarted or cleared'):
        bridge.run_bridge(args(tmp_path, max_messages=2), client,
                          deliver=lambda *unused: None, report=lambda _: None)
    assert_one_notice(client, 'broker restarted or cleared', 1, 4)


def test_stop_notice_on_interrupt(tmp_path):
    client = NoticeClient([{'generation': 'g', 'total': 3},
                           {'generation': 'g', 'total': 4, 'messages': [message()]}])
    def interrupt(*unused):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        bridge.run_bridge(args(tmp_path), client, deliver=interrupt, report=lambda _: None)
    assert_one_notice(client, 'interrupted', 0, 'none')


def test_stop_notice_is_one_short_line_without_message_content(tmp_path):
    client = NoticeClient([{'generation': 'g', 'total': 3},
                           {'generation': 'g', 'total': 4, 'messages': [message()]}])
    def fail(*unused):
        raise bridge.BridgeError('Codex enqueue failed\x00 or\ntimed out ' + 'x' * 500 + '; ' + 'z' * 500)
    with pytest.raises(bridge.BridgeError):
        bridge.run_bridge(args(tmp_path), client, deliver=fail, report=lambda _: None)
    [notice] = notices(client)
    body = notice['body']
    assert body.startswith('[bridge] delivery to architect stopped: Codex enqueue failed or timed out x')
    assert body.endswith('; queued 0; last id none; start a new bridge to resume')
    assert len(body) < 300 and 'z' not in body
    assert not any(ord(c) < 32 or ord(c) == 127 for c in body)
    assert message()['body'] not in body


@pytest.mark.parametrize('first', ['status_fails', 'argument_error'])
def test_no_stop_notice_before_listening(tmp_path, first):
    class Client(NoticeClient):
        def get(self, path, *, timeout):
            if first == 'status_fails':
                raise bridge.BridgeError('broker request failed; delivery stopped')
            return super().get(path, timeout=timeout)
    client = Client([{'generation': 'g', 'total': 3}])
    options = {} if first == 'status_fails' else {'from_now': False, 'generation': 'g'}
    events = []
    with pytest.raises(bridge.BridgeError):
        bridge.run_bridge(args(tmp_path, **options), client, report=events.append)
    assert client.posts == [] and events == []


@pytest.mark.parametrize('case,code', [('message_limit', 0), ('restart', 1), ('interrupt', 130)])
def test_failing_stop_notice_keeps_exit_code_and_report(tmp_path, monkeypatch, capsys, case, code):
    token = tmp_path / 'token'
    token.write_text('x' * 32)
    token.chmod(0o600)
    replies = [{'generation': 'g', 'total': 3},
               {'generation': 'g', 'total': 4, 'messages': [message(to='astra', **{'from': 'cto'})]}]
    if case == 'restart':
        replies[1] = {'generation': 'new', 'total': 0, 'messages': []}
    client = NoticeClient(replies, fail=True)
    monkeypatch.setattr(bridge, 'BrokerClient', lambda port, token: client)
    def run(command, **kwargs):
        if case == 'interrupt':
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(bridge.subprocess, 'run', run)
    result = bridge.main(['--thread', 'test thread', '--repo', str(tmp_path), '--role', 'astra',
                          '--peer', 'cto', '--channel', 'test:chat', '--token-file', str(token),
                          '--max-messages', '1', '--from-now'])
    out, err = capsys.readouterr()
    assert result == code and len(client.posts) == 1
    assert client.posts[0][1]['to'] == 'cto' and client.posts[0][1]['from'] == 'astra'
    last = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
    if case == 'message_limit':
        assert last == {'state': 'stopped', 'reason': 'message limit', 'queued': 1} and err == ''
    elif case == 'restart':
        assert err == 'codexbridge: broker restarted or cleared; start a new bridge explicitly\n'
    else:
        assert last == {'state': 'stopped', 'reason': 'interrupted'} and err == ''


@pytest.mark.skipif(importlib.util.find_spec('fcntl') is None, reason='collab_watch requires fcntl')
@pytest.mark.parametrize('clear', [False, True])
def test_real_broker_accepts_stop_notice_and_watcher_validates_it(tmp_path, clear):
    spec = importlib.util.spec_from_file_location('broker_for_notice_test', Path(__file__).parents[1] / 'broker.py')
    assert spec and spec.loader
    broker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(broker)
    spec = importlib.util.spec_from_file_location('collab_watch_for_notice_test',
                                                  Path(__file__).parents[1] / 'collab_watch.py')
    assert spec and spec.loader
    watch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watch)
    store = broker.MessageStore()
    server = broker.make_server(port=0, store=store, auth_token='x' * 32)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    listening = threading.Event()
    errors = []
    def report(event):
        if event['state'] == 'listening':
            listening.set()
    def deliver(*unused):
        if clear:
            store.clear()
    client = bridge.BrokerClient(server.server_port, 'x' * 32)
    def run():
        try:
            bridge.run_bridge(args(tmp_path, max_runtime=5, max_messages=2), client,
                              deliver=deliver, report=report)
        except Exception as exc:
            errors.append(exc)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert listening.wait(2)
        store.send(to='architect', from_actor='builder', body='private task text', kind='chat',
                   channel='test:chat')
        if not clear:
            store.send(to='architect', from_actor='builder', body='second', kind='chat', channel='test:chat')
        worker.join(8)
        assert not worker.is_alive()
        assert len(errors) == int(clear)
        payload = client.get('/recv?' + bridge.urlencode({'role': 'builder', 'from': 'architect',
                                                         'channel': 'test:chat', 'after_id': 0}), timeout=5)
        [notice] = watch.parse_reply(json.dumps(payload), role='builder', peer='architect',
                                     channel='test:chat', generation=payload['generation'], last_id=0)
        expected = ('broker restarted or cleared; queued 1; last id 1' if clear
                    else 'message limit; queued 2; last id 2')
        assert notice['kind'] == 'signal' and notice['body'] == (
            f'[bridge] delivery to architect stopped: {expected}; start a new bridge to resume')
        assert 'x' * 32 not in notice['body'] and 'private task text' not in notice['body']
        assert watch.format_event(notice).startswith('MSG id=')
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join()
        worker.join(5)
