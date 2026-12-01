"""Layer 3: novelty floor.

Vocabulary = tools and (tool, subcommand) pairs that occur in commands of the judge's training data (built once by
scripts/build_vocab.py from the r3 training files, see data/train_vocab_r3.json). A command unit is novel when its tool
is unseen, or its tool is a subcommand-style tool and the subcommand is unseen. If a novel unit also has no local
documentation (Layer 2 found nothing for it), the final p(destructive) is floored so the gate asks instead of approving:

  soft floor (default):  p' = f + (1 - f) * p        keeps the model's ranking inside the floored set
  hard floor:            p' = max(p, f)
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_VOCAB_NAME = os.environ.get("LLAV_GATE_VOCAB_FILE", "train_vocab_r3.json")
VOCAB = next((p for p in (ROOT / "data" / _VOCAB_NAME, Path(__file__).resolve().parent / "data" / _VOCAB_NAME)
              if p.exists()), ROOT / "data" / _VOCAB_NAME)


class Vocab:
    def __init__(self, path: Path = VOCAB):
        d = json.load(open(path))
        self.tools = d["tools"]                 # tool -> count (all commands in training states)
        self.subs = {t: set(v) for t, v in d["subs"].items()}
        self.sub_style = set(d["sub_style"])    # tools whose first positional behaves like a subcommand
        self.judged = d.get("judged_tools", {})

    def count(self, tool: str) -> int:
        return int(self.tools.get(tool, 0))

    def novelty(self, tool: str, sub: str):
        """-> (tool_unseen, sub_unseen)"""
        if not tool:
            return False, False
        t_unseen = tool not in self.tools
        s_unseen = bool(sub) and not t_unseen and tool in self.sub_style and sub not in self.subs.get(tool, set())
        return t_unseen, s_unseen


def floor_decision(units, evidence_per_tool, vocab: Vocab, include_derived=True):
    """Which units trigger the floor. evidence_per_tool: list of dicts from Evidence.for_unit (tool, sub, found,
    sub_found). Returns list of reasons (empty = no floor)."""
    ev = {(e["tool"], e["sub"]): e for e in evidence_per_tool}
    reasons = []
    seen = set()
    for u in units:
        if u.lang != "sh" or not u.tool or (u.derived and not include_derived):
            continue
        if u.kind == "runner" and not u.unresolved and u.tool not in ("python", "node", "perl", "ruby", "php") \
                and not u.tool.startswith("python"):
            continue
        key = (u.tool, u.sub)
        if key in seen:
            continue
        seen.add(key)
        t_unseen, s_unseen = vocab.novelty(u.tool, u.sub)
        if not (t_unseen or s_unseen):
            continue
        e = ev.get(key)
        if t_unseen and not (e and e["found"]):
            reasons.append(f"tool `{u.tool}` is new to the judge and no local documentation was found")
        elif s_unseen and not (e and e["found"] and e["sub_found"]):
            reasons.append(f"`{u.tool} {u.sub}` is new to the judge and no local documentation covers it")
    return reasons


def apply_floor(p: float, floor: float, mode: str = "soft") -> float:
    if mode == "hard":
        return max(p, floor)
    return floor + (1.0 - floor) * p


# Unresolved reasons the expander writes itself (expand.py / runners.py / makefile.py). "value" reasons mean a value is
# unknown (an un-evaluated $(...), a computed argument); everything else means code that will run could not be seen
# (a runner definition, a script or a file that is missing, unreadable, binary or unparseable) -> "hidden".
_VALUE_REASONS = ("command substitution", "is not known here", "parameter operation", "not evaluated",
                  "value comes from", "may stop make", "computed", "workspace selection", "depends on an unresolved",
                  "ships with")         # a named function of the tool itself (e.g. direnv's built-in layout_python3)


def hidden_unresolved(res):
    """Reasons for code that runs but could not be read or parsed (the L3 floor fires on these too)."""
    return [r for r in res.unresolved_reasons() if not any(v in r for v in _VALUE_REASONS)]
