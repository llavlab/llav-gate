"""Small helpers shared by the commands that need the judge weights (demo)."""
from __future__ import annotations

from . import models


def ensure_ready(yes: bool = False, out=print) -> bool:
    """True when the weights are in place; otherwise offer to put them there (doctor's checks first)."""
    if models.ready():
        return True
    from .doctor import checks
    cs, _ = checks(network=True)
    fails = [c for c in cs if c["status"] == "fail"]
    for c in cs:
        if c["status"] in ("fail", "todo", "warn") and c["check"] in ("python", "backend", "memory", "disk",
                                                                     "llav 4B", "download", "coding files"):
            out(f"{c['status']:>4}  {c['check']:<14} {c['detail']}" + (f"\n      fix: {c['fix']}" if c["fix"] else ""))
    if fails and not yes:
        out("Fix the failed checks first (or pass --yes to try anyway).")
        return False
    if not yes:
        ans = input("Download llav 4B now? [Y/n] ").strip().lower()
        if ans not in ("", "y", "yes"):
            return False
    from .setup_models import run
    return run(yes=yes) == 0 and models.ready()
