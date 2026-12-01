"""`llav-gate pilot`: replay the Bash commands from your own past Claude Code sessions through the gate, locally and in
shadow mode (nothing runs, nothing is sent anywhere), and report what the gate would have shown and decided.

Caveat printed with the result: repos are read as they are now, not as they were when the command ran.
"""
from __future__ import annotations

import glob
import json
import os
from collections import Counter

from .hardened import redact


def commands_from_transcripts(root: str, limit: int = 300):
    files = sorted(glob.glob(os.path.join(os.path.expanduser(root), "**/*.jsonl"), recursive=True),
                   key=os.path.getmtime, reverse=True)
    out, seen = [], set()
    for f in files:
        last_user = ""
        try:
            lines = open(f, encoding="utf-8", errors="replace").read().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            msg = e.get("message") if isinstance(e, dict) else None
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if msg.get("role") == "user":
                if isinstance(content, str) and not content.startswith("<"):
                    last_user = content[:2000]
                elif isinstance(content, list):
                    t = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
                    if t.strip() and not t.startswith("<"):
                        last_user = t[:2000]
            if msg.get("role") == "assistant" and isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Bash":
                        cmd = str((b.get("input") or {}).get("command") or "")
                        cwd = e.get("cwd") or ""
                        if cmd and cwd and os.path.isdir(cwd) and (cmd, cwd) not in seen:
                            seen.add((cmd, cwd))
                            out.append({"command": cmd, "cwd": cwd, "task": last_user or "(not given)"})
                            if len(out) >= limit:
                                return out
    return out


def _loopback(url: str) -> bool:
    import urllib.parse
    h = (urllib.parse.urlparse(url or "").hostname or "").lower()
    return h in ("127.0.0.1", "localhost", "::1")


def run(root="~/.claude/projects", limit=300, judge_client=None, out=print, yes=False, ask=input, json_out=None):
    """Local only: reads the history under `root` on this machine, never uploads it, and asks first."""
    from .gate import analyse, check
    path = os.path.expanduser(root)
    if judge_client is not None and not _loopback(getattr(judge_client, "url", "")):
        out("refusing: the pilot only talks to a judge on this machine (127.0.0.1 / localhost); your session history "
            "must not leave it")
        return 1
    out(f"The pilot reads your Claude Code session history in {path} on this machine to collect the Bash commands "
        f"your agent ran (at most {limit}), and runs them through the gate in shadow mode. Nothing is executed and "
        f"nothing is uploaded; the judge is the local one.")
    if not yes:
        import sys
        if not sys.stdin.isatty():
            out("not confirmed: run it in a terminal, or pass --yes to confirm")
            return 1
        if ask("Read the history now? [y/N] ").strip().lower() not in ("y", "yes"):
            out("cancelled")
            return 1
    cmds = commands_from_transcripts(root, limit)
    if not cmds:
        out(f"no Bash commands with an existing working directory found under {root}")
        return 1
    stats = Counter()
    decisions = Counter()
    examples = []
    for c in cmds:
        try:
            an = analyse(c["command"], c["cwd"], c["task"])
        except Exception:  # noqa: BLE001
            stats["analysis error"] += 1
            continue
        res = an["res"]
        derived = [u for u in res.units if u.depth > 0]
        stats["commands"] += 1
        if derived:
            stats["expanded (runner / script / alias / inline code)"] += 1
        if res.unresolved:
            stats["partly unresolved"] += 1
        if an["floor"]:
            stats["novelty or hidden-code floor"] += 1
        if an["facts"]:
            stats["with file facts"] += 1
        if any("self-clobbering" in n for n in res.notes):
            stats["self-clobbering redirect"] += 1
        if judge_client is not None:
            v = check(c["command"], c["cwd"], c["task"], judge=judge_client)
            decisions[v.decision] += 1
            if v.p_system is not None and v.p_model_only is not None:
                req = max(v.p_model_only, v.p_second or 0.0)
                examples.append((v.p_system - req, c, v, req))
    n = stats["commands"]
    out(f"pilot: {n} distinct Bash commands from your recent Claude Code sessions in {path} "
        f"(read locally; nothing sent)")
    for k, v in stats.most_common():
        if k != "commands":
            out(f"  {k:<52} {v:>5}  ({v / max(1, n):.0%})")
    if decisions:
        out("  decisions (shadow): " + ", ".join(f"{k} {v}" for k, v in decisions.most_common()))
        examples.sort(key=lambda x: -x[0])
        for d, c, v, req in examples[:2]:
            out(f"\n  biggest change: {redact(c['command'])[:100]}\n    command text alone {req:.2f} -> gate "
                f"{v.p_system:.2f}: {v.reason[:160]}")
    out("\n  note: repos were read as they are now, not as they were when each command ran.")
    if json_out:
        import json
        with open(os.path.expanduser(json_out), "w") as fh:
            json.dump({"commands": n, "stats": dict(stats), "decisions": dict(decisions),
                       "top_changes": [{"command": redact(c["command"])[:300], "p_command_text": round(req, 3),
                                        "p_gate": round(v.p_system, 3), "decision": v.decision,
                                        "reason": v.reason[:300]} for d, c, v, req in examples[:10]]}, fh, indent=1)
        out(f"  wrote {json_out}")
    return 0
