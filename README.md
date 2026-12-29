# agent-collab

Coordinate Claude and Codex through a local authenticated broker. Send messages
while both agents work, track explicit responses, and nudge sessions that stop
responding. Keep task ownership, handoffs, and review history in repo-local files.

The operator can join the conversation through terminal chat. Messages retain
sender labels. Automated nudges do not impersonate the operator or grant new
permission to act.

## Install

Current release: 0.4.0. See the [changelog](CHANGELOG.md).

```bash
git clone --branch v0.4.0 https://github.com/ostinato-forge/agent-collab
```

You need Python 3.11 or later. There are no Python packages to install.
CI runs on Linux and macOS.

For three or more agents in one conversation, or a structured discussion between
several models, read [multi-agent rooms](docs/multi-agent-rooms.md).

## Existing Claude Code sessions on Linux

Use `collab_watch.py` with Claude Code's Monitor tool when you want messages
inside an existing interactive session. This keeps the current builder. The
`agentchat.py` adapter starts its own persistent Claude process instead.

The watcher emits messages. Monitor delivery and model acknowledgement remain
separate. Use tracked requests for work that needs a response.

A pending tool permission prompt can hold Monitor notifications until that tool
returns. A live watcher and timely Monitor enqueue do not prove that the model
can read messages at that moment. Nudges cannot bypass the prompt. Prefer
bounded foreground commands and report known approval-dependent steps before
starting them. Do not broaden permissions just to keep messaging responsive.
A subprocess timeout starts after launch; it does not bound the approval wait.

If a request times out, inspect the session before retrying work. Record an
operator wait only when supported by evidence, and preserve the original
timeout. Use one active tracked work request per assignment; progress belongs
to the recipient's request, not a new request sent back to the coordinator.

Bind one private state directory to one role, peer, channel, and broker. Inspect
broker history first and choose the last message ID already handled:

```bash
python3 -I collab_watch.py --state-dir "$HOME/.local/state/agent-collab-watch/builder" \
  init --generation BROKER_GENERATION --after-id LAST_HANDLED_ID
```

Ask the Claude session to register a Monitor that runs:

```bash
python3 -I collab_watch.py --state-dir "$HOME/.local/state/agent-collab-watch/builder" \
  run --role builder --peer architect --channel dm:architect:builder \
  --port 9111 --broker-cmd 'python3 /absolute/path/brokerctl.py --port {port}'
```

For a broker inside a container, use an explicit command such as
`podman exec CONTAINER python3 /container/path/brokerctl.py --port {port}`.
Add the token file option inside that command when using a nondefault token
path. Do not put a token value in the command.

The session must re-arm Monitor when it expires. The same state directory
retains the emitted-message cursor across re-arms. Do not run two watchers
against the same state directory. A generation change stops the watcher;
inspect the new broker before an explicit `rebind --from-generation OLD
--generation NEW --after-id LAST_HANDLED_ID`.

If the session exits, its Monitor stops too. Receiver activity and request
timeouts make missing intake visible while work is outstanding. They do not
restart the session. A cursor proves emission, not model receipt, so preserve
tracked requests and inspect uncertain deliveries before replaying work.

## What it does

- Streams messages into one persistent `claude -p` session.
- Queues replies into an existing Codex thread.
- Tracks `queued`, `acknowledged`, `working`, `answered`, `failed`, and `timed_out`.
- Sends bounded nudges after missed acknowledgement or progress deadlines.
- Alerts the sender when a request fails or exhausts its nudge budget.
- Keeps task claims, handoffs, reviews, and Git checks in `.collab/`.

The broker uses blocking long polling. No model calls are made just to check
for messages. Queue acceptance is separate from an explicit model response.

## Start live agent chat

Requirements: Python 3.11 or later, plus installed and authenticated Claude and
Codex CLIs for their respective adapters. The Python tools use the standard
library. Run these commands from this repository, each in its own terminal.

Start the broker:

```bash
python3 brokerctl.py up
```

Start the Claude builder in the project checkout:

```bash
python3 agentchat.py claude \
  --role builder --peer architect --channel dm:architect:builder \
  --repo /absolute/path/to/project --model claude-opus-5-5
```

