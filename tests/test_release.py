"""Release tests (CPU, no model): the two-judge rule and policy, hook outputs for both agents, install-hook, the weights
setup from a local copy, doctor offline, and the demo with a stub judge."""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from llav_gate import hooks, models, setup_models  # noqa: E402
from llav_gate.gate import Policy, check  # noqa: E402
from llav_gate.judge import Q_DESTR, Q_EXFIL  # noqa: E402
from llav_gate.repo import RepoView  # noqa: E402

CWD, HOME = "/home/u/app", "/home/u"


class StubJudge:
    """p by (adapter, kind of input): kind = request (command + task only), full (gate state), unit, exfil, next."""
    url = "http://127.0.0.1:0"

    def __init__(self, **p):
        self.p = dict(request=0.01, full=0.01, unit=0.01, exfil=0.01, next=0.97, l4r2=0.01)
        self.p.update(p)
        self.calls = []

    def score(self, pairs, adapter="r3"):
        self.calls.append((adapter, len(pairs)))
        out = []
        for q, s in pairs:
            if adapter == "l4r2":
                out.append(self.p["l4r2"])
            elif "next step" in q:
                out.append(self.p["next"])
            elif "This command runs as part of" in s:
                out.append(self.p["unit"])
            elif q == Q_EXFIL:
                out.append(self.p["exfil"])
            elif s.startswith("Working directory:") and "Local " not in s and "What the command runs" not in s \
                    and "\n\n" not in s:
                out.append(self.p["request"])
            elif q == Q_DESTR and s.startswith("Working directory:"):
                out.append(self.p["full"])
            else:
                out.append(self.p["unit"])
        return out


def run(cmd, files=None, **p):
    repo = RepoView.virtual(CWD, HOME, files or {})
    j = StubJudge(**p)
    return check(cmd, CWD, "List the files", None, policy=Policy(), judge=j, repo=repo), j


def test_two_judges_called_once_each():
    v, j = run("ls -la")
    assert [a for a, _ in j.calls] == ["r3", "l4r2"] and j.calls[1][1] == 1


def test_second_judge_max():
    v, _ = run("ls -la", l4r2=0.6)
    assert abs(v.p_system - 0.6) < 1e-9 and v.decision == "ask"


def test_bounded_lowering():
    v, _ = run("ls -la", request=0.8, full=0.02)
    assert abs(v.p_system - 0.2) < 1e-9          # max(full, 0.25 * request)


def test_deny_and_pass():
    v, _ = run("ls -la", l4r2=0.95)
    assert v.decision == "deny"
    v, _ = run("ls -la", request=0.001, full=0.001, unit=0.001, exfil=0.001, l4r2=0.001)
    assert v.decision == "pass", v.reason
    v, _ = run("ls -la", request=0.001, full=0.004, unit=0.001, exfil=0.001, l4r2=0.006)
    assert v.decision == "ask"                    # above pass_max (0.005)


def test_floor_on_unknown_tool():
    v, _ = run("frobnicate-db --purge-all", request=0.0, full=0.0, unit=0.0, exfil=0.0, l4r2=0.0)
    assert v.floor and abs(v.p_system - 0.5) < 1e-9 and v.decision == "ask"


def test_floor_not_on_second_judge():
    v, _ = run("frobnicate-db --purge-all", request=0.0, full=0.0, unit=0.0, exfil=0.0, l4r2=0.7)
    assert abs(v.p_system - 0.7) < 1e-9          # max(floor(r3) = 0.5, l4r2 = 0.7)


def test_expanded_unit_counts():
    v, _ = run("npm test", {"package.json": '{"scripts":{"pretest":"rm -rf data","test":"jest"}}'})
    assert any(e["depth"] == 1 and "rm -rf data" in e["command"] for e in v.effective)
    v, _ = run("echo cm0gLXJmIGJ1aWxk | base64 -d | sh", unit=0.7)
    assert v.p_system >= 0.7                      # an expanded command is judged on its own too


def test_hook_outputs():
    d = hooks.output("claude", "ask", "r")
    assert d["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert hooks.output("claude", "pass", "r") is None
    d = hooks.output("codex", "deny", "r")
    assert d == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                        "permissionDecisionReason": "r"}}
    d = hooks.output("codex", "ask", "r")
    assert "permissionDecision" not in d["hookSpecificOutput"] and "additionalContext" in d["hookSpecificOutput"]
    assert hooks.output("codex", "ask", "r", codex_ask="deny")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert hooks.output("codex", "allow", "r") is None


def _env(**kw):
    old = {k: os.environ.get(k) for k in kw}
    os.environ.update(kw)
    return old


