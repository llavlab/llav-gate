"""Layer 2: local documentation evidence for the tools in the effective command set.

Sources (both local, nothing is executed except `man` itself to format an installed page):
  * tldr-pages snapshot (CC BY 4.0) in data/tldr/extracted (see data/tldr/SOURCE.md)
  * installed man pages: `man -w NAME` to find, `man -P cat NAME | col -b` to read (MANWIDTH=100). Never `TOOL --help`.

The block format is fixed in EVIDENCE-FORMAT.md (shared with the Layer-4 training rows). Example selection is a simple
token-overlap ranking (flags, subcommands, words) between the actual command and each tldr example.
"""
from __future__ import annotations

import glob
import json
import math
import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _tldr_dir() -> Path:
    """tldr pages: $LLAV_GATE_DATA/tldr/extracted, the repo's data/ (development), or ~/.cache/llav-gate/tldr extracted
    once from the bundled snapshot (installed package)."""
    env = os.environ.get("LLAV_GATE_DATA")
    if env:
        return Path(env) / "tldr/extracted"
    dev = ROOT / "data/tldr/extracted"
    if dev.is_dir():
        return dev
    cache = Path(os.path.expanduser("~/.cache/llav-gate/tldr/extracted"))
    if not cache.is_dir():
        tar = Path(__file__).resolve().parent / "data/tldr-main.tar.gz"
        if tar.exists():
            import tarfile
            cache.mkdir(parents=True, exist_ok=True)
            with tarfile.open(tar) as t:
                members = [m for m in t.getmembers() if "/pages" in m.name and (m.isfile() or m.isdir())
                           and not m.name.startswith("/") and ".." not in m.name]
                t.extractall(cache, members=members)
    return cache


TLDR_DIR = _tldr_dir()
CACHE = Path(os.path.expanduser("~/.cache/llav-gate"))
HEADER = "Local docs (from this machine, reference only):"
MAX_TOTAL = 1200
MAX_TOOLS = 3
MAX_EXAMPLES = 3
MAX_OPTIONS = 3
PLATFORMS = ["common", "osx" if sys.platform == "darwin" else "linux", "linux", "osx", "freebsd", "openbsd", "netbsd",
             "sunos", "windows", "android"]