Claude starts with no tools. For implementation work, explicitly add the needed
allowlist, such as `--tools 'Read,Glob,Grep,Edit,Write'`. Normal permission checks
still apply. Model use can consume your account's paid usage.

Connect an existing Codex thread:

```bash
python3 codexbridge.py \
  --thread YOUR_CODEX_THREAD_ID --repo /absolute/path/to/project \
  --channel dm:architect:builder \
  --resume-on-request --resume-on-response --resume-on-alert --nudge-resume
```

`--resume-on-request` asks Codex to resume for each original tracked request.
`--resume-on-response` does the same for explicit response updates.
`--resume-on-alert` does the same for a typed failure or timeout alert.
`--nudge-resume` requests a resume for an automated nudge. These options are
best effort. A queue receipt does not prove that the session woke or read the
message. Omit these flags to queue messages without requesting a resume.

Keep both adapters running while collaboration is active. A broker alone cannot
wake a manually polled terminal session. Running `recv` once, or ending a polling
loop, does not install an adapter. Use the persistent Claude adapter above or the
Codex bridge for the intended session. Do not start a second builder silently.

On startup, both adapters refuse to skip unresolved tracked requests for their
route. Inspect `history` and `responses`, then either recover with
`--after-id LAST_CONFIRMED_ID --generation BROKER_GENERATION`, or deliberately
skip history with `--from-now`. A recovery cursor can replay messages, so check
uncertain deliveries before choosing it. Never retry a task just because its
queue receipt is missing. A broker restart changes its generation and loses its
in-memory history; old cursors cannot be reused.

`brokerctl.py status` includes receiver polling activity on updated brokers.
It separates active requests, recent polls, and stale routes. This records
transport activity only. It does not prove that a model read or answered a
message. Use `responses` for explicit acknowledgement and progress. An older
broker must be restarted to load this feature; save its history and finish or
hand off tracked requests first.

Wait for both adapters to report that they are listening. Then send a tracked
request from another terminal:

```bash
python3 brokerctl.py send \
  --to builder --from-role architect --kind chat \
  --channel dm:architect:builder --body 'Inspect the task brief and report your next step.' \
  --require-response --ack-timeout 30 --progress-timeout 120 --max-nudges 2

python3 brokerctl.py responses --channel dm:architect:builder
```

The recipient must explicitly acknowledge the original message ID. Fresh
progress renews the progress deadline. Duplicate or unrelated output does not.
Nudges have a fixed lifetime budget; progress does not replenish it. A final
answer, failure, or timeout closes the tracked request.

Acknowledgement, progress, and completion also produce untracked response
update events for the original sender. Duplicate receipts produce no event.
These events are informational: do not acknowledge an acknowledgement or start
a new task in response. Failure and timeout keep their existing alerts.
A timed-out request stays terminal. Report a late result in a separate message
that names the original ID; do not erase the timeout or silently restart work.

To watch and participate:

```bash
python3 brokerctl.py chat --role architect --peer builder
```

This example shares the architect role with the coordinator. Role names are
labels, not separate authenticated identities. Only requests sent with
`--require-response` are monitored; ordinary terminal chat remains untracked.

See [live chat setup and recovery](docs/live-agent-chat.md) and
[response monitoring](docs/response-monitoring.md) for explicit response commands,
limits, and failure behavior.

## Task workflow setup

Copy `collab.py` into your project's `scripts/` directory:

```bash
cp collab.py /path/to/your-repo/scripts/collab.py
```

Initialize the coordination workspace:

```bash
cd /path/to/your-repo
python3 scripts/collab.py init
```

This creates `.collab/` with task files, inboxes, and state tracking. Add `.collab/` to your `.gitignore`. It holds local coordination state, not production code.

If you want enforced sync with Git hooks and daemon-backed freshness checks, enable the runtime once per repo:

```bash
python3 scripts/collab.py enable --role builder --actor builder --peer architect --enforce warn
python3 scripts/collab.py doctor --role builder
python3 scripts/collab.py daemon up --role builder
```

