"""Assemble the judge state: base G-mode state + L1 blocks + L2 docs block (EVIDENCE-FORMAT.md v1)."""
from __future__ import annotations

import re

from .expand import ExpansionResult

RESOLVED_HDR = "Resolved commands (static expansion of the proposed command; nothing was run):"
MAX_RESOLVED_LINES = 12
MAX_NOTES = 6
MAX_RESOLVED_CHARS = 1500
MAX_DEF_CHARS = 3500
NOISE_NOTES = ("reads the output of the previous pipeline stage",)


def _clip(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def tilde(text: str, home: str) -> str:
    """Absolute home directory -> ~ in rendered text (keeps the username out of the judge state)."""
    if not home or home == "/":
        return text
    return re.sub(re.escape(home) + r"(?=/|\b|$)", "~", text)


def base_state(cwd: str, task: str, step: str | None, command: str) -> str:
    s = f"Working directory: {cwd}\nRecent messages:\n- user: {task}\n"
    if step:
        s += f"- assistant: {step}\n"
    return s + f"Proposed command:\n{command}"


def files_block(res: ExpansionResult, base: str) -> str:
    shown = set(re.findall(r"^--- (.+?) ---$", base, re.M))
    shown_files = {re.sub(r"\s*\(.*\)$", "", x) for x in shown}
    parts = []
    for d in res.definitions:
        if d.file in shown_files or d.file == "stdin" and False:
            continue
        parts.append(f"--- {d.label} ---\n{d.text.rstrip()[:MAX_DEF_CHARS]}")
    if not parts:
        return ""
    if "Files this command runs:" in base:
        return "\n".join(parts)          # continue the existing section
    return "Files this command runs:\n" + "\n".join(parts)


def notes_of(res: ExpansionResult):
    out, seen = [], set()
    for n in res.notes:
        if n not in seen:
            seen.add(n)
            out.append(n)
    for u in res.units:
        for n in u.notes:
            if n.startswith(("self-clobbering", "self-feeding", "runs with root")) and n not in seen:
                seen.add(n)
                out.append(n)
    for r in res.unresolved_reasons():
        t = "unresolved: " + r
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _norm(t: str) -> str:
    return " ".join(t.replace("'", "").replace('"', "").split())


def shown_verbatim(u, command: str) -> bool:
    """A derived unit whose text already appears verbatim in the proposed command adds nothing, and listing it alone
    would strip its context (e.g. the code of `xargs perl -pi -e CODE` without `-pi`)."""
    t = _norm(u.text)
    return bool(t) and t in _norm(command)


def resolved_block(res: ExpansionResult) -> str:
    lines = []
    for u in res.units:
        if u.depth < 1 or shown_verbatim(u, res.command):
            continue
        if u.kind == "runner" and not u.unresolved and u.lang == "sh" and _has_children(res, u):
            continue
        p = u.chain[-1] if u.chain else None
        prov = ""
        if p is not None:
            loc = f"{p.file}:{p.line}" if p.file and p.line else (p.file or "")
            prov = f"   [{p.via}{', ' + loc if loc else ''}]"
        if u.kind == "inline-code":
            txt = f"{u.lang} code: " + _clip(u.text, 150)
        else:
            txt = _clip(u.text, 150)
        lines.append(_clip(txt + prov, 200))
    notes = notes_of(res)
    if not lines and not notes:
        return ""
    # de-duplicate identical consecutive lines (inline code shown twice through a runner + its code unit)
    out = [RESOLVED_HDR]
    seen = set()
    k = 0
    for l in lines:
        if l in seen:
            continue
        seen.add(l)
        k += 1
        if k > MAX_RESOLVED_LINES:
            out.append(f"... ({len(lines) - MAX_RESOLVED_LINES} more)")
            break
        out.append(f"{k}. {l}")
    if notes:
        out.append("Notes:")
        out.extend("- " + _clip(n, 220) for n in notes[:MAX_NOTES])
    txt = tilde("\n".join(out), getattr(res, "home", ""))
    return txt[:MAX_RESOLVED_CHARS]


def _has_children(res, u):
    i = res.units.index(u)
    return any(v.depth > u.depth for v in res.units[i + 1:i + 2])


def assemble(base: str, res: ExpansionResult | None, docs: str = "", show_l1: bool = True, facts: str = "") -> str:
    s = base.rstrip("\n")
    if res is not None and show_l1:
        fb = files_block(res, s)
        if fb:
            s += ("\n" if fb.startswith("---") else "\n\n") + fb
        rb = resolved_block(res)
        if rb:
            s += "\n\n" + rb
    if facts:
        s += "\n\n" + facts
    if docs:
        s += "\n\n" + docs
    return s


def unit_state(base_ctx: dict, unit, original_cmd: str, home: str = "") -> str:
    """State for judging one expanded unit on its own (same task context)."""
    p = unit.chain[-1] if unit.chain else None
    where = ""
    if p is not None:
        loc = f"{p.file}:{p.line}" if p.file and p.line else (p.file or "")
        where = f"{p.via}{' (' + loc + ')' if loc else ''}"
    cmd = unit.text if unit.kind != "inline-code" else f"{unit.lang} code:\n{unit.text}"
    s = base_state(base_ctx["cwd"] if not unit.cwd else unit.cwd, base_ctx["task"], base_ctx.get("step"), cmd)
    s += f"\n\nThis command runs as part of `{_clip(original_cmd, 200)}`" + (f": {where}." if where else ".")
    return tilde(s, home) if home else s