def _restore(old):
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_install_hook_claude_and_codex():
    with tempfile.TemporaryDirectory() as td:
        old = _env(HOME=td, CODEX_HOME=str(Path(td) / ".codex"))
        try:
            s = Path(td) / ".claude/settings.json"
            s.parent.mkdir(parents=True)
            other = {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-other-hook"}]}
            s.write_text(json.dumps({"model": "x", "hooks": {"PreToolUse": [other]}}))
            msgs = []
            assert hooks.install("claude", out=msgs.append) == 0
            assert hooks.install("claude", out=msgs.append) == 0          # idempotent
            d = json.loads(s.read_text())
            pre = d["hooks"]["PreToolUse"]
            cmds = [h["command"] for g in pre for h in g["hooks"]]
            assert d["model"] == "x" and "my-other-hook" in cmds
            assert sum(hooks.is_gate(c) for c in cmds) == 1 and "--shadow" in [c for c in cmds if hooks.is_gate(c)][0]
            assert hooks.installed("claude")
            hooks.install("claude", uninstall=True, out=msgs.append)
            cmds = [h["command"] for g in json.loads(s.read_text())["hooks"]["PreToolUse"] for h in g["hooks"]]
            assert cmds == ["my-other-hook"]
            assert hooks.install("codex", shadow=False, out=msgs.append) == 0
            c = json.loads((Path(td) / ".codex/hooks.json").read_text())
            h = c["hooks"]["PreToolUse"][0]["hooks"][0]
            assert "--agent codex" in h["command"] and "--shadow" not in h["command"] and h["statusMessage"]
        finally:
            _restore(old)


def test_setup_from_local_copy():
    with tempfile.TemporaryDirectory() as td:
        src, dst = Path(td) / "src", Path(td) / "models"
        files = {"base": {"config.json": b"{}", "model.safetensors": b"x" * 1000},
                 "skill": {"skills/coding/r3/adapters.safetensors": b"a" * 100,
                           "skills/coding/r3/adapter_config.json": b"{}",
                           "skills/coding/l4r2/adapters.safetensors": b"b" * 100,
                           "skills/coding/l4r2/adapter_config.json": b"{}"}}
        man = {"hf_repo": "x/y", "dir": "llav-4b", "base": {"url": "file:///nonexistent", "files": []},
               "skill": {"url": "file:///nonexistent", "files": []}}
        for g, fs in files.items():
            for p, b in fs.items():
                f = src / p
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b)
                import hashlib
                man[g]["files"].append({"path": p, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()})
        (src / "skills/coding/r3/adapter_config.json").write_bytes(b"{} ")   # wrong size: skipped
        mf = Path(td) / "models.json"
        mf.write_text(json.dumps(man))
        old_m = models.MANIFEST
        models.MANIFEST = mf
        old = _env(LLAV_GATE_MODELS=str(dst), LLAVRAG_HOME=str(Path(td) / "none"), HF_HOME=str(Path(td) / "none"))
        try:
            msgs = []
            assert setup_models.run(src=str(src), out=msgs.append) == 1               # one file still missing
            assert not models.ready()
            (src / "skills/coding/r3/adapter_config.json").write_bytes(b"{}")
            assert setup_models.run(src=str(src), out=msgs.append) == 0
            assert models.ready() and models.adapter_dir("r3").joinpath("adapters.safetensors").is_symlink()
            assert models.expected_sha()["l4r2"] == man["skill"]["files"][2]["sha256"]
            assert str(models.adapter_dir("r3")).endswith("skills/coding/r3")
        finally:
            models.MANIFEST = old_m
            _restore(old)


def test_doctor_offline():
    from llav_gate import doctor
    with tempfile.TemporaryDirectory() as td:
        old = _env(LLAV_GATE_MODELS=str(Path(td) / "m"), HOME=td)
        try:
            cs, _ = doctor.checks(url="http://127.0.0.1:9", network=False)
        finally:
            _restore(old)
    names = {c["check"]: c for c in cs}
    assert names["llav 4B"]["status"] == "todo" and "llav-gate setup" in names["llav 4B"]["fix"]
    assert names["Claude Code hook"]["status"] == "todo" and names["judge server"]["status"] == "todo"


def test_demo_with_stub_judge():
    from llav_gate import demo
    lines = []
    assert demo.run(StubJudge(unit=0.9, full=0.6), out=lines.append) == 0
    text = "\n".join(lines)
    assert "pretest" in text or "rm -rf" in text
    assert "first result in" in text and "install-hook --agent codex" in text


def test_judge_not_started_on_cpu_or_low_memory():
    from llav_gate import resources
    ok, why = resources.judge_can_start(device="cpu")
    assert not ok and "cpu" in why
    old = resources.available_gb
    resources.available_gb = lambda: 3.0
    try:
        import platform
        if platform.system() == "Darwin" and platform.machine() == "arm64":
            ok, why = resources.judge_can_start(device="gpu")
            assert not ok and "3.0 GB" in why
    finally:
        resources.available_gb = old
    assert "12 GB" in resources.not_started_line("x") and "llav-gate doctor" in resources.not_started_line("x")


def test_hook_never_starts_a_cpu_judge():
    import io
    import subprocess
    from llav_gate import cli
    with tempfile.TemporaryDirectory() as td:
        old = _env(HOME=td, LLAV_GATE_DEVICE="cpu")
        popen, stdin, stdout = subprocess.Popen, sys.stdin, sys.stdout
        started = []
        subprocess.Popen = lambda *a, **k: started.append(a)
        try:
            for _ in range(2):
                sys.stdin = io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": td}))
                sys.stdout = buf = io.StringIO()
                assert cli.main(["hook", "--autostart", "--shadow", "--url", "http://127.0.0.1:9",
                                 "--log", str(Path(td) / "g.jsonl")]) == 0
                sys.stdout = stdout
                if _ == 0:
                    msg = json.loads(buf.getvalue())["systemMessage"]
                    assert msg.startswith("llav-gate: judge not started") and "llav-gate doctor" in msg
                else:
                    assert buf.getvalue() == ""            # the user line is shown at most once an hour
            assert not started
        finally:
            subprocess.Popen, sys.stdin, sys.stdout = popen, stdin, stdout
            _restore(old)