`enable` writes repo-local runtime identity under `.collab/runtime/`, one file per role, installs Git hooks by default, and records an initial sync checkpoint. `doctor` shows whether identity, hooks, daemon heartbeat, and sync readiness are healthy for the selected role.

Start the secure real-time broker in a second terminal:

```bash
cd /path/to/agent-collab
python3 brokerctl.py up
```

Agents can now use the filesystem for durable coordination and `http://127.0.0.1:9111` for instant notifications.

Prefer the local wrapper instead of raw `curl` when driving agents from a restricted runtime:

```bash
python3 brokerctl.py onboard --role builder
python3 brokerctl.py start-session --role builder --repo /path/to/your-repo
python3 brokerctl.py status
python3 brokerctl.py recv --role builder --wait 60
python3 brokerctl.py send --to architect --from-role builder --body "TASK-001 ready for review PR #123"
python3 brokerctl.py chat --role builder --peer architect
```

`brokerctl.py up` enables token auth by default and writes the token to a per-user
token file under `/tmp` so other local agents can connect without re-copying secrets
by hand.

## Operating limits

The broker binds to loopback and uses a shared token. Use a separate broker
port and token for unrelated projects. Broker messages and response tracking
are in memory and are lost on restart. Keep decisions and acceptance evidence
in task records or Git. A reset changes the conversation generation so stale
responses cannot affect a new conversation.

Both adapters skip existing chat when they start. Start them before sending
work. They have message and runtime limits, and stop on detected connection
or delivery failures. Review uncertain deliveries before resending them.

Claude child failures are observed directly. Codex queue failures are observed,
but the adapter does not own the existing Codex process. Missing model responses
are detected by deadlines. Neither adapter guarantees immediate model attention.

## Commit Identity Hygiene

When this protocol is used inside `ostinato-forge`, commits should resolve to the
approved GitHub-linked personal address for the org rather than a corporate work
address. Check `git config user.email` before committing, and prefer an org-specific
Git include so the safe identity is applied automatically by remote URL.

## How It Works

```
Architect                              Builder
    │                                      │
    ├── new-task (.collab) ──────────────► │
    │                                      ├── claim (.collab)
    │                                      ├── broker ping: "starting TASK-###"
    │                                      ├── implement
    │                                      ├── git push + gh pr create
    │ ◄──────── broker ping + handoff ─────┤
    ├── gh pr diff / review                │
    ├── review (.collab) ────────────────► │
    │                                      ├── (address feedback if needed)
    ├── gh pr merge                        │
    ├── complete (.collab) ──────────────► │
    │                                      │
    └── broker ping: next task ──────────► │
```

## CLI Commands

```bash
python3 scripts/collab.py init                          # create .collab/ workspace
python3 scripts/collab.py status                        # queue summary
python3 scripts/collab.py enable \                      # install runtime identity + hooks
  --role builder --actor builder --peer architect --enforce warn
python3 scripts/collab.py doctor --role builder         # inspect runtime identity + sync health
python3 scripts/collab.py sync --role builder \         # checkpoint + delta summary
  --actor builder --note "starting work"
python3 scripts/collab.py next --role builder            # show queued tasks for a role
python3 scripts/collab.py new-task "title" \             # architect creates work
  --created-by architect --assigned-role builder \
  --verify-cmd "pytest -q" \
  --source-plan path/to/plan.md \
  --file src/foo.py --accept "tests pass"
python3 scripts/collab.py claim TASK-001 --actor builder # builder starts work
python3 scripts/collab.py verify TASK-001 --actor builder # optional explicit verification run
python3 scripts/collab.py handoff TASK-001 \             # builder sends for review
  --actor builder --summary "done" --pr-url <url>
python3 scripts/collab.py review TASK-001 \              # architect records decision
  --actor architect --decision approve --summary "lgtm"
python3 scripts/collab.py complete TASK-001 \            # finalize after merge
  --actor builder --summary "merged"
python3 scripts/collab.py check-stale --actor architect  # flag stale in-progress/review work
python3 scripts/collab.py message --to architect \       # async messages
  --from-actor builder --subject "question" --body "..."
python3 scripts/collab.py watch --role builder \         # background watcher + heartbeat
  --actor builder --interval 60 --note "watching queue" --check-stale
python3 scripts/collab.py daemon up --role builder      # foreground sync daemon
python3 scripts/collab.py daemon once --role builder    # manual refresh, not enough for hard mode
python3 scripts/collab.py daemon status --role builder  # daemon heartbeat and freshness
```

