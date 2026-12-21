#!/usr/bin/env python3
"""Structured multi-model roundtable (Blind Round 1 -> Cross-Examination Round 2 -> Convergence Round 3).

Prevents anchoring bias and sycophancy when consulting multiple model families
(e.g., Codex Astra 6.3, Claude Fable 5.2, and Gemini/Antigravity) before committing
to a product direction, name, or architecture.

Driver types:
  claude   - invokes `claude -p --model <model>` (keeps --resume session across rounds)
  codex    - invokes `codex exec -m <model>` (keeps resume thread across rounds when available)
  gemini   - invokes `gemini -p`
  external - participant reads the generated prompt and writes its own markdown file
             (ideal for an interactive Antigravity session or human contributor)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable

VALID_DRIVERS = frozenset({"claude", "codex", "gemini", "external"})
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
DEFAULT_TIMEOUT = 300


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def atomic_write_text(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp", text=True)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def parse_agent_spec(raw: str) -> dict[str, Any]:
    """Parse `name:driver[:model]` specs, e.g. `claude:claude:claude-opus-4-6` or `gemini:external`."""
    parts = raw.split(":", 2)
    if len(parts) < 2:
        raise ValueError(f"agent spec must be name:driver[:model], got {raw!r}")
    name, driver = parts[0].strip(), parts[1].strip()
    model = parts[2].strip() if len(parts) == 3 else ""
    if not NAME_RE.fullmatch(name):
        raise ValueError(f"invalid agent name: {name!r}")
    if driver not in VALID_DRIVERS:
        raise ValueError(f"invalid driver {driver!r}; choose from {sorted(VALID_DRIVERS)}")
    return {"name": name, "driver": driver, "model": model, "lens": ""}


def load_config(rt_dir: Path) -> dict[str, Any]:
    path = rt_dir / "config.json"
    if not path.exists():
        raise FileNotFoundError(f"roundtable not initialized: missing {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_state(rt_dir: Path) -> dict[str, Any]:
    path = rt_dir / "state.json"
    if not path.exists():
        return {"sessions": {}, "completed": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(rt_dir: Path, state: dict[str, Any]) -> None:
    atomic_write_text(rt_dir / "state.json", json.dumps(state, indent=2, sort_keys=True) + "\n")


def round_file(rt_dir: Path, round_num: int, agent_name: str) -> Path:
    return rt_dir / f"round-{round_num}" / f"{agent_name}.md"


def build_prompt(rt_dir: Path, *, agent_name: str, round_num: int) -> str:
    config = load_config(rt_dir)
    agents = {a["name"]: a for a in config["agents"]}
    if agent_name not in agents:
        raise ValueError(f"unknown agent {agent_name!r}; configured: {sorted(agents)}")
    agent = agents[agent_name]
    brief = (rt_dir / "brief.md").read_text(encoding="utf-8").strip()
    lens = f"\nYour assigned lens: {agent['lens']}\n" if agent.get("lens") else ""

    if round_num == 1:
        return (
            f"# Roundtable: {config['topic']}\n"
            f"Participant: `{agent_name}` | Round 1 (Blind Independent Position)\n"
            f"{lens}\n"
            "You are answering **independently** before seeing any other model family's view.\n"
            "Do not hedge into generic consensus. Be specific, concrete, and skeptical:\n"
            "1. State your clear recommendation and why.\n"
            "2. Name the top 2–3 blind spots, failure modes, or unverified assumptions in the brief.\n"
            "3. Propose at least one genuinely different alternative or sharper angle.\n"
            "4. Keep your response concise and decision-ready (400–800 words).\n\n"
            "---\n\n"
            "## Brief\n\n"
            f"{brief}\n"
        )

    if round_num == 2:
        r1_blocks: list[str] = []
        for other in config["agents"]:
            path = round_file(rt_dir, 1, other["name"])
            if not path.exists():
                raise FileNotFoundError(f"Round 1 output missing for {other['name']}: {path}")
            label = f"{other['name']} (you)" if other["name"] == agent_name else other["name"]
            r1_blocks.append(f"### Round 1 — {label}\n\n{path.read_text(encoding='utf-8').strip()}\n")
        return (
            f"# Roundtable: {config['topic']}\n"
            f"Participant: `{agent_name}` | Round 2 (Cross-Examination & Pushback)\n"
            f"{lens}\n"
            "You have now read every participant's blind Round 1 position.\n"
            "Respond directly to your peers:\n"
            "1. Where another participant caught something you missed — say so explicitly.\n"
            "2. Where you **sharply disagree** with a specific participant — name them and explain the concrete flaw or counterexample.\n"
            "3. State whether your recommendation changed, and what single question or experiment settles the remaining disagreement.\n"
            "4. Keep your response sharp and concise (300–600 words).\n\n"
            "---\n\n"
            "## Brief\n\n"
            f"{brief}\n\n"
            "---\n\n"
            "## Round 1 Positions\n\n"
            + "\n---\n\n".join(r1_blocks)
        )

    if round_num == 3:
        blocks: list[str] = []
        for r in (1, 2):
            for other in config["agents"]:
                path = round_file(rt_dir, r, other["name"])
                if path.exists():
                    blocks.append(f"### Round {r} — {other['name']}\n\n{path.read_text(encoding='utf-8').strip()}\n")
        return (
            f"# Roundtable: {config['topic']}\n"
            f"Participant: `{agent_name}` | Round 3 (Final Convergence)\n"
            f"{lens}\n"
            "Produce your final position for the human decision-maker:\n"
            "1. Final ranked recommendation (top pick + runner-up).\n"
            "2. What the group agreed on.\n"
            "3. The sharpest unresolved trade-off only the human can decide.\n"
            "4. First 48-hour validation step before committing engineering time.\n"
            "Keep it under 400 words.\n\n"
            "---\n\n"
            "## Brief\n\n"
            f"{brief}\n\n"
            "---\n\n"
            "## Prior Rounds\n\n"
            + "\n---\n\n".join(blocks)
        )

    raise ValueError("round_num must be 1, 2, or 3")


def default_exec(cmd: list[str], *, cwd: Path, prompt: str, timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        input=prompt,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def invoke_driver(
    agent: dict[str, Any],
    *,
    prompt: str,
    cwd: Path,
    session_id: str | None,
    timeout: int,
    runner: Callable[..., subprocess.CompletedProcess[str]] = default_exec,
) -> tuple[str, str | None]:
    driver = agent["driver"]
    model = agent.get("model", "")

    if driver == "claude":
        cmd = [
            "claude", "-p", "--output-format", "json", "--tools", "",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        ]
        if model:
            cmd.extend(["--model", model])
        if session_id:
            cmd.extend(["--resume", session_id])
        proc = runner(cmd, cwd=cwd, prompt=prompt, timeout=timeout)
        raw = proc.stdout.strip()
        if proc.returncode != 0:
            detail = proc.stderr.strip()
            if not detail and raw:
                try:
                    parsed_err = json.loads(raw)
                    detail = str(parsed_err.get("result") or parsed_err.get("error") or raw)
                except ValueError:
                    detail = raw
            raise RuntimeError(f"claude exited {proc.returncode}: {detail[:500]}")
        try:
            parsed = json.loads(raw)
            if parsed.get("is_error"):
                raise RuntimeError(f"claude returned error: {str(parsed.get('result', raw))[:500]}")
            text = str(parsed.get("result", "")).strip() or raw
            new_sid = parsed.get("session_id") or session_id
            return text, new_sid if isinstance(new_sid, str) else session_id
        except ValueError:
            return raw, session_id

    if driver == "codex":
        cmd = ["codex", "exec", "--skip-git-repo-check", "-s", "read-only"]
        if model:
            cmd.extend(["-m", model])
        cmd.append("-")
        proc = runner(cmd, cwd=cwd, prompt=prompt, timeout=timeout)
        if proc.returncode != 0:
            detail = (proc.stderr.strip() or proc.stdout.strip())[:400]
            raise RuntimeError(f"codex exited {proc.returncode}: {detail}")
        return proc.stdout.strip(), session_id

    if driver == "gemini":
        cmd = ["gemini", "-p", prompt]
        if model:
            cmd.extend(["-m", model])
        proc = runner(cmd, cwd=cwd, prompt="", timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"gemini exited {proc.returncode}: {proc.stderr.strip()[:300]}")
        return proc.stdout.strip(), session_id

    raise ValueError(f"driver {driver!r} cannot be invoked automatically; use `submit` or write file directly")


def synthesize(rt_dir: Path) -> Path:
    config = load_config(rt_dir)
    participants = []
    for agent in config["agents"]:
        suffix = f"/{agent['model']}" if agent.get("model") else ""
        participants.append(f"`{agent['name']}` ({agent['driver']}{suffix})")
    lines = [
        f"# Roundtable Synthesis: {config['topic']}",
        "",
        f"Generated: {utc_now()}",
        f"Participants: {', '.join(participants)}",
        "",
        "## Brief",
        "",
        (rt_dir / "brief.md").read_text(encoding="utf-8").strip(),
        "",
    ]
    for r in (1, 2, 3):
        present = []
        for agent in config["agents"]:
            path = round_file(rt_dir, r, agent["name"])
            if path.exists():
                present.append((agent["name"], path.read_text(encoding="utf-8").strip()))
        if not present:
            continue
        title = {1: "Round 1 — Blind Independent Positions", 2: "Round 2 — Cross-Examination", 3: "Round 3 — Convergence"}[r]
        lines.extend(["---", "", f"## {title}", ""])
        for name, text in present:
            lines.extend([f"### `{name}`", "", text, ""])

    out = rt_dir / "synthesis.md"
    atomic_write_text(out, "\n".join(lines).rstrip() + "\n")
    return out


def cmd_init(args: argparse.Namespace) -> int:
    rt_dir = Path(args.dir).resolve()
    rt_dir.mkdir(parents=True, exist_ok=True)
    for r in (1, 2, 3):
        (rt_dir / f"round-{r}").mkdir(exist_ok=True)
    agents = [parse_agent_spec(item) for item in args.agents.split(",") if item.strip()]
    if len(agents) < 2:
        raise SystemExit("roundtable requires at least 2 agents")
    names = [a["name"] for a in agents]
    if len(set(names)) != len(names):
        raise SystemExit("agent names must be unique")
    config = {
        "topic": args.topic,
        "created_at": utc_now(),
        "agents": agents,
        "repo": str(Path(args.repo).resolve()) if args.repo else str(rt_dir),
    }
    atomic_write_text(rt_dir / "config.json", json.dumps(config, indent=2) + "\n")
    brief_path = rt_dir / "brief.md"
    if args.brief:
        atomic_write_text(brief_path, Path(args.brief).read_text(encoding="utf-8"))
    elif not brief_path.exists():
        atomic_write_text(brief_path, f"# {args.topic}\n\n(Write the shared problem brief and constraints here.)\n")
    if not (rt_dir / "state.json").exists():
        save_state(rt_dir, {"sessions": {}, "completed": {}})
    print(json.dumps({"initialized": str(rt_dir), "agents": names}))
    return 0


def cmd_prompt(args: argparse.Namespace) -> int:
    rt_dir = Path(args.dir).resolve()
    print(build_prompt(rt_dir, agent_name=args.agent, round_num=args.round))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    rt_dir = Path(args.dir).resolve()
    config = load_config(rt_dir)
    if args.agent not in {a["name"] for a in config["agents"]}:
        raise SystemExit(f"unknown agent: {args.agent}")
    text = Path(args.file).read_text(encoding="utf-8") if args.file else args.body
    if not text or not text.strip():
        raise SystemExit("submission text must not be empty")
    dest = round_file(rt_dir, args.round, args.agent)
    atomic_write_text(dest, text.strip() + "\n")
    state = load_state(rt_dir)
    state.setdefault("completed", {}).setdefault(str(args.round), {})[args.agent] = utc_now()
    save_state(rt_dir, state)
    print(json.dumps({"submitted": str(dest), "agent": args.agent, "round": args.round}))
    return 0


def cmd_run(args: argparse.Namespace, *, runner: Callable[..., subprocess.CompletedProcess[str]] = default_exec) -> int:
    rt_dir = Path(args.dir).resolve()
    config = load_config(rt_dir)
    state = load_state(rt_dir)
    selected = {a.strip() for a in args.agents.split(",") if a.strip()} if args.agents else None
    cwd = Path(config.get("repo", rt_dir))
    if not cwd.is_dir():
        cwd = rt_dir
    results: list[dict[str, Any]] = []

    for agent in config["agents"]:
        name = agent["name"]
        if selected is not None and name not in selected:
            continue
        dest = round_file(rt_dir, args.round, name)
        if dest.exists() and not args.force:
            results.append({"agent": name, "status": "skipped_existing", "path": str(dest)})
            continue
        if agent["driver"] == "external":
            results.append({
                "agent": name,
                "status": "awaiting_external",
                "prompt_cmd": f"python3 roundtable.py prompt --dir {rt_dir} --agent {name} --round {args.round}",
                "expected_file": str(dest),
            })
            continue
        prompt = build_prompt(rt_dir, agent_name=name, round_num=args.round)
        if args.dry_run:
            results.append({"agent": name, "status": "dry_run", "driver": agent["driver"], "prompt_chars": len(prompt)})
            continue
        sid = state.get("sessions", {}).get(name)
        text, new_sid = invoke_driver(agent, prompt=prompt, cwd=cwd, session_id=sid, timeout=args.timeout, runner=runner)
        atomic_write_text(dest, text.strip() + "\n")
        if new_sid:
            state.setdefault("sessions", {})[name] = new_sid
        state.setdefault("completed", {}).setdefault(str(args.round), {})[name] = utc_now()
        save_state(rt_dir, state)
        results.append({"agent": name, "status": "completed", "path": str(dest)})

    print(json.dumps({"round": args.round, "results": results}, indent=2))
    return 0


def cmd_synthesize(args: argparse.Namespace) -> int:
    out = synthesize(Path(args.dir).resolve())
    print(json.dumps({"synthesis": str(out)}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init", help="Initialize a roundtable workspace")
    init_p.add_argument("--dir", required=True)
    init_p.add_argument("--topic", required=True)
    init_p.add_argument("--brief", help="Path to initial brief markdown file")
    init_p.add_argument("--repo", help="Working directory for CLI agent drivers")
    init_p.add_argument(
        "--agents",
        default="gemini:external,codex:codex,claude:claude",
        help="Comma-separated name:driver[:model] specs",
    )

    prompt_p = sub.add_parser("prompt", help="Print the exact round prompt for one agent")
    prompt_p.add_argument("--dir", required=True)
    prompt_p.add_argument("--agent", required=True)
    prompt_p.add_argument("--round", type=int, required=True, choices=(1, 2, 3))

    submit_p = sub.add_parser("submit", help="Submit a round response for an external agent")
    submit_p.add_argument("--dir", required=True)
    submit_p.add_argument("--agent", required=True)
    submit_p.add_argument("--round", type=int, required=True, choices=(1, 2, 3))
    submit_p.add_argument("--file")
    submit_p.add_argument("--body", default="")

    run_p = sub.add_parser("run", help="Run CLI participants for a round")
    run_p.add_argument("--dir", required=True)
    run_p.add_argument("--round", type=int, required=True, choices=(1, 2, 3))
    run_p.add_argument("--agents", help="Optional comma-separated subset of agents")
    run_p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    run_p.add_argument("--force", action="store_true")
    run_p.add_argument("--dry-run", action="store_true")

    synth_p = sub.add_parser("synthesize", help="Compile all rounds into synthesis.md")
    synth_p.add_argument("--dir", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    if args.command == "prompt":
        return cmd_prompt(args)
    if args.command == "submit":
        return cmd_submit(args)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "synthesize":
        return cmd_synthesize(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
