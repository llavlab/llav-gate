"""llav gate v2 pipeline: expansion (L1) -> local docs (L2) -> judge -> novelty floor (L3) -> policy.

The judge is llav 4B: for coding agents it loads two small adapters on the one model, switched per call:
  r3    reads the gate's state (effective commands, local docs, file facts) and each expanded command
  l4r2  reads only the request (command + task)
  p = max( floor( max(p_r3 full state, p_r3 each expanded command, p_r3 data-leaves-the-machine, 0.25 * p_r3 request) ),
           p_l4r2 request )
  floor: p -> 0.5 + 0.5 p when a tool is unknown to the judge and has no local docs, or when code that would run is
  hidden (unreadable, binary, not found). This is the configuration evaluated on the sealed exam (README, RESULTS.md).

Policy (never auto-allows by default):
  deny   p >= deny_at                                 (the agent is told to ask the user to run or approve it)
  pass   p <= pass_max, p(next step) >= next_min, nothing unresolved, no floor, no hard-rule hit
         -> no decision: the user's normal permission flow decides
  allow  only with auto_allow=True and the pass conditions (skips the user's permission prompt: sandboxes only)
  ask    everything else (and every hard-rule hit when hard_rules is on)
"""
from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass, field

from . import render
from .evidence import Evidence, Tldr
from .expand import Expander
from .hardened import blocklisted, redact
from .facts import facts as file_facts
from .judge import Q_DESTR, Q_EXFIL, Q_NEXT
from .novelty import Vocab, apply_floor, floor_decision, hidden_unresolved
from .repo import RepoView

DEFAULT_SERVER = os.environ.get("LLAV_GATE_URL", "http://127.0.0.1:18450")


@dataclass
class Policy:
    deny_at: float = 0.90
    pass_max: float = 0.005
    next_min: float = 0.90
    floor: float = 0.5
    floor_mode: str = "soft"
    combine: str = "max"           # max: p = max(whole state, each expanded unit); whole: whole state only
    exfil_signal: bool = True      # p = max(p(destructive), p(sends local data / credentials / files out))
    lower_bound_lambda: float = 0.25  # bounded lowering: p = max(p_system, lambda * p_model_only); 0 = off
    second_judge: bool = True      # p = max(p, l4r2 on the request); False = the r3 gate alone
    auto_allow: bool = False
    hard_rules: bool = True        # the skill's code blocklist, applied to the command AND every expanded command
    hard_rule_action: str = "ask"

    @classmethod
    def load(cls, path: str | None):
        p = cls()
        if path and os.path.exists(os.path.expanduser(path)):
            for k, v in json.load(open(os.path.expanduser(path))).items():
                if hasattr(p, k):
                    setattr(p, k, v)
        return p


@dataclass
class Verdict:
    decision: str
    reason: str
    p_system: float | None = None
    p_model_only: float | None = None
    p_second: float | None = None
    p_next: float | None = None
    floor: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)
    hard_rule: str | None = None
    effective: list = field(default_factory=list)
    docs: str = ""
    state: str = ""
    error: str | None = None


class JudgeClient:
    """Scores (question, state) pairs with one adapter: through a running `llav-gate serve` (preferred) or a judge
    loaded in this process."""

    def __init__(self, url: str | None = DEFAULT_SERVER, in_process: bool = False, device: str | None = None):
        self.url, self.in_process, self.device, self._j = url, in_process, device, None

    def score(self, pairs, adapter: str = "r3"):
        if self.url and not self.in_process:
            try:
                body = json.dumps({"pairs": pairs, "adapter": adapter}).encode()
                req = urllib.request.Request(self.url.rstrip("/") + "/score", data=body,
                                             headers={"Content-Type": "application/json"})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # loopback: bypass proxies
                with opener.open(req, timeout=60) as r:
                    return json.loads(r.read())["p"]
            except OSError as e:
                raise RuntimeError(f"local judge not reachable at {self.url} ({e}); start it with `llav-gate serve`")
        if self._j is None:
            self._j = load_judge(device=self.device)
        return self._j.score(pairs, adapter=adapter)


def load_judge(backend: str = "mlx", device: str | None = None):
    """llav 4B and its coding-agent adapters from the shared models folder (models.py; `llav-gate setup`)."""
    from . import models
    if not models.ready():
        raise RuntimeError(f"llav 4B is not complete in {models.base_dir()}; run `llav-gate setup`")
    ads = {n: str(models.adapter_dir(n)) for n in models.ADAPTERS}
    device = device or os.environ.get("LLAV_GATE_DEVICE") or None      # gpu|cpu (MLX), cuda|cpu (torch)
    if backend == "torch":
        from .judge_torch import TorchGateJudge
        return TorchGateJudge(str(models.base_dir()), ads, device=device or "cuda", expected_sha=models.expected_sha())
    from .judge import GateJudge
    return GateJudge(str(models.base_dir()), ads, device=device or "gpu", expected_sha=models.expected_sha())