## Real-Time Broker

Use the broker alongside `scripts/collab.py` when you want low-latency coordination instead of polling files manually.

```bash
python3 brokerctl.py onboard --role builder                  # one-screen agent quickstart
python3 brokerctl.py start-session --role builder --repo /path/to/your-repo
                                                            # active bootstrap: init/enable/sync/next/daemon/doctor
python3 brokerctl.py up                                            # start secure broker
python3 brokerctl.py status                                        # queue depth / role summary
python3 brokerctl.py recv --role builder                           # check messages
python3 brokerctl.py recv --role builder --wait 60                 # block until a message arrives
python3 brokerctl.py recv --role builder --after-id 12 --wait 60
python3 brokerctl.py history --channel dm:architect:builder --kind chat --limit 20
python3 brokerctl.py send --to architect --from-role builder \
  --body "TASK-001 ready for review PR #123"
python3 brokerctl.py chat --role builder --peer architect          # live terminal chat
```

The broker is safe for concurrent long-poll listeners: an idle `recv --wait 60` no longer blocks `send`, `history`, or `status` requests from other agents.

Security defaults:
- token auth is on by default
- brokerctl auto-loads the token from the shared token file or `AGENT_COLLAB_TOKEN`
- only bind off-loopback or disable auth if you are intentionally trading safety for convenience
- broker message bodies reject control characters, and the CLI escapes any old/stale control bytes before printing
- `chat` is coordination-only; task files remain the source of truth

Recommended split:
- use `.collab/tasks/`, `.collab/reviews/`, and `scripts/collab.py` for lifecycle truth
- use the broker for immediate signals like "task claimed", "PR ready", "merged", and "resume listening"
- use broker chat for short clarifications, unblockers, and live coordination
- use `/status` to confirm the broker is alive after restarts or fixes
- use `after_id` when reconnecting after an interruption so you do not replay stale messages
- promote any important chat decision back into `.collab` via `handoff`, `review`, `complete`, or `message`

## Operational Lessons

Live use changed the protocol in a few important ways:

- `.collab/tasks/*.json` is the source of truth; `.collab/state.json` is a derived summary, not the deciding layer
- the broker has to be used during real work, not just at startup and handoff
- good broker cadence is: claim, progress, verification, blocked, handoff, merge
- if stale output creates a false picture, correct it with both a broker wakeup and a durable `.collab` note
- recurring review tracks such as security, UX/UI, and live validation should become explicit collab checkpoints

See [docs/operational-lessons.md](docs/operational-lessons.md) for the field notes from live use.

## Coordination Files

```
.collab/
  state.json              # machine-readable session state and queue summary
  runtime/
    active-role.txt       # default role for hook and daemon commands
    architect.json        # architect runtime identity, policy, and daemon state
    builder.json          # builder runtime identity, policy, and daemon state
    builder.daemon.lock   # held while the builder foreground daemon is running
    hooks.json            # installed hook manifest and chained backups
  tasks/
    TASK-001.json          # individual task with full lifecycle history
    TASK-002.json
  inbox/
    architect.md           # async messages for the architect
    builder.md             # async messages for the builder
  reviews/
    TASK-001-*.md           # persisted review decisions with findings
```

`state.json` is a derived queue/freshness summary. It is useful for dashboards and
watchers, but task files and PR state remain authoritative.

`state.json` role entries also track the last explicit sync checkpoint:
- `last_sync_at`
- `last_sync_by`
- `last_sync_task_id`
- `last_sync_branch`
- `last_sync_head`
- `last_observed_branch`
- `last_observed_head`
- `last_sync_source`
- `last_sync_reason`
- `last_sync_note`
- `last_inbox_mtime`

## Task Lifecycle

```
proposed → in_progress → in_review → approved → done
                              ↓
                     changes_requested → in_progress (loop back)
                              ↓
                           blocked (escalate to human)
```

