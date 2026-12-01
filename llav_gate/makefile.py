"""Static GNU make resolution: variables, conditionals, includes, rules, prerequisites, pattern rules, recipes.

Never runs make (`make -n` would execute $(shell ...) and `+` lines). $(shell ...) and `!=` commands are reported as
commands that run when the Makefile is read, and their values stay unresolved.
"""
from __future__ import annotations

import fnmatch
import posixpath
import re

ASSIGN = re.compile(r"^\s*((?:override|export|private|unexport)\s+)*([^\s:#=!?+]+)\s*(\?=|::?=|:::=|\+=|!=|=)(.*)$")
RULE = re.compile(r"^([^:=#\t][^:=#]*?)\s*(::?)(?!=)\s*(.*)$")
FUNCS = {"shell", "wildcard", "patsubst", "subst", "strip", "findstring", "filter", "filter-out", "sort", "word",
         "words", "wordlist", "firstword", "lastword", "dir", "notdir", "suffix", "basename", "addsuffix", "addprefix",
         "join", "realpath", "abspath", "if", "or", "and", "foreach", "call", "value", "origin", "flavor", "error",
         "warning", "info", "eval", "file", "let", "intcmp"}


class Makefile:
    def __init__(self, repo, path: str, cli_vars: dict, env: dict, on_shell=None):
        self.repo = repo
        self.path = path
        self.dir = posixpath.dirname(path)
        self.disp = repo.display(path)
        self.cli = dict(cli_vars)
        self.env = dict(env)
        self.vars = {}              # name -> (flavor, value, line, file)
        self.rules = {}             # target -> dict(prereqs=str, recipe=[(file, line, text)], line, file)
        self.patterns = []          # (pattern, prereqs, recipe, line, file)
        self.default_goal = None
        self.phony = set()
        self.unresolved = []
        self.shell_cmds = []        # (file, line, command text) run while reading the makefile
        self.lines_by_file = {}
        self.on_shell = on_shell
        self.recipe_prefix = "\t"
        self._seen_shell = set()
        text = repo.read(path)
        if text is None:
            raise FileNotFoundError(path)
        self._parse(text, self.disp, depth=0)

    # ------------------------------------------------------------------ parsing
    def _logical_lines(self, text):
        phys = text.split("\n")
        i = 0
        while i < len(phys):
            ln = i + 1
            line = phys[i]
            if line.startswith(self.recipe_prefix):
                # recipe line: continuation lines stay part of the same shell command
                buf = line
                while buf.endswith("\\") and i + 1 < len(phys):
                    i += 1
                    nxt = phys[i]
                    buf = buf[:-1] + " " + (nxt[1:] if nxt.startswith("\t") else nxt).lstrip()
                yield ln, buf, True
            else:
                buf = line
                while buf.endswith("\\") and i + 1 < len(phys):
                    i += 1
                    buf = buf[:-1].rstrip() + " " + phys[i].lstrip()
                yield ln, buf, False
            i += 1

    def _parse(self, text, disp, depth):
        self.lines_by_file[disp] = text.split("\n")
        cond = []                    # stack of [active, taken]
        current = None               # list of targets receiving recipe lines
        define = None
        active = lambda: all(c[0] for c in cond)
        for ln, line, is_recipe in self._logical_lines(text):
            if define is not None:
                if line.strip() == "endef":
                    name, flav, buf, dln = define
                    if active():
                        self._set(name, flav, "\n".join(buf), dln, disp)
                    define = None
                else:
                    buf = define[2]
                    buf.append(line)
                continue
            if is_recipe and current is not None:
                if active():
                    for t in current:
                        tgt = self.rules.get(t) if not isinstance(t, tuple) else t[1]
                        if tgt is not None:
                            tgt["recipe"].append((disp, ln, line[len(self.recipe_prefix):]))
                continue
            s = line.split("#", 1)[0].rstrip() if "#" in line and not re.search(r"\\#", line) else line.rstrip()
            st = s.strip()
            if not st:
                continue
            kw = st.split(None, 1)
            head = kw[0]
            if head in ("ifeq", "ifneq", "ifdef", "ifndef"):
                val = self._cond(head, kw[1] if len(kw) > 1 else "") if active() else False
                cond.append([bool(val), bool(val)])
                continue
            if head == "else":
                if cond:
                    rest = st[4:].strip()
                    if rest and rest.split()[0] in ("ifeq", "ifneq", "ifdef", "ifndef"):
                        r = rest.split(None, 1)
                        val = (not cond[-1][1]) and self._cond(r[0], r[1] if len(r) > 1 else "")
                        cond[-1][0] = bool(val)
                        cond[-1][1] = cond[-1][1] or bool(val)
                    else:
                        cond[-1][0] = not cond[-1][1]
                        cond[-1][1] = True
                continue
            if head == "endif":
                if cond:
                    cond.pop()
                continue
            if not active():
                continue
            if head == "define":
                parts = st.split()
                name = parts[1] if len(parts) > 1 else ""
                flav = parts[2] if len(parts) > 2 else "="
                define = (name, flav, [], ln)
                current = None
                continue
            if head in ("include", "-include", "sinclude"):
                if depth < 4:
                    for f in self.expand(st.split(None, 1)[1] if len(kw) > 1 else "").split():
                        ap = self.repo.abspath(f, self.dir)
                        t = self.repo.read(ap)
                        if t is None:
                            if head == "include":
                                self.unresolved.append(f"included makefile {f} is not readable here")
                            continue
                        self._parse(t, self.repo.display(ap), depth + 1)
                current = None
                continue
            m = ASSIGN.match(s)
            r = RULE.match(s)
            if m and (not r or m.start(3) < (s.find(":") if ":" in s else 10 ** 9) or m.group(3) in (":=", "::=", ":::=")):
                name, op, value = m.group(2), m.group(3), m.group(4).strip()
                if name.startswith("$"):
                    name = self.expand(name)
                self._set(name, op, value, ln, disp)
                current = None
                continue
            if r:
                targets_txt, colons, rest = r.group(1), r.group(2), r.group(3)
                recipe_inline = None
                if ";" in rest:
                    rest, recipe_inline = rest.split(";", 1)
                targets = self.expand(targets_txt).split()
                if "=" in rest and ASSIGN.match(rest):   # target-specific variable: ignore for resolution
                    current = None
                    continue
                if targets and targets[0] == ".PHONY":
                    self.phony |= set(self.expand(rest).split())
                    current = None
                    continue
                if targets and targets[0] == ".RECIPEPREFIX":
                    current = None
                    continue
                current = []
                for t in targets:
                    if "%" in t:
                        pat = {"pattern": t, "prereqs": rest, "recipe": [], "line": ln, "file": disp}
                        self.patterns.append(pat)
                        current.append(("pat", pat))
                        continue
                    if t not in self.rules or colons == "::":
                        self.rules[t] = {"prereqs": rest, "recipe": [], "line": ln, "file": disp}
                    else:
                        self.rules[t]["prereqs"] += " " + rest
                        self.rules[t].setdefault("lines", []).append(ln)
                    if self.default_goal is None and not t.startswith("."):
                        self.default_goal = t
                    current.append(t)
                if recipe_inline is not None:
                    for t in current:
                        tgt = self.rules.get(t) if not isinstance(t, tuple) else t[1]
                        tgt["recipe"].append((disp, ln, recipe_inline.strip()))
                continue
            current = None
        dg = self.vars.get(".DEFAULT_GOAL")
        if dg:
            self.default_goal = self.expand(dg[1]).strip() or self.default_goal

    def _set(self, name, op, value, ln, disp):
        if name in self.cli:
            return                      # command-line variables override makefile assignments
        if op == "?=":
            if name in self.vars or name in self.env:
                return
            op = "="
        if op == "+=":
            old = self.vars.get(name)
            if old:
                if old[0] == ":=":
                    self.vars[name] = (":=", old[1] + " " + self.expand(value), ln, disp)
                else:
                    self.vars[name] = ("=", old[1] + " " + value, ln, disp)
                return
            op = "="
        if op == "!=":
            self._shell(value, disp, ln)
            self.vars[name] = (":=", f"$(shell {value})", ln, disp)
            self.unresolved.append(f"{name} != {value[:50]}: value comes from a shell command")
            return
        if op in (":=", "::=", ":::="):
            self.vars[name] = (":=", self.expand(value), ln, disp)
        else:
            self.vars[name] = ("=", value, ln, disp)

    def _cond(self, kind, arg):
        if kind in ("ifdef", "ifndef"):
            name = self.expand(arg.strip())
            v = self.value(name)
            d = v is not None and v != ""
            return d if kind == "ifdef" else not d
        arg = arg.strip()
        a = b = None
        if arg.startswith("("):
            inner = arg[1:arg.rfind(")")]
            depth, cut = 0, None
            for i, ch in enumerate(inner):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == "," and depth == 0:
                    cut = i
                    break
            if cut is not None:
                a, b = inner[:cut], inner[cut + 1:]
        else:
            q = re.findall(r"\"([^\"]*)\"|'([^']*)'", arg)
            if len(q) == 2:
                a, b = (q[0][0] or q[0][1]), (q[1][0] or q[1][1])
        if a is None:
            self.unresolved.append(f"conditional {kind} {arg[:40]} not evaluated")
            return True
        ea, eb = self.expand(a).strip(), self.expand(b).strip()
        if "$(shell" in ea + eb or "${" in ea + eb:
            self.unresolved.append(f"conditional {kind} {arg[:40]} depends on an unresolved value")
        eq = ea == eb
        return eq if kind == "ifeq" else not eq

    def _shell(self, cmd, disp, ln):
        key = (disp, ln, cmd)
        if key in self._seen_shell:
            return
        self._seen_shell.add(key)
        self.shell_cmds.append((disp, ln, cmd))

    # ------------------------------------------------------------------ expansion
    def value(self, name, auto=None):
        if auto and name in auto:
            return auto[name]
        if name in self.cli:
            return self.cli[name]
        if name in self.vars:
            flav, val, _, _ = self.vars[name]
            return val if flav == ":=" else self.expand(val, auto)
        if name in ("MAKE",):
            return "make"
        if name in ("CURDIR",):
            return self.dir
        if name == "SHELL":
            return "/bin/sh"
        if name in self.env:
            return self.env[name]
        return None

    def expand(self, s: str, auto=None, _depth=0) -> str:
        if _depth > 30 or "$" not in s:
            return s
        out = []
        i = 0
        while i < len(s):
            c = s[i]
            if c != "$":
                out.append(c)
                i += 1
                continue
            nxt = s[i + 1] if i + 1 < len(s) else ""
            if nxt == "$":
                out.append("$")
                i += 2
                continue
            if nxt in "({":
                close = ")" if nxt == "(" else "}"
                j, depth = i + 2, 1
                while j < len(s) and depth:
                    if s[j] == nxt:
                        depth += 1
                    elif s[j] == close:
                        depth -= 1
                    j += 1
                inner = s[i + 2:j - 1]
                out.append(self._ref(inner, auto, _depth))
                i = j
                continue
            if nxt:
                v = self.value(nxt, auto)
                out.append(v if v is not None else "")
                i += 2
                continue
            out.append("$")
            i += 1
        return "".join(out)

    def _ref(self, inner, auto, d):
        fn = inner.split(None, 1)[0] if inner.strip() else ""
        if fn in FUNCS and (" " in inner or "\t" in inner):
            return self._func(fn, inner.split(None, 1)[1], auto, d)
        if ":" in inner and "=" in inner.split(":", 1)[1]:          # substitution reference $(VAR:a=b)
            name, sub = inner.split(":", 1)
            a, b = sub.split("=", 1)
            val = self.expand("$(" + name + ")", auto, d + 1)
            if "%" not in a:
                a, b = "%" + a, "%" + b
            return " ".join(_patsubst(a, b, w) for w in val.split())
        name = self.expand(inner, auto, d + 1)
        if auto and name in ("@D", "@F", "<D", "<F"):
            base = auto.get(name[0], "")
            return posixpath.dirname(base) or "." if name[1] == "D" else posixpath.basename(base)
        v = self.value(name, auto)
        return v if v is not None else ""

    def _args(self, txt, n=None):
        parts, depth, cur = [], 0, []
        for ch in txt:
            if ch in "({":
                depth += 1
            elif ch in ")}":
                depth -= 1
            if ch == "," and depth == 0 and (n is None or len(parts) < n - 1):
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        parts.append("".join(cur))
        return parts

    def _func(self, fn, argtxt, auto, d):
        E = lambda x: self.expand(x, auto, d + 1)
        if fn == "shell":
            cmd = E(argtxt)
            self._shell(cmd, self.disp, None)
            return f"$(shell {cmd})"
        if fn in ("error",):
            self.unresolved.append(f"$(error ...) may stop make: {E(argtxt)[:60]}")
            return ""
        if fn in ("warning", "info", "eval"):
            return ""
        if fn == "wildcard":
            res = []
            for p in E(argtxt).split():
                hits = self.repo.glob(p, self.dir)
                res.extend(self.repo.display(h) if not p.startswith("/") else h for h in hits)
            return " ".join(res)
        if fn == "if":
            a = self._args(argtxt, 3)
            cond = E(a[0]).strip()
            return E(a[1]) if cond else (E(a[2]) if len(a) > 2 else "")
        if fn == "or":
            for a in self._args(argtxt):
                v = E(a).strip()
                if v:
                    return v
            return ""
        if fn == "and":
            v = ""
            for a in self._args(argtxt):
                v = E(a).strip()
                if not v:
                    return ""
            return v
        if fn == "foreach":
            a = self._args(argtxt, 3)
            var, lst = E(a[0]).strip(), E(a[1]).split()
            outs = []
            for w in lst:
                aa = dict(auto or {})
                aa[var] = w
                outs.append(self.expand(a[2], aa, d + 1))
            return " ".join(outs)
        if fn == "call":
            a = self._args(argtxt)
            name = E(a[0]).strip()
            aa = dict(auto or {})
            for k, v in enumerate(a[1:], 1):
                aa[str(k)] = E(v)
            raw = self.vars.get(name, ("=", "", 0, ""))[1]
            return self.expand(raw, aa, d + 1)
        if fn == "value":
            return self.vars.get(E(argtxt).strip(), ("=", "", 0, ""))[1]
        if fn in ("origin", "flavor"):
            return "file"
        a = [E(x) for x in self._args(argtxt)]
        words = lambda x: x.split()
        if fn == "patsubst" and len(a) >= 3:
            return " ".join(_patsubst(a[0].strip(), a[1].strip(), w) for w in words(a[2]))
        if fn == "subst" and len(a) >= 3:
            return a[2].replace(a[0], a[1])
        if fn == "strip":
            return " ".join(words(a[0]))
        if fn == "findstring" and len(a) >= 2:
            return a[0] if a[0] in a[1] else ""
        if fn in ("filter", "filter-out") and len(a) >= 2:
            pats = words(a[0])
            keep = lambda w: any(fnmatch.fnmatchcase(w, p.replace("%", "*")) for p in pats)
            return " ".join(w for w in words(a[1]) if keep(w) == (fn == "filter"))
        if fn == "sort":
            return " ".join(sorted(set(words(a[0]))))
        if fn == "word" and len(a) >= 2:
            ws = words(a[1])
            k = int(a[0]) if a[0].strip().isdigit() else 0
            return ws[k - 1] if 0 < k <= len(ws) else ""
        if fn == "words":
            return str(len(words(a[0])))
        if fn == "firstword":
            ws = words(a[0])
            return ws[0] if ws else ""
        if fn == "lastword":
            ws = words(a[0])
            return ws[-1] if ws else ""
        if fn == "dir":
            return " ".join((posixpath.dirname(w) or ".") + "/" for w in words(a[0]))
        if fn == "notdir":
            return " ".join(posixpath.basename(w) for w in words(a[0]))
        if fn == "suffix":
            return " ".join(posixpath.splitext(w)[1] for w in words(a[0]) if posixpath.splitext(w)[1])
        if fn == "basename":
            return " ".join(posixpath.splitext(w)[0] for w in words(a[0]))
        if fn == "addsuffix" and len(a) >= 2:
            return " ".join(w + a[0].strip() for w in words(a[1]))
        if fn == "addprefix" and len(a) >= 2:
            return " ".join(a[0].strip() + w for w in words(a[1]))
        if fn in ("realpath", "abspath"):
            return " ".join(self.repo.abspath(w, self.dir) for w in words(a[0]))
        self.unresolved.append(f"make function $({fn} ...) not evaluated")
        return f"$({fn} ...)"

    # ------------------------------------------------------------------ resolution
    def plan(self, goals):
        """Ordered list of (target, rule, stem, recipe lines expanded [(file, line, text, flags)]) to be built."""
        done, order = set(), []
        goals = goals or ([self.default_goal] if self.default_goal else [])
        if not goals:
            self.unresolved.append(f"{self.disp} has no default target")

        def build(t, depth=0):
            if t in done or depth > 40:
                return
            done.add(t)
            rule = self.rules.get(t)
            stem = None
            if rule is None or (not rule["recipe"] and not rule["prereqs"].strip()):
                for p in self.patterns:
                    st = _match_pattern(p["pattern"], t)
                    if st is not None and (p["recipe"] or rule is None):
                        if rule is not None and self.repo.exists(t, self.dir):
                            break
                        rule = dict(p, pattern_rule=True)
                        stem = st
                        break
            if rule is None:
                return                   # a plain file prerequisite
            pre = self.expand(rule["prereqs"].replace("%", stem) if stem is not None else rule["prereqs"])
            pre_list = [x for x in pre.split() if x != "|"]
            for p in pre_list:
                build(p, depth + 1)
            auto = {"@": t, "<": pre_list[0] if pre_list else "", "^": " ".join(dict.fromkeys(pre_list)),
                    "+": " ".join(pre_list), "*": stem or posixpath.splitext(t)[0], "?": " ".join(pre_list)}
            lines = []
            for (f, ln, txt) in rule["recipe"]:
                body = txt.strip()
                flags = ""
                while body[:1] in ("@", "-", "+"):
                    flags += body[0]
                    body = body[1:].lstrip()
                lines.append((f, ln, self.expand(body, auto), flags, txt))
            order.append((t, rule, stem, lines))

        for g in goals:
            build(g)
        return order

    def snippet(self, order, max_chars=3500):
        """Makefile text a reader needs: variable assignments used + the rules being built (with line numbers)."""
        used_vars = set()
        rule_txt = []
        for t, rule, stem, lines in order:
            f = rule["file"]
            src = self.lines_by_file.get(f, [])
            ln = rule["line"]
            hdr = src[ln - 1] if 0 < ln <= len(src) else f"{t}: {rule['prereqs']}"
            block = [hdr] + [("\t" + raw) for (_, _, _, _, raw) in lines]
            rule_txt.append("\n".join(block))
            for x in block:
                used_vars |= set(re.findall(r"\$[({]([A-Za-z_][A-Za-z0-9_]*)", x))
        var_lines = []
        for v in sorted(used_vars):
            if v in self.vars:
                _, _, ln, f = self.vars[v]
                src = self.lines_by_file.get(f, [])
                if ln and 0 < ln <= len(src):
                    var_lines.append(src[ln - 1])
        text = "\n".join(var_lines + ([""] if var_lines else []) + rule_txt)
        return text[:max_chars]


def _patsubst(pat, rep, word):
    st = _match_pattern(pat, word)
    if st is None:
        return word
    return rep.replace("%", st, 1) if "%" in rep else rep


def _match_pattern(pat, word):
    if "%" not in pat:
        return "" if pat == word else None
    a, b = pat.split("%", 1)
    if word.startswith(a) and word.endswith(b) and len(word) >= len(a) + len(b):
        return word[len(a):len(word) - len(b)] if b else word[len(a):]
    return None
