# Multi-Agent Rooms, 3-Role Tasks, and Blind-Then-Critique Roundtables

`agent-collab` supports two complementary multi-model workflows across distinct model
families (for example **Gemini / Antigravity**, **Codex**, and **Claude**):

1. **Structured Blind-Then-Critique Roundtable (`roundtable.py`)** — best *before*
   committing to a product, contest, name, or architecture, because Round 1 keeps each
   model blind to the others (preventing anchoring bias and groupthink), and Round 2
   forces direct cross-examination.
2. **Live Multi-Agent Room (`broker.py` + `brokerctl.py room` + `--peers` + `filebridge.py`)** —
   best for live multi-model collaboration and build/review loops, plus 3-role `.collab/`
   task tracking (`architect`, `builder`, `reviewer`).

---

## Option A: Blind-Then-Critique Roundtable (`roundtable.py`)

Initialize a roundtable directory (replace model names with the exact model IDs enabled
on your accounts):

```bash
python3 roundtable.py init \
  --dir /home/eparenti/agents/roundtables/contest-pick \
  --topic "Pick our Q1 2027 contest, product wedge, and name" \
  --brief /path/to/brief.md \
  --agents "gemini:external,codex:codex:YOUR_CODEX_MODEL,claude:claude:YOUR_CLAUDE_MODEL"
```

### Round 1 (Blind independent takes)

* Run Codex and Claude inside `oss-env`:

```bash
python3 roundtable.py run --dir /home/eparenti/agents/roundtables/contest-pick --round 1
```

* Meanwhile, the external participant (e.g., Antigravity / Gemini) reads its Round 1
  prompt and writes `round-1/gemini.md` (without looking at `round-1/codex.md` or
  `round-1/claude.md`!):

```bash
python3 roundtable.py prompt --dir /home/eparenti/agents/roundtables/contest-pick --agent gemini --round 1
python3 roundtable.py submit --dir /home/eparenti/agents/roundtables/contest-pick --agent gemini --round 1 --file my-take.md
```

### Round 2 (Cross-examination) & Synthesis

Once all three Round 1 files exist:

```bash
python3 roundtable.py run --dir /home/eparenti/agents/roundtables/contest-pick --round 2
# (External participant submits round-2/gemini.md too)
python3 roundtable.py synthesize --dir /home/eparenti/agents/roundtables/contest-pick
```

Read `synthesis.md` for all takes and cross-examinations side by side.

---

## Option B: Live Multi-Agent Room (Codex + Claude + Gemini + Operator)

Inside `oss-env`, run each component in its own terminal (or tmux pane):

1. **Start the authenticated broker:**
   ```bash
   python3 brokerctl.py up
   ```

2. **Connect Claude (persistent session) OR an existing Claude Code Monitor (`collab_watch.py`):**
   ```bash
   python3 agentchat.py claude \
     --role claude --peers operator,gemini,codex \
     --channel room:contest --reply-to all \
     --repo /home/eparenti/agents --model YOUR_CLAUDE_MODEL
   ```
   *(Or for an existing interactive Claude session via Monitor: `collab_watch.py run --role claude --peers operator,gemini,codex --channel room:contest ...`)*

3. **Connect an existing Codex thread:**
   ```bash
   python3 codexbridge.py \
     --thread YOUR_CODEX_THREAD_ID --repo /home/eparenti/agents \
     --role codex --peers operator,gemini,claude \
     --channel room:contest \
     --resume-on-request --resume-on-response --resume-on-alert --nudge-resume
   ```

4. **Bridge a host / sandboxed Antigravity (Gemini) session via shared disk (no localhost bypass required):**
   ```bash
   python3 filebridge.py run \
     --role gemini --peers operator,codex,claude \
     --channel room:contest \
     --dir /home/eparenti/agents/.collab-rooms/contest
   ```
   The host/sandboxed agent reads `transcript.md` / `inbox.jsonl` and posts replies cleanly with:
   ```bash
   python3 filebridge.py send --dir /home/eparenti/opensource/.collab-rooms/contest --body "Here is my take..."
   ```

5. **Join live as Operator:**
   ```bash
   python3 brokerctl.py room \
     --role operator --channel room:contest --peers gemini,codex,claude
   ```
   * Type a plain line to broadcast to all three models.
   * Prefix with `@codex ...` or `@codex,@claude ...` to target specific participant(s).
   * Type `/peers`, `/responses`, or `/quit`.

---

## 3-Role `.collab/` Task Lifecycle (`collab.py`)

`collab.py` now supports three first-class roles: `architect`, `builder`, and `reviewer`.

```bash
python3 scripts/collab.py init
python3 scripts/collab.py new-task "Build feature X" --created-by architect --assigned-role builder ...
python3 scripts/collab.py claim TASK-001 --actor codex-builder
python3 scripts/collab.py handoff TASK-001 --actor codex-builder --to-role reviewer --summary "Ready for adversarial review"
python3 scripts/collab.py review TASK-001 --actor reviewer --decision approve --summary "Counterexamples verified"
```