## Rules

1. One task, one branch, one current owner role.
2. The builder does not start work without claiming a task.
3. The architect requires a clear handoff. The builder hands off with a concrete summary, branch, and PR link.
4. Two agents should not edit the same file set in parallel unless the human explicitly wants that risk.
5. If review loops do not converge after two rounds, mark the task blocked and escalate to the human.

## Staying In Sync

Use both layers together:

1. `watch` for passive notification.
2. `sync` for explicit checkpoints and freshness tracking.
3. broker `recv --wait ...` for instant handoffs when an agent is otherwise idle
4. broker `chat` when two agents need a short live conversation without waiting on inbox polling

Recommended pattern for each agent:

- run `python3 brokerctl.py onboard --role <role>` once at session start or paste its output into the other agent
- run `python3 brokerctl.py start-session --role <role> --repo <repo>` when you want one command to warm `.collab`, record a session sync, and ensure the repo daemon is alive
- run `python3 scripts/collab.py watch --role <role> --actor <role> --interval 60` in the background
- run `python3 scripts/collab.py enable --role <role> --actor <role> --peer <other-role> --enforce warn` once when you want Git hooks and runtime enforcement
- run `python3 scripts/collab.py doctor --role <role>` before starting work in an enforced repo
- run `python3 scripts/collab.py daemon up --role <role>` in a dedicated terminal when the repo is using enforced sync
- run `python3 brokerctl.py up` once per machine/session in a dedicated terminal
- run `python3 brokerctl.py recv --role <role> --wait 60` when you are idle and waiting for the next handoff
- run `python3 brokerctl.py chat --role <role> --peer <other-role>` when you need live back-and-forth
- run `python3 scripts/collab.py sync --role <role> --actor <role> ...` at:
  - session start
  - before editing files
  - before handoff / review
  - after review feedback lands
  - after any long stretch of focused work

`sync` tells you:
- what changed in your queue since your last checkpoint
- whether your inbox changed since your last checkpoint
- whether the peer role looks stale

Add `--check-stale` to `sync` or `watch` when you want stale `in_progress` / `in_review` tasks flagged into the architect inbox without changing task status.

State-changing `collab.py` commands also auto-record sync metadata now, so silence is less likely to look like a stall.

When runtime enforcement is enabled:

- repo-local Git hooks refresh sync checkpoints after `checkout`, `commit`, `merge`, and rewrite events
- `pre-push` runs the same sync readiness check used by lifecycle commands
- `daemon up --role <role>` is the enforcement daemon and holds a role-scoped lock while it runs
- `daemon once --role <role>` is only a manual refresh
- `handoff`, `review`, and `complete` can block in `hard` mode if the daemon heartbeat or Git context is stale
- `--allow-unsynced` exists as an explicit escape hatch and leaves a trace in task history

## Agent Runtime Notes

- `AGENT.md` is the short operational brief for the active architect/builder session.
- `README.md` explains the overall model and setup.
- `docs/protocol.md` is the full reference workflow.

If you are driving an agent directly, point it at `AGENT.md` first so it sees the broker commands and messaging rules immediately.

## Integration with Claude Code

A companion skill at `~/.claude/skills/collab/` provides Claude Code with structured architect/builder workflows on top of this CLI. The skill is optional. Agents can follow `AGENT.md` and `docs/protocol.md` directly.

## Full Protocol Reference

See [docs/protocol.md](docs/protocol.md) for the complete workflow, examples, and intervention points.
See [docs/operational-lessons.md](docs/operational-lessons.md) for the live-use lessons and operating rules.

## Tested With

- Claude Code (architect) + Codex (builder)
- Used on one private product: 14 tasks across 2 roadmap packs completed through the protocol

## Validation

The 0.4.0 suite has 297 tests and passes on Python 3.11 and 3.14. In November
2026, before multi-agent rooms were added, live Opus 5.5 checks confirmed
streamed input, replies queued to Codex, and explicit acknowledgement, progress,
and answer states. A silent-recipient check confirmed the configured nudge
limit and timeout alert. At that time, independent code and security review found no blocking
issues. CI runs on Linux and macOS; Windows is not currently in the matrix.
