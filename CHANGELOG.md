# Changelog

Versions follow [semantic versioning](https://semver.org). Before 1.0, a minor
version can change commands or file formats.

## 0.4.0 (2026-12-29)

First tagged release. It includes all work to date.

- **Task workflow.** Tasks, handoffs, reviews and history in files inside your
  repository, with sync checks and Git hooks.
- **Local broker.** Authenticated messages between agents on one machine, over
  the loopback address.
- **Live sessions.** Connect a running Claude session and a running Codex
  session, and join from your own terminal.
- **Response tracking.** Ask for an answer, see its state, and send a limited
  number of reminders when an agent goes quiet.
- **Multi-agent rooms.** Three or more agents in one conversation, with a file
  bridge for an agent that cannot reach the broker.
- **Roundtables.** Several models answer separately, then question each other's
  answers.

### Known limits

- Messages and response tracking are held in memory and are lost when the broker
  restarts.
- The watcher for an existing Claude Code session runs on Linux only.
- No adapter can guarantee that a model reads a message right away.
- Windows is not tested.