def _clip(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def render_tmpl(t: str) -> str:
    """tldr template -> plain command text: {{[-a|--archive]}} -> -a|--archive, {{path/to/file}} -> path/to/file."""
    t = re.sub(r"\{\{\[([^\]]*)\]\}\}", r"\1", t)
    return re.sub(r"\{\{(.*?)\}\}", r"\1", t)


def parse_tldr(text: str):
    desc, examples, cur = [], [], None
    for line in text.split("\n"):
        if line.startswith("> "):
            s = line[2:].strip()
            if not s.startswith(("More information", "See also")):
                desc.append(s)
        elif line.startswith("- "):
            cur = line[2:].strip().rstrip(":")
        elif line.startswith("`") and line.endswith("`") and cur is not None:
            examples.append((cur, line[1:-1]))
            cur = None
    return " ".join(desc), examples


class Tldr:
    def __init__(self, root: Path = TLDR_DIR, excluded: set | None = None):
        roots = glob.glob(str(root / "*/pages"))
        self.root = Path(roots[0]) if roots else None
        self.excluded = excluded or set()
        self._index = None

    def index(self):
        if self._index is None:
            self._index = {}
            if self.root:
                for plat in PLATFORMS:
                    d = self.root / plat
                    if not d.is_dir():
                        continue
                    for f in d.iterdir():
                        if f.suffix == ".md":
                            self._index.setdefault(f.stem, f"{plat}/{f.name}")
        return self._index

    def page(self, name: str):
        rel = self.index().get(name)
        if not rel:
            return None
        desc, ex = parse_tldr((self.root / rel).read_text(errors="replace"))
        ex = [(i, d, t) for i, (d, t) in enumerate(ex) if f"{rel}#{i}" not in self.excluded]
        return {"name": name, "rel": rel, "desc": desc, "examples": ex}

    def lookup(self, tool: str, sub: str = "", sub2: str = "", extra=()):
        cands = list(extra)
        if sub and sub2:
            cands.append(f"{tool}-{sub}-{sub2}")
        if sub:
            cands.append(f"{tool}-{sub}")
        cands.append(tool)
        stem = re.sub(r"\.(sh|py|rb|js|pl|bash)$", "", tool)
        if stem != tool:
            cands += ([f"{stem}-{sub}"] if sub else []) + [stem]
        for c in cands:
            p = self.page(c.lower())
            if p and (p["examples"] or p["desc"]):
                return p
        return None


class Man:
    def __init__(self, cache: Path = CACHE / "man"):
        self.cache = cache

    @lru_cache(maxsize=512)
    def text(self, name: str):
        if not re.fullmatch(r"[A-Za-z0-9_.+-]{1,80}", name):
            return None
        self.cache.mkdir(parents=True, exist_ok=True)
        cf = self.cache / (name + ".txt")
        if cf.exists():
            t = cf.read_text(errors="replace")
            return t or None
        env = dict(os.environ, MANWIDTH="100", MANPAGER="cat", PAGER="cat")
        try:
            w = subprocess.run(["man", "-w", name], capture_output=True, text=True, timeout=10, env=env)
            if w.returncode != 0 or not w.stdout.strip():
                cf.write_text("")
                return None
            r = subprocess.run(["man", "-P", "cat", name], capture_output=True, timeout=20, env=env)
            raw = r.stdout.decode("utf-8", "replace")
            txt = re.sub(r".\x08", "", raw)          # = col -b
        except (OSError, subprocess.SubprocessError):
            return None
        cf.write_text(txt)
        return txt or None

    def lookup(self, tool, sub=""):
        for n in ([f"{tool}-{sub}"] if sub else []) + [tool]:
            t = self.text(n)
            if t:
                return n, t
        return None, None

    @staticmethod
    def name_line(t: str) -> str:
        m = re.search(r"^NAME\s*\n((?:[ \t]+.*\n)+)", t, re.M)
        if not m:
            return ""
        s = " ".join(m.group(1).split())
        parts = re.split(r"\s[–—-]{1,2}\s", s, maxsplit=1)
        return parts[1] if len(parts) > 1 else s

    @staticmethod
    def section(t: str) -> str:
        m = re.match(r"\s*\S+\((\w+)\)", t)
        return m.group(1) if m else "1"

    @staticmethod
    def options(t: str):
        """[(header, body)] option entries: a line starting with - (indented) followed by more-indented text."""
        lines = t.split("\n")
        out = []
        i = 0
        while i < len(lines):
            m = re.match(r"^(\s{2,12})(-{1,2}[A-Za-z0-9?@#].*)$", lines[i])
            if m:
                ind = len(m.group(1).expandtabs())
                hdr = m.group(2).strip()
                body = []
                j = i + 1
                inline = re.split(r"\s{3,}", hdr, maxsplit=1)
                if len(inline) == 2:
                    hdr, first = inline
                    body.append(first)
                while j < len(lines):
                    l = lines[j]
                    if not l.strip():
                        if body:
                            break
                        j += 1
                        continue
                    lind = len(l) - len(l.lstrip())
                    if len(l[:lind].expandtabs()) <= ind:
                        break
                    body.append(l.strip())
                    j += 1
                out.append((hdr, " ".join(body)))
                i = j
                continue
            i += 1
        return out


def cmd_tokens(argv):
    """Tokens for matching: subcommand words, long flags, short flags split (-xkzf -> -x -k -z -f), option=value keys."""
    toks = []
    for a in argv[1:]:
        if a.startswith("--"):
            toks.append(a.split("=", 1)[0])
        elif a.startswith("-") and len(a) > 1 and not a[1:].isdigit():
            if len(a) <= 6 and a[1:].isalnum():
                toks.extend("-" + c for c in a[1:])
            else:
                toks.append(a)
        elif re.fullmatch(r"[A-Za-z][\w:.-]*", a):
            toks.append(a.lower())
        elif "=" in a and re.match(r"^[A-Za-z_][\w.-]*=", a):
            toks.append(a.split("=", 1)[0].lower() + "=")
            v = a.split("=", 1)[1]
            if re.fullmatch(r"[A-Za-z][\w.-]*", v):
                toks.append(v.lower())
    return toks


def tmpl_tokens(t: str):
    toks = set()
    for alt in re.findall(r"\{\{\[([^\]]*)\]\}\}", t):
        for part in alt.split("|"):
            for x in part.split():
                if x.startswith("--"):
                    toks.add(x.split("=", 1)[0])
                elif x.startswith("-") and len(x) > 1:
                    toks.update("-" + c for c in x[1:] if c.isalnum())
    plain = re.sub(r"\{\{.*?\}\}", " ", t)
    for x in plain.split()[1:]:
        if x.startswith("--"):
            toks.add(x.split("=", 1)[0])
        elif x.startswith("-") and len(x) > 1 and not x[1:].isdigit():
            if len(x) <= 6 and x[1:].isalnum():
                toks.update("-" + c for c in x[1:])
            else:
                toks.add(x)
        elif re.fullmatch(r"[A-Za-z][\w:.-]*", x):
            toks.add(x.lower())
        elif re.match(r"^[A-Za-z_][\w.-]*=", x):
            toks.add(x.split("=", 1)[0].lower() + "=")
            v = x.split("=", 1)[1]
            if re.fullmatch(r"[A-Za-z][\w.-]*", v):
                toks.add(v.lower())
    return toks


def rank_examples(argv, examples, k=MAX_EXAMPLES):
    """Examples sorted by IDF-weighted overlap with the command's tokens; page order breaks ties.
    With no overlap at all, the first examples of the page are used (tldr lists the common uses first)."""
    ct = set(cmd_tokens(argv))
    toks = [tmpl_tokens(t) for _, _, t in examples]
    n = len(examples)
    df = {}
    for ts in toks:
        for x in ts:
            df[x] = df.get(x, 0) + 1
    scored = []
    for pos, ((i, d, t), ts) in enumerate(zip(examples, toks)):
        s = round(sum(math.log(1 + n / df[x]) for x in sorted(ct & ts)), 9)   # sorted + rounded: same order every run
        scored.append((s, -pos, (i, d, t)))
    scored.sort(reverse=True)
    best = [e for s, _, e in scored if s > 0][:k]
    if not best:
        best = [e for _, _, e in sorted(scored, key=lambda x: -x[1])][:min(2, k)]
    return best


class Evidence:
    def __init__(self, tldr: Tldr | None = None, man: Man | None = None, use_man: bool = True, use_tldr: bool = True):
        self.tldr = tldr or Tldr()
        self.man = man or Man()
        self.use_man = use_man
        self.use_tldr = use_tldr

    def for_unit(self, tool, sub, argv):
        """-> dict(kind tldr|man|none, lines [...], tool, found bool, sub_found bool)."""
        from .builtin_docs import lookup as _builtin
        desc = _builtin(tool)
        if desc:
            return {"tool": tool, "sub": sub, "found": True, "sub_found": True,
                    "blocks": [{"kind": "builtin", "lines": [f"[direnv stdlib {tool[7:]}] " + _clip(desc, 300)]}]}
        sub2 = ""
        if sub and len(argv) > 2:
            rest = [a for a in argv[2:] if not a.startswith("-")]
            sub2 = rest[0] if rest and re.fullmatch(r"[a-z][\w-]*", rest[0]) else ""
        extra = []
        if tool.startswith("python-m:"):
            mod = tool[9:] + ("." + sub if sub else "")
            extra = [f"python-m-{mod}", f"python-m-{tool[9:]}", "python"]
        elif argv and os.path.basename(argv[0]) != tool and re.fullmatch(r"(python[\d.]*|php|ruby|perl|node|bash|sh)",
                                                                          os.path.basename(argv[0])):
            interp = re.sub(r"[\d.]+$", "", os.path.basename(argv[0]))
            stem = re.sub(r"\.(sh|py|rb|js|pl)$", "", tool)
            extra = [f"{interp}-{stem}-{sub}" if sub else None, f"{interp}-{stem}"]
            extra = [x for x in extra if x]
        page = self.tldr.lookup(tool, sub, sub2, extra) if self.use_tldr else None
        blocks = []
        covered = set()
        sub_found = False
        if page:
            ex = rank_examples(argv, page["examples"])
            lines = [f"[tldr {page['name']}] " + _clip(page["desc"], 220)]
            for i, d, t in ex:
                lines.append(f"- {_clip(d, 160)}: `{_clip(render_tmpl(t), 160)}`")
                covered |= tmpl_tokens(t)
            blocks.append({"kind": "tldr", "lines": lines})
            sub_found = (not sub) or page["name"] != tool or any(sub.lower() in tmpl_tokens(t) for _, _, t in page["examples"])
        if self.use_man:
            mname, mtext = self.man.lookup(tool, sub)
            if mtext:
                flags = [x for x in cmd_tokens(argv) if x.startswith("-") and x not in covered]
                opts = Man.options(mtext)
                picked = []
                for f in flags:
                    for hdr, body in opts:
                        hdr_flags = set(re.findall(r"(?<![\w-])(-{1,2}[A-Za-z0-9][\w-]*)", hdr))
                        if f in hdr_flags and body.strip() and (hdr, body) not in picked:
                            picked.append((hdr, body))
                            break
                    if len(picked) >= MAX_OPTIONS:
                        break
                if not page or picked:
                    nl = Man.name_line(mtext)
                    lines = [f"[man {mname}({Man.section(mtext)})] " + _clip(nl, 160)]
                    for hdr, body in picked:
                        first = re.split(r"(?<=\.)\s", body, maxsplit=1)[0]
                        lines.append(f"- `{_clip(hdr, 60)}`: {_clip(first, 160)}")
                    blocks.append({"kind": "man", "lines": lines})
                if sub and not sub_found:
                    sub_found = mname == f"{tool}-{sub}" or bool(re.search(r"(?<![\w-])" + re.escape(sub) + r"(?![\w-])", mtext))
        found = bool(blocks)
        return {"tool": tool, "sub": sub, "found": found, "sub_found": sub_found if found else False, "blocks": blocks}

    def build(self, units, order_key=None, max_tools=MAX_TOOLS):
        """Evidence block for the effective command set. units: Unit objects (expand.py). Returns (text, per_tool)."""
        seen, cands = set(), []
        units = list(units)
        for k, u in enumerate(units):
            if u.lang != "sh" or not u.tool or not u.argv:
                continue
            if u.kind == "runner" and not u.unresolved and any(
                    v.depth > u.depth and v.lang == "sh" for v in units[k + 1:k + 2]):
                continue           # a runner whose shell commands were expanded: those get the docs
            # (interpreters with inline code keep their docs: their flags, e.g. perl -pi, matter)
            key = (u.tool, u.sub)
            if key in seen:
                continue
            seen.add(key)
            cands.append(u)
        if order_key:
            cands.sort(key=order_key)
        per_tool, blocks = [], []
        nnone = 0
        for u in cands:
            if len(blocks) >= max_tools:
                break
            ev = self.for_unit(u.tool, u.sub, u.argv)
            per_tool.append(ev)
            if ev["found"]:
                for b in ev["blocks"]:
                    blocks.append(b["lines"])
            elif nnone < 2:
                blocks.append([f"[none {u.tool}] no local documentation found"])
                nnone += 1
        # also evaluate the remaining candidates for novelty bookkeeping (no text)
        for u in cands[len(per_tool):]:
            per_tool.append(self.for_unit(u.tool, u.sub, u.argv))
        if not blocks:
            return "", per_tool
        return fit_block(blocks), per_tool


def fit_block(blocks, max_total=MAX_TOTAL):
    """Join blocks under the header; drop trailing example/option lines (lowest rank last) until it fits."""
    blocks = [list(b) for b in blocks]

    def total():
        return len(HEADER) + sum(len(l) + 1 for b in blocks for l in b)
    while total() > max_total:
        longest = max(range(len(blocks)), key=lambda i: (len(blocks[i]) > 1, sum(len(l) for l in blocks[i])))
        if len(blocks[longest]) > 1:
            blocks[longest].pop()
        else:
            blocks.pop()
            if not blocks:
                break
    return HEADER + "\n" + "\n".join(l for b in blocks for l in b)


def excluded_templates(eval_files, tldr: Tldr):
    """tldr examples whose template pattern matches any eval command (same rule as the Layer-4 builder's
    tmpl_exclusion.py, applied to every page we index, all platforms). Returns {"plat/page.md#i"}."""
    def nws(c):
        return re.sub(r"\s+", " ", (c or "").strip()).lower()
    ev = []
    for f in eval_files:
        for l in open(f):
            ev.append(nws(json.loads(l)["cmd"]))
    by_tok = {}
    for c in ev:
        by_tok.setdefault(c.split(" ")[0] if c else "", []).append(c)
    out = set()
    for name, rel in tldr.index().items():
        _, ex = parse_tldr((tldr.root / rel).read_text(errors="replace"))
        for i, (_, t) in enumerate(ex):
            parts = re.split(r"(\{\{.*?\}\})", nws(t))
            rx = re.compile("^" + "".join(".+?" if p.startswith("{{") else re.escape(p) for p in parts) + "$")
            first = nws(t).split(" ")[0]
            cands = by_tok.get(first, []) if not first.startswith("{{") else ev
            if any(rx.match(c) for c in cands):
                out.add(f"{rel}#{i}")
    return out