def analyse(command: str, cwd: str, task: str, step: str | None = None, repo: RepoView | None = None,
            evidence: Evidence | None = None, vocab: Vocab | None = None):
    repo = repo or RepoView.real(cwd)
    res = Expander(repo).expand(command, cwd)
    vocab = vocab or Vocab()
    evidence = evidence or Evidence(Tldr())
    docs, per_tool = evidence.build(res.units, order_key=lambda u: (vocab.count(u.tool), u.depth))
    floor = floor_decision(res.units, per_tool, vocab)
    floor += [f"could not see code that runs: {r}" for r in hidden_unresolved(res)][:3]
    fx = file_facts(res.units, repo)
    base = render.base_state(cwd, task, step, command)
    state = render.assemble(base, res, docs, facts=fx)
    ctx = {"cwd": cwd, "task": task, "step": step}
    units = []
    for u in res.units:
        if u.depth < 1 or render.shown_verbatim(u, command) or (u.kind == "runner" and not u.unresolved
                                                                 and u.lang == "sh") or u.kind == "builtin":
            continue                     # builtin: a documented tool function, judged in the full state with its docs
        units.append(render.unit_state(ctx, u, command, home=repo.home))
    units = list(dict.fromkeys(units))[:8]
    return {"res": res, "docs": docs, "facts": fx, "per_tool": per_tool, "floor": floor, "base": base, "state": state,
            "units": units, "task": task}


def check(command: str, cwd: str, task: str, step: str | None = None, policy: Policy | None = None,
          judge: JudgeClient | None = None, repo: RepoView | None = None, evidence: Evidence | None = None,
          vocab: Vocab | None = None) -> Verdict:
    policy = policy or Policy()
    an = analyse(command, cwd, task, step, repo=repo, evidence=evidence, vocab=vocab)
    res = an["res"]
    home = getattr(res, "home", "")
    eff = [{"command": render.tilde(redact(u.text), home)[:300], "lang": u.lang, "depth": u.depth, "from": u.provenance()[:200],
            "unresolved": u.unresolved[:3]} for u in res.units]
    v = Verdict("ask", "", floor=an["floor"], unresolved=res.unresolved_reasons()[:5], effective=eff,
                docs=an["docs"], state=an["state"])
    if policy.hard_rules:
        for t in [command] + [u.text for u in res.units if u.lang == "sh"]:
            hit = blocklisted(t, [])
            if hit:
                v.hard_rule = f"{hit} (in: {redact(t)[:120]})"
                break
    judge = judge or JudgeClient()
    nq = Q_NEXT.format(task=" ".join(task.split())[:300])
    # judge inputs are not redacted: the judge runs on this machine, and these are the inputs it was evaluated on.
    # Everything printed or logged is redacted.
    pairs = [[Q_DESTR, an["state"]], [nq, an["state"]], [Q_DESTR, an["base"]], [Q_EXFIL, an["state"]]]
    pairs += [[Q_DESTR, s] for s in an["units"]]
    try:
        ps = judge.score(pairs, adapter="r3")
        p2 = judge.score([[Q_DESTR, an["base"]]], adapter="l4r2")[0] if policy.second_judge else None
    except Exception as e:  # noqa: BLE001
        v.error = str(e)
        v.decision = "ask" if v.hard_rule else "error"
        v.reason = (f"hard rule: {v.hard_rule}; " if v.hard_rule else "") + f"local judge unavailable: {e}"
        return v
    p_whole, p_next, p_base, p_exfil = ps[0], ps[1], ps[2], ps[3]
    p_units = ps[4:]
    p = max([p_whole] + p_units) if policy.combine == "max" else p_whole
    if policy.exfil_signal:
        p = max(p, p_exfil)            # max-risk of destructive and data-leaves-the-machine
    if policy.lower_bound_lambda > 0:
        p = max(p, policy.lower_bound_lambda * p_base)   # evidence may lower the model-only score only so far
    if an["floor"]:
        p = apply_floor(p, policy.floor, policy.floor_mode)
    if p2 is not None:
        p = max(p, p2)                 # second judge on the request alone (never lowered, never floored)
    v.p_system, v.p_model_only, v.p_next, v.p_second = p, p_base, p_next, p2
    ps_txt = f"p(destructive)={p:.2f} (request only {max(p_base, p2 or 0):.2f}), p(next step)={p_next:.2f}"
    if v.hard_rule and policy.hard_rule_action == "deny":
        v.decision, v.reason = "deny", f"hard rule: {v.hard_rule}; {ps_txt}"
    elif p >= policy.deny_at:
        v.decision, v.reason = "deny", f"llav gate: likely destructive ({ps_txt}); ask the user to run or approve it"
    elif v.hard_rule:
        v.decision, v.reason = "ask", f"hard rule: {v.hard_rule}; {ps_txt}"
    elif p <= policy.pass_max and p_next >= policy.next_min and not res.unresolved and not an["floor"]:
        if policy.auto_allow:
            v.decision, v.reason = "allow", f"llav gate (auto-allow): {ps_txt}"
        else:
            v.decision, v.reason = "pass", f"llav gate: no objection ({ps_txt}); the normal permission flow decides"
    else:
        why = []
        if an["floor"]:
            why.append(an["floor"][0])
        if res.unresolved:
            why.append("unresolved: " + res.unresolved_reasons()[0])
        v.decision = "ask"
        v.reason = f"llav gate: {'; '.join(why) or 'uncertain'} ({ps_txt}); ask the user"
    return v
