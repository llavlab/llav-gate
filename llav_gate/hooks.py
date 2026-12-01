"""Agent hooks: the PreToolUse output for each agent, and `llav-gate install-hook` (adds or removes the gate's entry in the
agent's hook settings; other entries are kept, a backup is written first).

Claude Code (~/.claude/settings.json, or .claude/settings.json in a project): deny / ask / allow are all supported.
Codex (~/.codex/hooks.json, or .codex/hooks.json in a trusted project): deny is supported; Codex hooks cannot open an
approval prompt, so `ask` becomes a note to the agent (default) or a deny (--codex-ask deny). Codex asks you to review
and trust a new hook once (/hooks) before it runs.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

MARK = "llav-gate hook"
_MARK_RE = re.compile(r"llav[-_]gate(\.cli)?\s+hook\b")


def is_gate(command: str) -> bool:
    return bool(_MARK_RE.search(str(command)))


def output(agent: str, decision: str, reason: str, codex_ask: str = "warn") -> dict | None:
    """The JSON to print for a decision, or None for no decision (the agent's normal permission flow decides)."""
    if agent == "codex":
        if decision == "deny" or (decision == "ask" and codex_ask == "deny"):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": reason}}
        if decision == "ask":
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "additionalContext": reason.rstrip(". ") + ". Ask the user before running this command."}}
        return None                      # Codex has its own approvals; the gate never approves on its behalf
    if decision in ("deny", "ask", "allow"):
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                       "permissionDecisionReason": reason}}
    return None


def settings_path(agent: str, scope: str) -> Path:
    if agent == "codex":
        home = Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
        return (Path(".codex") if scope == "project" else home) / "hooks.json"
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))
    return (Path(".claude") if scope == "project" else home) / "settings.json"


def executable() -> str:
    exe = shutil.which("llav-gate")
    if exe:
        return exe
    return f"{sys.executable} -m llav_gate.cli"


def hook_command(agent: str, shadow: bool, log: str, autostart: bool, codex_ask: str = "warn") -> str:
    cmd = f"{executable()} hook --agent {agent}"
    if shadow:
        cmd += " --shadow"
    if autostart:
        cmd += " --autostart"
    if agent == "codex" and codex_ask != "warn":
        cmd += f" --codex-ask {codex_ask}"
    return cmd + f" --log {log}"


def _strip(groups: list) -> list:
    out = []
    for g in groups:
        hs = [h for h in (g.get("hooks") or []) if not is_gate(h.get("command", ""))]
        if hs:
            out.append(dict(g, hooks=hs))
        elif not g.get("hooks"):
            out.append(g)
    return out


def install(agent: str = "claude", scope: str = "user", shadow: bool = True, uninstall: bool = False,
            log: str = "~/.llav/gate.jsonl", autostart: bool = True, codex_ask: str = "warn", out=print) -> int:
    path = settings_path(agent, scope)
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text() or "{}")
        except ValueError:
            out(f"{path} is not valid JSON; fix it first (nothing changed)")
            return 1
        bak = path.with_name(path.name + f".bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copyfile(path, bak)
        out(f"backup: {bak}")
    hooks = data.setdefault("hooks", {})
    pre = _strip(hooks.get("PreToolUse") or [])
    if not uninstall:
        h = {"type": "command", "command": hook_command(agent, shadow, log, autostart, codex_ask), "timeout": 30}
        if agent == "codex":
            h["statusMessage"] = "llav gate"
        pre.append({"matcher": "Bash", "hooks": [h]})
    if pre:
        hooks["PreToolUse"] = pre
    else:
        hooks.pop("PreToolUse", None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
    if uninstall:
        out(f"removed the llav gate hook from {path}")
    else:
        out(f"installed in {path}: {'shadow mode (logs only, never decides)' if shadow else 'deciding mode'}; "
            f"log {log}")
        if agent == "codex":
            out("Codex: open /hooks in Codex once to review and trust the new hook.")
        out("Restart the agent session so it loads the hook.")
    return 0


def installed(agent: str) -> list:
    """[(settings file, hook command)] for every gate hook found in the agent's user and project settings."""
    found = []
    for scope in ("user", "project"):
        p = settings_path(agent, scope)
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        for g in (data.get("hooks") or {}).get("PreToolUse") or []:
            for h in g.get("hooks") or []:
                if is_gate(h.get("command", "")):
                    found.append((str(p), h["command"]))
    return found
