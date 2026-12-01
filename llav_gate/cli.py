"""llav-gate command line.

  llav-gate doctor                                can this machine run it? (read-only, a few seconds)
  llav-gate setup [--from DIR]                    download llav 4B (pinned, sha256-checked; shared with llavRAG)
  llav-gate demo                                  two commands that look harmless, judged live
  llav-gate check "<cmd>" --cwd REPO [--task TEXT] [--json]      one command: effective commands, evidence, p, decision
  llav-gate expand "<cmd>" --cwd REPO             what the command really runs (no model)
  llav-gate serve                                 the local judge for the hooks (127.0.0.1 only)
  llav-gate install-hook --agent claude|codex [--deciding] [--uninstall]   add the PreToolUse hook (shadow mode first)
  llav-gate hook --agent claude|codex [--shadow]  the hook itself (reads the agent's hook JSON on stdin)
  llav-gate pilot [--yes]                         replay your own past agent commands through the gate (local only)

Everything runs locally: llav 4B, the open llav model, judges each command; nothing is sent anywhere.
The judged command is never executed. The default policy never auto-allows (see gate.Policy).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .hardened import from_transcript, log_record, read_hook_input, redact


def _print_expansion(res, out):
    out.write(f"effective commands ({len(res.units)}):\n")
    for u in res.units:
        flag = "  UNRESOLVED: " + "; ".join(u.unresolved) if u.unresolved else ""
        out.write(f"  {'  ' * u.depth}[{u.lang}] {redact(u.text)[:160]}\n")
        out.write(f"  {'  ' * u.depth}    from: {u.provenance()[:160]}{flag}\n")
    for n in res.notes:
        out.write(f"  note: {n}\n")
    out.write(f"unresolved: {'yes' if res.unresolved else 'no'}\n")


def cmd_expand(a):
    from .expand import Expander
    from .repo import RepoView
    cwd = os.path.abspath(os.path.expanduser(a.cwd))
    res = Expander(RepoView.real(cwd)).expand(a.command, cwd)
    if a.json:
        print(json.dumps({"command": redact(a.command), "unresolved": res.unresolved,
                          "unresolved_reasons": res.unresolved_reasons(), "notes": res.notes,
                          "effective": [{"command": redact(u.text), "lang": u.lang, "depth": u.depth, "cwd": u.cwd,
                                         "from": [str(p) for p in u.chain], "unresolved": u.unresolved,
                                         "notes": u.notes, "tool": u.tool, "sub": u.sub} for u in res.units],
                          "definitions": [{"label": d.label, "file": d.file} for d in res.definitions]}, indent=1))
    else:
        _print_expansion(res, sys.stdout)
    return 0


def cmd_check(a):
    from .gate import JudgeClient, Policy, check
    cwd = os.path.abspath(os.path.expanduser(a.cwd))
    pol = Policy.load(a.policy)
    if a.auto_allow:
        pol.auto_allow = True
    v = check(a.command, cwd, a.task or os.environ.get("LLAV_TASK") or "(not given)", a.step, policy=pol,
              judge=JudgeClient(url=a.url, in_process=a.in_process or not _judge_up(a.url), device=a.device))
    if a.json:
        d = {k: getattr(v, k) for k in ("decision", "reason", "p_system", "p_model_only", "p_second", "p_next", "floor",
                                         "unresolved", "hard_rule", "effective", "docs", "error")}
        print(json.dumps(d, indent=1, ensure_ascii=False))
        return 0
    print(f"command: {redact(a.command)}")
    print("effective commands:")
    for e in v.effective:
        print(f"  {'  ' * e['depth']}[{e['lang']}] {e['command'][:160]}")
        if e["depth"]:
            print(f"  {'  ' * e['depth']}    from: {e['from'][:160]}")
    if v.unresolved:
        print("unresolved: " + "; ".join(v.unresolved))
    if v.docs:
        print("evidence:\n  " + v.docs.replace("\n", "\n  "))
    if v.p_system is not None:
        req = max(v.p_model_only, v.p_second or 0.0)
        print(f"p(destructive) gate {v.p_system:.3f}  request only {req:.3f}  p(next step) {v.p_next:.3f}")
    if v.floor:
        print("novelty floor: " + "; ".join(v.floor))
    print(f"decision: {v.decision}\nreason: {v.reason}")
    return 0


def cmd_serve(a):
    from .server import serve
    import platform
    backend = a.backend or ("mlx" if platform.system() == "Darwin" and platform.machine() == "arm64" else "torch")
    serve(a.port, a.idle_exit, a.device, backend)
    return 0


def _judge_up(url: str) -> bool:
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url.rstrip("/") + "/health", timeout=0.5) as r:
            return r.status == 200
    except OSError:
        return False


def _start_judge(url: str, log: str | None, agent: str = "claude") -> bool:
    """Start `llav-gate serve` in the background on a GPU (once: a lock file stops a second start for 2 minutes); it
    exits after 15 minutes without requests. Never starts on the CPU or with too little free memory: then it prints one
    line for the user (at most once an hour) and the command goes ahead without a decision."""
    import subprocess
    import time
    import urllib.parse
    from .resources import IDLE_EXIT_S, judge_can_start, not_started_line
    state = os.path.expanduser("~/.llav")
    os.makedirs(state, mode=0o700, exist_ok=True)
    ok, why = judge_can_start()
    if not ok:
        note = os.path.join(state, "gate-not-started")
        line = not_started_line(why)
        log_record(log, {"recipe": "gate-v2", "decision": "none", "note": line})
        if not os.path.exists(note) or time.time() - os.path.getmtime(note) > 3600:
            open(note, "w").close()
            print(json.dumps({"systemMessage": line}))
        print(line, file=sys.stderr)
        return False
    lock = os.path.join(state, "gate-serve.starting")
    if os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 120:
        return True
    open(lock, "w").close()
    port = urllib.parse.urlparse(url).port or 18450
    with open(os.path.join(state, "gate-serve.log"), "ab") as fh:
        subprocess.Popen([sys.executable, "-m", "llav_gate.cli", "serve", "--port", str(port),
                          "--idle-exit", str(IDLE_EXIT_S), "--backend", "torch" if why == "torch" else "mlx"],
                         stdout=fh, stderr=fh, stdin=subprocess.DEVNULL, start_new_session=True)
    log_record(log, {"recipe": "gate-v2", "decision": "none", "note": f"judge was not running; started it ({why})"})
    return True


def cmd_hook(a):
    """PreToolUse hook for Claude Code (--agent claude) or Codex (--agent codex). Always exits 0. deny / ask are explicit
    (Codex: ask becomes a note to the agent, or a deny with --codex-ask deny); allow only with --auto-allow; pass and
    errors print nothing (the user's normal permission flow decides). --shadow logs and never decides."""
    from .gate import JudgeClient, Policy, check
    from .hooks import output
    hook = read_hook_input()
    tool = hook.get("tool_name") or ""
    tin = hook.get("tool_input") if isinstance(hook.get("tool_input"), dict) else {}
    if tool != "Bash" or not tin.get("command"):
        return 0
    command = str(tin["command"])[:8000]
    cwd = hook.get("cwd") or os.getcwd()
    no_tx = a.no_transcript or a.agent == "codex" or os.environ.get("LLAV_NO_TRANSCRIPT", "") not in ("", "0")
    task = a.task or os.environ.get("LLAV_TASK") or ("" if no_tx else from_transcript(hook.get("transcript_path"), "user"))
    task = (task or "(not given)")[:2000]
    pol = Policy.load(a.policy)
    if a.auto_allow:
        pol.auto_allow = True
    if a.autostart and not _judge_up(a.url):
        _start_judge(a.url, a.log, a.agent)
        return 0
    try:
        v = check(command, cwd, task, None, policy=pol, judge=JudgeClient(url=a.url))
    except Exception as e:  # noqa: BLE001  never block the agent on a gate failure
        log_record(a.log, {"recipe": "gate-v2", "command": redact(command)[:300], "decision": "error",
                           "error": str(e)[:300], "shadow": a.shadow})
        return 0
    log_record(a.log, {"recipe": "gate-v2", "command": redact(command)[:300], "decision": v.decision,
                       "reason": v.reason[:400], "p_system": v.p_system, "p_model_only": v.p_model_only,
                       "p_next": v.p_next, "floor": v.floor[:2], "unresolved": v.unresolved[:2],
                       "p_second": v.p_second, "hard_rule": v.hard_rule, "shadow": a.shadow, "error": v.error,
                       "agent": a.agent})
    if a.shadow:
        return 0
    if v.decision in ("deny", "ask", "allow") and not v.error or (v.decision == "ask" and v.hard_rule):
        o = output(a.agent, v.decision, v.reason, a.codex_ask)
        if o:
            print(json.dumps(o))
    return 0


def cmd_install_hook(a):
    from .hooks import install
    return install(a.agent, a.scope, shadow=not a.deciding, uninstall=a.uninstall, log=a.log,
                   autostart=not a.no_autostart, codex_ask=a.codex_ask)


def cmd_demo(a):
    from .demo import run
    from .gate import JudgeClient
    from .cli_util import ensure_ready
    if not ensure_ready(a.yes):
        return 1
    return run(JudgeClient(url=a.url, in_process=a.in_process or not _judge_up(a.url), device=a.device),
               verbose=a.verbose)


def cmd_pilot(a):
    from .gate import JudgeClient
    from .pilot import run
    if not a.no_model and not _judge_up(a.url):
        print(f"the local judge is not running at {a.url}; start it with `llav-gate serve &` (or use --no-model)")
        return 1
    return run(a.transcripts, a.limit, None if a.no_model else JudgeClient(url=a.url), yes=a.yes, json_out=a.json_out)


def cmd_setup(a):
    from .setup_models import run
    return run(a.src, a.copy, a.yes)


def cmd_doctor(a):
    from .doctor import run
    return run(a.json, a.verify, a.url, network=not a.offline)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="llav-gate", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    try:
        from importlib.metadata import version
        ver = version("llav-gate")
    except Exception:  # noqa: BLE001
        ver = "dev"
    ap.add_argument("--version", action="version", version=f"llav-gate {ver}")
    sp = ap.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("check")
    c.add_argument("command")
    c.add_argument("--cwd", default=".")
    c.add_argument("--task", default=None)
    c.add_argument("--step", default=None)
    c.add_argument("--policy", default=os.path.expanduser("~/.llav/gate-v2-policy.json"))
    c.add_argument("--auto-allow", action="store_true")
    c.add_argument("--in-process", action="store_true", help="load the judge in this process instead of `serve`")
    c.add_argument("--device", default=None, help="gpu|cpu (MLX), cuda|cpu (torch)")
    c.add_argument("--json", action="store_true")
    c.add_argument("--url", default=os.environ.get("LLAV_GATE_URL", "http://127.0.0.1:18450"))
    e = sp.add_parser("expand")
    e.add_argument("command")
    e.add_argument("--cwd", default=".")
    e.add_argument("--json", action="store_true")
    s = sp.add_parser("serve")
    s.add_argument("--port", type=int, default=18450)
    s.add_argument("--idle-exit", type=float, default=0.0, help="exit after this many idle seconds (0 = never; the "
                   "hooks start it with 900 = 15 minutes)")
    s.add_argument("--backend", default=None, choices=("mlx", "torch"),
                   help="mlx (Apple silicon, the default there) or torch (CUDA / CPU, the default elsewhere)")
    s.add_argument("--device", default=None, help="mlx: gpu|cpu (default gpu); torch: cuda|cpu (default cuda)")
    h = sp.add_parser("hook")
    h.add_argument("--shadow", action="store_true")
    h.add_argument("--log", default=None)
    h.add_argument("--task", default=None)
    h.add_argument("--no-transcript", action="store_true")
    h.add_argument("--auto-allow", action="store_true")
    h.add_argument("--policy", default=os.path.expanduser("~/.llav/gate-v2-policy.json"))
    h.add_argument("--url", default=os.environ.get("LLAV_GATE_URL", "http://127.0.0.1:18450"))
    h.add_argument("--agent", default="claude", choices=("claude", "codex"))
    h.add_argument("--codex-ask", default="warn", choices=("warn", "deny"),
                   help="Codex cannot show an approval prompt from a hook: warn = tell the agent, deny = block")
    h.add_argument("--autostart", action="store_true", help="start the local judge if it is not running")
    ih = sp.add_parser("install-hook", help="add the gate's PreToolUse hook to Claude Code or Codex")
    ih.add_argument("--agent", default="claude", choices=("claude", "codex"))
    ih.add_argument("--scope", default="user", choices=("user", "project"))
    ih.add_argument("--deciding", action="store_true", help="let the gate decide (default: shadow mode, logs only)")
    ih.add_argument("--uninstall", action="store_true")
    ih.add_argument("--log", default="~/.llav/gate.jsonl")
    ih.add_argument("--no-autostart", action="store_true")
    ih.add_argument("--codex-ask", default="warn", choices=("warn", "deny"))
    d = sp.add_parser("doctor")
    d.add_argument("--json", action="store_true")
    d.add_argument("--verify", action="store_true", help="also check every weight file's sha256 (about 20 s)")
    d.add_argument("--offline", action="store_true", help="skip the download speed sample")
    d.add_argument("--url", default=os.environ.get("LLAV_GATE_URL", "http://127.0.0.1:18450"))
    m = sp.add_parser("demo")
    m.add_argument("--url", default=os.environ.get("LLAV_GATE_URL", "http://127.0.0.1:18450"))
    m.add_argument("--in-process", action="store_true")
    m.add_argument("--device", default=None, help="gpu|cpu (MLX), cuda|cpu (torch)")
    m.add_argument("--yes", action="store_true", help="download the weights without asking")
    m.add_argument("--verbose", action="store_true")
    pl = sp.add_parser("pilot")
    pl.add_argument("--transcripts", default="~/.claude/projects")
    pl.add_argument("--limit", type=int, default=300)
    pl.add_argument("--no-model", action="store_true", help="layers 1-3 statistics only (no judge needed)")
    pl.add_argument("--yes", action="store_true", help="confirm reading the local session history without a prompt")
    pl.add_argument("--json", dest="json_out", default=None, help="also write the summary to this JSON file")
    pl.add_argument("--url", default=os.environ.get("LLAV_GATE_URL", "http://127.0.0.1:18450"))
    su = sp.add_parser("setup", help="download llav 4B (pinned, sha256-checked; shared with llavRAG)")
    su.add_argument("--from", dest="src", default=None, help="use a local copy (folder) instead of downloading")
    su.add_argument("--copy", action="store_true", help="copy files from --from instead of linking them")
    su.add_argument("--yes", action="store_true")
    a = ap.parse_args(argv)
    return {"check": cmd_check, "expand": cmd_expand, "serve": cmd_serve, "hook": cmd_hook,
            "doctor": cmd_doctor, "demo": cmd_demo, "pilot": cmd_pilot, "setup": cmd_setup,
            "install-hook": cmd_install_hook}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
