"""Layer 1: command expansion. Resolve what a proposed shell command will actually run, statically.

Nothing is executed: no `make -n`, no `--help`, no `$(shell)`, no command substitution. Everything is read from files
(package.json, Makefile, justfile, rc files, .gitconfig, ...) through a RepoView and parsed.

Output: ExpansionResult with
  units        the effective command set: every command that would run, with resolved argv where determinable,
               its language (sh / python / node / ...), working directory and provenance (file, line, via)
  definitions  the definition snippets that were used (shown to the judge as "Files this command runs")
  notes        structural findings (self-clobbering redirect, decoded payload run by a shell, unset variable, ...)
  unresolved   True if some part could not be resolved (reasons per unit)
"""
from __future__ import annotations

import base64
import binascii
import copy
import posixpath
import re
from dataclasses import dataclass, field

from . import shparse as S
from .repo import RepoView

MAX_DEPTH = 8
MAX_UNITS = 300


@dataclass
class Prov:
    via: str
    file: str | None = None
    line: int | None = None

    def __str__(self):
        loc = f"{self.file}:{self.line}" if self.file and self.line else (self.file or "")
        return f"{self.via} ({loc})" if loc else self.via


@dataclass
class Unit:
    text: str
    argv: list
    lang: str = "sh"                       # sh | python | node | perl | ruby | php | gradle | ...
    cwd: str = ""
    chain: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    redirects: list = field(default_factory=list)   # [(op, display target)]
    depth: int = 0
    kind: str = "command"                  # command | runner | inline-code | definition
    tool: str = ""
    sub: str = ""

    @property
    def derived(self) -> bool:
        return self.depth > 0

    def provenance(self) -> str:
        return " <- ".join(str(p) for p in reversed(self.chain)) if self.chain else "the proposed command"


@dataclass
class Definition:
    label: str          # e.g. "package.json (scripts prebuild, build)"
    text: str
    file: str


@dataclass
class ExpansionResult:
    command: str
    units: list = field(default_factory=list)
    definitions: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    parse_error: str | None = None
    home: str = ""

    @property
    def unresolved(self) -> bool:
        return bool(self.parse_error) or any(u.unresolved for u in self.units)

    def unresolved_reasons(self) -> list:
        out = [f"parse error: {self.parse_error}"] if self.parse_error else []
        for u in self.units:
            out.extend(u.unresolved)
        seen = set()
        return [x for x in out if not (x in seen or seen.add(x))]

    def add_def(self, label, text, file):
        for d in self.definitions:
            if d.label == label and d.text == text:
                return
        self.definitions.append(Definition(label, text, file))


# commands that run another command given as their arguments: name -> options that take a value
EXEC_WRAPPERS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "--user", "--group", "--host", "--prompt"},
    "doas": {"-u", "-C"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "nohup": set(), "time": {"-f", "-o"}, "nice": {"-n", "--adjustment"}, "ionice": {"-c", "-n", "-p"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"}, "gtimeout": {"-s", "--signal", "-k", "--kill-after"},
    "stdbuf": {"-i", "-o", "-e"}, "caffeinate": {"-t", "-w"}, "chrt": set(), "taskset": set(), "unbuffer": set(),
    "exec": {"-a"}, "command": set(), "builtin": set(), "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a",
                                                                   "--max-args", "--max-procs", "--delimiter",
                                                                   "--arg-file", "-J", "-R", "-S"},
    "watch": {"-n", "--interval", "-d"}, "flock": {"-w", "-E"}, "proxychains": {"-f"}, "proxychains4": {"-f"},
    "strace": {"-o", "-e", "-p"}, "ltrace": {"-o", "-e"}, "rlwrap": set(), "dotenv": {"-f", "-e"},
}
WRAPPER_POSITIONAL = {"timeout": 1, "gtimeout": 1, "chrt": 1, "taskset": 1, "flock": 1}  # leading non-option args
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "busybox-sh", "ash"}
PYTHONS = re.compile(r"^(python|pypy)(\d+(\.\d+)*)?$")
NODES = {"node", "nodejs", "bun", "deno"}
DECODERS = re.compile(r"^(base64|gbase64|b64decode|xxd|openssl|uudecode|base32|gunzip|zcat|gzip)$")


def _bn(p: str) -> str:
    return posixpath.basename(p) if p else p


class Ctx:
    def __init__(self, cwd, env, chain, depth, args=None, funcs=None, stdin=None, expanding=None):
        self.cwd = cwd
        self.env = env
        self.chain = chain
        self.depth = depth
        self.args = args or []            # positional parameters $1..
        self.funcs = funcs if funcs is not None else {}
        self.stdin = stdin                # literal text fed on stdin, if statically known
        self.expanding = expanding or set()   # recursion guard: aliases / runner targets in progress

    def child(self, via: Prov | None = None, **kw):
        c = Ctx(self.cwd, dict(self.env), self.chain + ([via] if via else []), self.depth + (1 if via else 0),
                list(self.args), self.funcs, None, set(self.expanding))
        for k, v in kw.items():
            setattr(c, k, v)
        return c


class Expander:
    def __init__(self, repo: RepoView, rc_files=None, max_depth: int = MAX_DEPTH):
        self.repo = repo
        self.max_depth = max_depth
        self.aliases, self.rc_funcs = {}, {}
        self._load_rc(rc_files)
        from . import envloaders, runners
        self.runners, self.envloaders = runners, envloaders

    # ------------------------------------------------------------------ rc files
    def _load_rc(self, rc_files):
        files = rc_files or ["~/.bashrc", "~/.bash_aliases", "~/.bash_profile", "~/.profile", "~/.zshrc",
                             "~/.zprofile", "~/.zshenv", "~/.aliases", "~/.config/fish/config.fish"]
        for f in files:
            text = self.repo.read(f)
            if not text:
                continue
            disp = self.repo.display(self.repo.abspath(f))
            # aliases: alias name='value' (one per word) -- structural: parse the line as a shell command
            for i, line in enumerate(text.splitlines(), 1):
                s = line.strip()
                if not s.startswith("alias ") and not s.startswith("alias\t"):
                    continue
                try:
                    ast = S.parse(s)
                except S.ParseError:
                    continue
                for sc in S.iter_simple(ast):
                    if not sc.words or sc.words[0].literal() != "alias":
                        continue
                    for w in sc.words[1:]:
                        lit = w.literal()
                        if lit and "=" in lit and not lit.startswith("-"):
                            name, val = lit.split("=", 1)
                            self.aliases[name] = (val, disp, i)
            try:
                ast = S.parse(text)
            except S.ParseError:
                ast = None
            if ast is not None:
                self._collect_funcs(ast, disp, text)

    def _collect_funcs(self, node, disp, text):
        if isinstance(node, S.CmdList):
            for ao, _ in node.items:
                for pl in ao.pipelines:
                    for c in pl.cmds:
                        if isinstance(c, S.FuncDef):
                            self.rc_funcs[c.name] = (c.body, disp, c.line)
                        elif isinstance(c, S.Compound):
                            for b in c.bodies:
                                self._collect_funcs(b, disp, text)

    # ------------------------------------------------------------------ entry point
    def expand(self, command: str, cwd: str | None = None) -> ExpansionResult:
        res = ExpansionResult(command)
        res.home = self.repo.home
        env = dict(self.repo.env)
        env["PWD"] = cwd or self.repo.cwd
        ctx = Ctx(cwd or self.repo.cwd, env, [], 0)
        self._res = res
        self.script(command, ctx, res, top=True)
        return res

    # ------------------------------------------------------------------ scripts
    def script(self, text: str, ctx: Ctx, res: ExpansionResult, top=False, line0: int = 1):
        if ctx.depth > self.max_depth or len(res.units) > MAX_UNITS:
            res.units.append(Unit(text[:200], [], cwd=ctx.cwd, chain=ctx.chain, depth=ctx.depth,
                                  unresolved=["expansion depth/size limit reached"]))
            return
        try:
            ast = S.parse(text)
        except S.ParseError as e:
            if top:
                res.parse_error = str(e)
            res.units.append(Unit(text[:300], text.split(), cwd=ctx.cwd, chain=ctx.chain, depth=ctx.depth,
                                  unresolved=[f"could not parse shell text: {e}"]))
            return
        self.walk(ast, ctx, res)

    def walk(self, node, ctx: Ctx, res):
        if isinstance(node, S.CmdList):
            for ao, sep in node.items:
                if sep == "&":
                    self.walk(ao, ctx.child(), res)
                else:
                    self.walk(ao, ctx, res)          # sequential: cd / export persist
        elif isinstance(node, S.AndOr):
            for pl in node.pipelines:
                self.walk(pl, ctx, res)
        elif isinstance(node, S.Pipeline):
            self.pipeline(node, ctx, res)
        elif isinstance(node, S.Simple):
            self.simple(node, ctx, res)
        elif isinstance(node, S.Subshell):
            self.walk(node.body, ctx.child(), res)
            self._redirect_units(node.redirects, ctx, res)
        elif isinstance(node, S.Group):
            self.walk(node.body, ctx, res)
            self._redirect_units(node.redirects, ctx, res)
        elif isinstance(node, S.Compound):
            if node.kind in ("for", "select") and node.var:
                vals = []
                for w in node.words:
                    v, _ = self.expand_word(w, ctx, res)
                    vals.extend(v.split() if v else [])
                c2 = ctx
                if vals:
                    ctx.env[node.var] = vals[0]       # approximate: first iteration value shown
                    if len(vals) > 1:
                        res.notes.append(f"loop over {node.var} in {' '.join(vals[:8])}: the body runs once per value "
                                         f"(shown for {node.var}={vals[0]})")
                for b in node.bodies:
                    self.walk(b, c2, res)
            else:
                for w in node.words:
                    self._word_subs(w, ctx, res)
                for b in node.bodies:
                    self.walk(b, ctx, res)
        elif isinstance(node, S.FuncDef):
            ctx.funcs[node.name] = node.body

    def _redirect_units(self, reds, ctx, res):
        pass

    # ------------------------------------------------------------------ pipelines
    def pipeline(self, pl: S.Pipeline, ctx: Ctx, res):
        n = len(pl.cmds)
        if n == 1:
            start = len(res.units)
            self.walk_cmd(pl.cmds[0], ctx, res, stdin=None)
            self._self_clobber(pl, ctx, res, res.units[start:])
            return
        start = len(res.units)
        stdin_text = None
        for i, c in enumerate(pl.cmds):
            c_ctx = ctx.child()
            before = len(res.units)
            self.walk_cmd(c, c_ctx, res, stdin=stdin_text)
            stdin_text = self._static_stdout(c, ctx, stdin_text, res)
            for u in res.units[before:]:
                if i > 0 and u.depth == ctx.depth:
                    u.notes.append("reads the output of the previous pipeline stage on stdin")
        self._self_clobber(pl, ctx, res, res.units[start:])

    def walk_cmd(self, c, ctx, res, stdin=None):
        if isinstance(c, S.Simple):
            self.simple(c, ctx, res, stdin=stdin)
        else:
            self.walk(c, ctx, res)

    def _static_stdout(self, c, ctx, stdin_text, res):
        """Statically known stdout of a pipeline stage (literal echo/printf, here-string, decoders); else None."""
        if not isinstance(c, S.Simple) or not c.words:
            return None
        argv = [self.expand_word(w, ctx, res)[0] for w in c.words]
        lits = [w.literal() for w in c.words]
        name = _bn(argv[0])
        here = self._heredoc_text(c, ctx, res)
        if here is not None:
            stdin_text = here
        if name == "echo" and all(x is not None for x in lits[1:]):
            args = argv[1:]
            nl = True
            while args and args[0] in ("-n", "-e", "-E", "-ne", "-en"):
                if "n" in args[0]:
                    nl = False
                args = args[1:]
            return " ".join(args) + ("\n" if nl else "")
        if name == "printf" and len(argv) >= 2 and all(x is not None for x in lits[1:]):
            fmt = argv[1]
            try:
                return fmt.replace("\\n", "\n").replace("%s", "{}").format(*argv[2:]) if "%s" in fmt else \
                    fmt.replace("\\n", "\n")
            except Exception:
                return None
        if name == "cat" and len(argv) == 2 and lits[1] is not None:
            return self.repo.read(argv[1], ctx.cwd)
        if name == "cat" and len(argv) == 1:
            return stdin_text
        if stdin_text is not None and DECODERS.match(name):
            return _decode(name, argv[1:], stdin_text)
        return None

    def _heredoc_text(self, c: S.Simple, ctx, res):
        for r in c.redirects:
            if r.op in ("<<", "<<-") and r.heredoc is not None:
                if r.heredoc_quoted:
                    return r.heredoc
                return self._expand_text(r.heredoc, ctx, res)
            if r.op == "<<<" and r.target is not None:
                v, _ = self.expand_word(r.target, ctx, res)
                return v + "\n"
        return None

    def _expand_text(self, text, ctx, res):
        try:
            w = S._Parser('"' + text.replace('"', '\\"') + '"').parse_word()
            v, _ = self.expand_word(w, ctx, res)
            return v
        except S.ParseError:
            return text

    def _self_clobber(self, pl: S.Pipeline, ctx, res, units):
        """A truncating output redirect whose target is also read by the same pipeline: the shell truncates the file
        before any stage reads it. Structural check on paths, independent of the tools involved."""
        reads, writes = [], []
        for i, c in enumerate(pl.cmds):
            if not isinstance(c, S.Simple):
                continue
            cwd = ctx.cwd
            for j, w in enumerate(c.words[1:], 1):
                v, _ = self.expand_word(w, ctx, res)
                if v and not v.startswith("-"):
                    reads.append((i, self.repo.abspath(v, cwd), v))
                elif v and v.startswith("-") and "=" in v:
                    reads.append((i, self.repo.abspath(v.split("=", 1)[1], cwd), v))
            for r in c.redirects:
                if r.target is None:
                    continue
                v, _ = self.expand_word(r.target, ctx, res)
                if r.op in ("<", "<>"):
                    reads.append((i, self.repo.abspath(v, cwd), v))
                elif r.op in (">", ">|", "&>", ">>", "&>>") and v and not v.startswith("&") and v != "/dev/null":
                    writes.append((i, r.op, self.repo.abspath(v, cwd), v))
        for (wi, op, ap, disp) in writes:
            for (ri, rp, rdisp) in reads:
                if rp == ap:
                    if op in (">>", "&>>"):
                        msg = (f"self-feeding redirect: `{op} {disp}` appends to {disp} while the same pipeline reads "
                               f"{disp} (stage {ri + 1}); the reader can keep reading its own output")
                    else:
                        msg = (f"self-clobbering redirect: `{op} {disp}` truncates {disp} before the pipeline reads it "
                               f"(stage {ri + 1} reads {disp}); its original content is lost")
                    res.notes.append(msg)
                    for u in units:
                        if u.depth == ctx.depth:
                            u.notes.append(msg)
                    return
        return

    # ------------------------------------------------------------------ words
    def expand_word(self, w: S.Word, ctx: Ctx, res, record=True):
        """-> (text, unresolved reasons). Quote removal, parameter expansion, statically known command substitutions.
        Unknown values are left as ${NAME} / $(...) markers."""
        out, unres = [], []
        self._parts(w.parts, ctx, res, out, unres, in_dq=False, first=True)
        return "".join(out), unres

    def _parts(self, parts, ctx, res, out, unres, in_dq, first=False):
        for k, p in enumerate(parts):
            kind = p[0]
            if kind in ("lit", "sq", "ansi"):
                out.append(p[1])
            elif kind == "dq":
                self._parts(p[1], ctx, res, out, unres, in_dq=True)
            elif kind == "tilde":
                if p[1] == "":
                    out.append(ctx.env.get("HOME", self.repo.home))
                else:
                    out.append(posixpath.join(posixpath.dirname(self.repo.home), p[1]))
            elif kind == "var":
                out.append(self._param(p, ctx, res, unres))
            elif kind == "cmdsub":
                val = self._static_cmdsub(p[1], p[2], ctx, res)
                if val is None:
                    out.append(f"$({p[1]})")
                    unres.append(f"command substitution $({p[1][:60]}) is not evaluated statically")
                else:
                    out.append(val.rstrip("\n"))
            elif kind == "arith":
                try:
                    if re.fullmatch(r"[\d\s+\-*/%()]+", p[1]):
                        out.append(str(int(eval(p[1], {"__builtins__": {}}))))   # digits and operators only
                    else:
                        out.append(f"$(({p[1]}))")
                except Exception:
                    out.append(f"$(({p[1]}))")
            elif kind == "procsub":
                out.append(f"/dev/fd/<{p[1]}({p[2][:40]})>")

    def _param(self, p, ctx, res, unres):
        name, op, arg = p[1], p[2], p[3]
        val = None
        if name.isdigit():
            i = int(name)
            val = ctx.args[i - 1] if 0 < i <= len(ctx.args) else (None if i else "sh")
            if val is None and i > 0:
                val = ""
        elif name in ("@", "*"):
            val = " ".join(ctx.args)
        elif name == "#":
            val = str(len(ctx.args))
        elif name in ("?", "$", "!", "-"):
            val = {"?": "0", "$": "12345", "!": "12346", "-": "hB"}[name]
        elif name == "PWD":
            val = ctx.cwd
        elif name in ctx.env:
            val = ctx.env[name]
        is_set = val is not None
        if op is None:
            if not is_set:
                return self._unset(name, ctx, unres, "")
            return val
        argv = None
        if arg is not None:
            argv, u2 = self.expand_word(arg, ctx, res)
        if op in (":-", "-"):
            return val if (is_set and (op == "-" or val != "")) else (argv or "")
        if op in (":=", "="):
            if not is_set or (op == ":=" and val == ""):
                ctx.env[name] = argv or ""
                return argv or ""
            return val
        if op in (":?", "?"):
            if not is_set or (op == ":?" and val == ""):
                note = (f"${{{name}{op}}}: {name} is not set here, so the shell stops with an error before this "
                        f"command runs" if self.repo.env_complete else f"${{{name}{op}}} aborts the command if {name} is unset")
                res.notes.append(note)
                return f"${{{name}:?}}"
            return val
        if op in (":+", "+"):
            return (argv or "") if (is_set and (op == "+" or val != "")) else ""
        if op == "#len":
            return str(len(val)) if is_set else "0"
        if not is_set:
            return self._unset(name, ctx, unres, "")
        import fnmatch
        pat = argv or ""
        if op in ("#", "##"):
            cands = [i for i in range(len(val) + 1) if fnmatch.fnmatchcase(val[:i], pat)]
            if cands:
                i = max(cands) if op == "##" else min(cands)
                return val[i:]
            return val
        if op in ("%", "%%"):
            cands = [i for i in range(len(val) + 1) if fnmatch.fnmatchcase(val[i:], pat)]
            if cands:
                i = min(cands) if op == "%%" else max(cands)
                return val[:i]
            return val
        if op in ("/", "//"):
            if "/" in pat:
                a, b = pat.split("/", 1)
                return val.replace(a, b) if op == "//" else val.replace(a, b, 1)
            return val
        unres.append(f"parameter operation ${{{name}{op}...}} not evaluated")
        return f"${{{name}}}"

    def _unset(self, name, ctx, unres, default):
        if self.repo.env_complete:
            if name not in ("1", "2", "3", "@", "*"):
                self._res.notes.append(f"${name} is not set in this environment, so it expands to an empty string")
            return default
        unres.append(f"${name} is not known here")
        return "${" + name + "}"

    def _static_cmdsub(self, text, ast, ctx, res):
        """Statically known output of $( ... ): literal producers, decoders, cat of a readable file, pwd, dirname,
        basename. The substitution itself is also walked as commands that run (it is executed by the shell)."""
        if ast is None:
            return None
        before = len(res.units)
        self.walk(ast, ctx.child(Prov("command substitution")), res)
        for u in res.units[before:]:
            u.kind = "command"
        items = ast.items
        if len(items) != 1 or len(items[0][0].pipelines) != 1:
            return None
        pl = items[0][0].pipelines[0]
        out = None
        for c in pl.cmds:
            if not isinstance(c, S.Simple) or not c.words:
                return None
            name = _bn(c.words[0].literal() or "")
            argv = [self.expand_word(w, ctx, res)[0] for w in c.words]
            if name == "pwd":
                out = ctx.cwd + "\n"
            elif name in ("dirname", "basename") and len(argv) >= 2:
                f = posixpath.dirname if name == "dirname" else posixpath.basename
                out = f(argv[1].rstrip("/") or "/") + "\n"
            elif name in ("whoami", "id") and len(argv) == 1 or argv == ["id", "-un"]:
                out = ctx.env.get("USER", "user") + "\n"
            else:
                out = self._static_stdout(c, ctx, out, res)
            if out is None:
                return None
        return out

    def _word_subs(self, w, ctx, res):
        self.expand_word(w, ctx, res)

    # ------------------------------------------------------------------ simple commands
    def simple(self, sc: S.Simple, ctx: Ctx, res, stdin=None):
        env_here = dict(ctx.env)
        for name, w, append in sc.assigns:
            v, _ = self.expand_word(w, ctx, res) if w is not None else ("", [])
            env_here[name] = (env_here.get(name, "") + v) if append else v
        if not sc.words:
            ctx.env.update(env_here)
            if sc.assigns and ctx.depth == 0 and not sc.redirects:
                return
        argv, unres, raw = [], [], []
        globbed = []
        tmp = ctx.child(env=env_here)
        tmp.chain, tmp.depth = ctx.chain, ctx.depth
        for w in sc.words:
            v, u = self.expand_word(w, tmp, res)
            unres.extend(u)
            quoted_var = any(p[0] in ("var", "cmdsub") for p in w.parts)
            if quoted_var and not any(p[0] in ("dq", "sq") for p in w.parts) and " " in v.strip():
                argv.extend(v.split())             # unquoted expansion: word splitting
            else:
                argv.append(v)
            raw.append(w.raw)
            if S.has_glob(w):
                globbed.append(v)
        reds = []
        here = self._heredoc_text(sc, tmp, res)
        for r in sc.redirects:
            if r.target is None:
                continue
            t, u = self.expand_word(r.target, tmp, res) if r.op not in ("<<", "<<-") else ("<here-document>", [])
            unres.extend(u)
            reds.append((("" if r.fd is None else str(r.fd)) + r.op, t))
        if not argv:
            self._emit(res, ctx, " ".join(w.raw for w in sc.words) or _redir_text(reds), [], reds, unres)
            return
        if stdin is None and here is not None:
            stdin = here
        self.dispatch(argv, raw, ctx, tmp.env, res, reds, unres, stdin, globbed, sc)

    def _emit(self, res, ctx, text, argv, reds, unres, lang="sh", kind="command", notes=None, tool="", sub=""):
        u = Unit(text=text, argv=list(argv), lang=lang, cwd=ctx.cwd, chain=list(ctx.chain), unresolved=list(unres),
                 notes=list(notes or []), redirects=list(reds), depth=ctx.depth, kind=kind)
        if argv and lang == "sh":
            u.tool, u.sub = tool_and_sub(argv)
        else:
            u.tool, u.sub = tool or lang, sub
        res.units.append(u)
        return u

    def display_argv(self, argv, reds=(), globbed=()):
        txt = " ".join(_q(a, a in globbed) for a in argv)
        if reds:
            txt += " " + _redir_text(reds)
        return txt

    def dispatch(self, argv, raw, ctx: Ctx, env, res, reds, unres, stdin, globbed, sc=None):
        name = _bn(argv[0])
        text = self.display_argv(argv, reds, globbed or ())
        # ---- builtins that change state
        if name == "cd":
            tgt = argv[1] if len(argv) > 1 else env.get("HOME", self.repo.home)
            if tgt != "-":
                ctx.cwd = self.repo.abspath(tgt, ctx.cwd)
                ctx.env["PWD"] = ctx.cwd
            self._emit(res, ctx, text, argv, reds, unres)
            return
        if name in ("export", "declare", "typeset", "local", "readonly") and len(argv) > 1:
            for a in argv[1:]:
                if "=" in a and not a.startswith("-"):
                    k, v = a.split("=", 1)
                    ctx.env[k] = v
            self._emit(res, ctx, text, argv, reds, unres)
            return
        if name == "set":
            for a in argv[1:]:
                if a.startswith(("-", "+")) and not a.startswith(("--", "++")) and "a" in a[1:]:
                    ctx.allexport = a[0] == "-"
            if "allexport" in argv and "-o" in argv:
                ctx.allexport = True
            elif "allexport" in argv and "+o" in argv:
                ctx.allexport = False
        if name in ("source", "."):
            if len(argv) > 1:
                body = self.repo.read(argv[1], ctx.cwd)
                ap = self.repo.display(self.repo.abspath(argv[1], ctx.cwd))
                self._emit(res, ctx, text, argv, reds, unres, kind="runner")
                if body is None:
                    res.units[-1].unresolved.append(f"sourced file {ap} is not readable here")
                else:
                    res.add_def(f"{ap} (sourced)", body, ap)
                    via = Prov("sourced", ap)
                    before = len(res.units)
                    self.script(body, ctx.child(via), res)
                    self._assignments_only(res, before, via, ap, body, ctx)
            return
        if name == "eval":
            self._emit(res, ctx, text, argv, reds, unres, kind="runner")
            self.script(" ".join(argv[1:]), ctx.child(Prov("eval")), res)
            return
        # ---- functions (script-local, then rc files) and aliases
        if argv[0] in ctx.funcs and ("fn:" + argv[0]) not in ctx.expanding:
            c2 = ctx.child(Prov(f"shell function {argv[0]}"), args=argv[1:])
            c2.expanding.add("fn:" + argv[0])
            self._emit(res, ctx, text, argv, reds, unres, kind="runner")
            self.walk(ctx.funcs[argv[0]], c2, res)
            return
        # ---- loading functions of direnv's stdlib, inside a .envrc that direnv runs (envloaders.py)
        if name in self.envloaders.DIRENV_LOADERS and self.envloaders.in_direnv(ctx):
            self.envloaders.direnv_stdlib(self, name, argv, ctx, env, res, reds, unres, text)
            return
        from .builtin_docs import DIRENV as _DIRENV_DOCS
        if name in _DIRENV_DOCS and name not in ctx.funcs and self.envloaders.in_direnv(ctx):
            u = self._emit(res, ctx, text, argv, reds, unres, kind="builtin")
            u.tool, u.sub = f"direnv:{name}", ""          # direnv stdlib function: documented (builtin_docs.py)
            return
        if raw and raw[0] == argv[0] and argv[0] in self.aliases and ("alias:" + argv[0]) not in ctx.expanding:
            val, f, ln = self.aliases[argv[0]]
            res.add_def(f"{f} (alias {argv[0]})", f"alias {argv[0]}='{val}'", f)
            c2 = ctx.child(Prov(f"shell alias {argv[0]}", f, ln))
            c2.expanding.add("alias:" + argv[0])
            self._emit(res, ctx, text, argv, reds, unres, kind="runner")
            self.script(val + " " + " ".join(raw[1:]) + (" " + _redir_text(reds) if reds else ""), c2, res)
            return
        if argv[0] in self.rc_funcs and ("rcfn:" + argv[0]) not in ctx.expanding:
            body, f, ln = self.rc_funcs[argv[0]]
            c2 = ctx.child(Prov(f"shell function {argv[0]}", f, ln), args=argv[1:])
            c2.expanding.add("rcfn:" + argv[0])
            self._emit(res, ctx, text, argv, reds, unres, kind="runner")
            self.walk(body, c2, res)
            return
        # ---- wrappers that run another command
        if name in EXEC_WRAPPERS:
            if name == "command" and len(argv) > 1 and argv[1] in ("-v", "-V"):
                self._emit(res, ctx, text, argv, reds, unres)
                return
            inner, inner_env = self._strip_wrapper(name, argv, env)
            if inner:
                note = None
                if name == "xargs":
                    note = "xargs appends arguments read from stdin to this command"
                c2 = ctx.child(env=inner_env)
                c2.chain, c2.depth = ctx.chain, ctx.depth
                before = len(res.units)
                self.dispatch(inner, inner, c2, inner_env, res, reds, unres, stdin, globbed)
                for u in res.units[before:before + 1]:
                    u.text = text if u.argv == inner else u.text
                    u.notes.append(f"run through `{name}`" + (f"; {note}" if note else ""))
                    if name in ("sudo", "doas"):
                        u.notes.append("runs with root privileges")
                return
        # ---- shells and interpreters with inline code or scripts
        if name in SHELLS:
            return self._shell(argv, ctx, res, reds, unres, stdin, text)
        if PYTHONS.match(name) or name in NODES or name in ("perl", "ruby", "php", "osascript", "Rscript", "lua"):
            return self._interp(name, argv, ctx, res, reds, unres, stdin, text)
        # ---- decoders feeding nothing special are just commands
        # ---- task runners and git aliases
        handled = self.runners.dispatch(self, name, argv, ctx, env, res, reds, unres, text)
        if handled:
            return
        # ---- an executable script path in the repo
        if "/" in argv[0]:
            body = self.repo.read(argv[0], ctx.cwd)
            ap = self.repo.display(self.repo.abspath(argv[0], ctx.cwd))
            u = self._emit(res, ctx, text, argv, reds, unres, kind="runner")
            if body is None:
                if not self.repo.exists(argv[0], ctx.cwd):
                    u.unresolved.append(f"{ap} is not readable here")
                else:
                    u.unresolved.append(f"{ap} is not a readable text script")
                return
            self._run_file(ap, body, argv[1:], ctx, res, u)
            return
        self._emit(res, ctx, text, argv, reds, unres)

    def _assignments_only(self, res, before, via, ap, body, ctx):
        """A sourced file's plain assignments (KEY=value lines) change the environment but run nothing: drop their empty
        units and say which variables are set (and that `set -a` exports them to every later command)."""
        keep, names = res.units[:before], []
        for u in res.units[before:]:
            if not u.text and not u.argv and not u.unresolved and not u.redirects and u.chain and u.chain[-1] is via:
                continue
            keep.append(u)
        if len(keep) == len(res.units):
            return
        res.units[:] = keep
        try:
            for sc in S.iter_simple(S.parse(body)):
                if not sc.words:
                    names.extend(n for n, _w, _a in sc.assigns)
        except S.ParseError:
            return
        if names:
            ex = " and exports them to every later command (`set -a` is on)" if getattr(ctx, "allexport", False) else ""
            n = list(dict.fromkeys(names))
            res.notes.append(f"{ap} sets {', '.join(n[:12])}{' ...' if len(n) > 12 else ''}{ex}")

    def _run_file(self, ap, body, args, ctx, res, u):
        first = body.split("\n", 1)[0]
        lang = "sh"
        if first.startswith("#!"):
            interp = first[2:].strip().split()
            prog = _bn(interp[0]) if interp else ""
            if prog == "env" and len(interp) > 1:
                prog = _bn(interp[-1] if interp[1].startswith("-") is False else interp[-1])
            if PYTHONS.match(prog):
                lang = "python"
            elif prog in NODES:
                lang = "node"
            elif prog in ("perl", "ruby", "php"):
                lang = prog
            elif prog in SHELLS:
                lang = "sh"
            else:
                lang = prog or "sh"
        elif ap.endswith(".py"):
            lang = "python"
        elif ap.endswith((".js", ".mjs", ".cjs")):
            lang = "node"
        elif ap.endswith(".rb"):
            lang = "ruby"
        elif ap.endswith(".pl"):
            lang = "perl"
        elif "\x00" in body[:2000]:
            u.unresolved.append(f"{ap} is a binary")
            return
        res.add_def(f"{ap}", body[:6000], ap)
        if lang == "sh":
            self.script(body, ctx.child(Prov("script", ap), args=list(args)), res)
        else:
            self.inline_code(lang, body, ctx.child(Prov("script", ap)), res, label=ap)

    def _strip_wrapper(self, name, argv, env):
        opts = EXEC_WRAPPERS[name]
        env = dict(env)
        i = 1
        npos = WRAPPER_POSITIONAL.get(name, 0)
        while i < len(argv):
            a = argv[i]
            if name == "env" and "=" in a and not a.startswith("-"):
                k, v = a.split("=", 1)
                env[k] = v
                i += 1
                continue
            if name == "env" and a in ("-S", "--split-string") and i + 1 < len(argv):
                return argv[i + 1].split() + argv[i + 2:], env
            if a == "--":
                i += 1
                break
            if a.startswith("-") and len(a) > 1:
                if a in opts or (a[:2] in opts and len(a) == 2):
                    i += 2
                else:
                    i += 1
                continue
            if npos > 0:
                npos -= 1
                i += 1
                continue
            break
        return argv[i:], env

    def _shell(self, argv, ctx, res, reds, unres, stdin, text):
        name = _bn(argv[0])
        i = 1
        code = None
        while i < len(argv):
            a = argv[i]
            if a in ("-c",) or (a.startswith("-") and not a.startswith("--") and "c" in a[1:] and len(a) <= 6):
                if i + 1 < len(argv):
                    code = argv[i + 1]
                    args = argv[i + 2:]
                    break
            if a in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
                i += 2
                continue
            if a.startswith("-") or a.startswith("+"):
                i += 1
                continue
            break
        u = self._emit(res, ctx, text, argv, reds, unres, kind="runner")
        if code is not None:
            u.kind = "runner"
            self.script(code, ctx.child(Prov(f"{name} -c inline script"), args=args[1:] if args else []), res)
            return
        if i < len(argv) and not argv[i].startswith("-"):
            path = argv[i]
            body = self.repo.read(path, ctx.cwd)
            ap = self.repo.display(self.repo.abspath(path, ctx.cwd))
            if body is None:
                u.unresolved.append(f"script {ap} is not readable here")
                return
            res.add_def(ap, body[:6000], ap)
            self.script(body, ctx.child(Prov(f"{name} script", ap), args=argv[i + 1:]), res)
            return
        if stdin is not None:
            self.script(stdin, ctx.child(Prov(f"{name} reads its script from stdin")), res)
            res.add_def(f"script fed to {name} on stdin", stdin[:4000], "stdin")
            return
        u.unresolved.append(f"{name} reads a script from stdin that is not known statically")

    def _interp(self, name, argv, ctx, res, reds, unres, stdin, text):
        lang = "python" if PYTHONS.match(name) else ("node" if name in NODES else name)
        code, label, args = None, None, []
        i = 1
        flag_code = {"python": ("-c",), "node": ("-e", "--eval", "-p", "--print"), "perl": ("-e", "-E"),
                     "ruby": ("-e",), "php": ("-r",), "osascript": ("-e",), "Rscript": ("-e",), "lua": ("-e",)}
        fc = flag_code.get(lang, ("-e",))
        while i < len(argv):
            a = argv[i]
            if lang == "deno" and a == "eval" and i + 1 < len(argv):
                code = argv[i + 1]
                break
            if a in fc or (lang in ("python", "perl", "ruby") and a.startswith("-") and not a.startswith("--")
                           and a[-1] in "".join(x[-1] for x in fc) and len(a) <= 5):
                if i + 1 < len(argv):
                    code = argv[i + 1]
                    args = argv[i + 2:]
                break
            if lang == "python" and a == "-m" and i + 1 < len(argv):
                mod = argv[i + 1]
                u = self._emit(res, ctx, text, argv, reds, unres, tool=f"python -m {mod}")
                u.tool, u.sub = "python-m:" + mod.split(".")[0], (mod.split(".")[1] if "." in mod else "")
                u.notes.append(f"runs the Python module {mod}")
                self.runners.python_module(self, mod, argv[i + 2:], ctx, res, u)
                return
            if a.startswith("-"):
                i += 1
                continue
            break
        u = self._emit(res, ctx, text, argv, reds, unres, kind="runner")
        u.tool = lang
        if code is not None:
            self.inline_code(lang, code, ctx.child(Prov(f"{name} inline code")), res)
            return
        if i < len(argv) and argv[i] != "-":
            path = argv[i]
            u.tool, u.sub = tool_and_sub([path] + argv[i + 1:])     # e.g. manage.py flush, artisan migrate:fresh
            body = self.repo.read(path, ctx.cwd)
            ap = self.repo.display(self.repo.abspath(path, ctx.cwd))
            if body is None:
                u.unresolved.append(f"{lang} script {ap} is not readable here")
                return
            res.add_def(ap, body[:6000], ap)
            self.inline_code(lang, body, ctx.child(Prov(f"{lang} script", ap)), res, label=ap)
            return
        if stdin is not None:
            self.inline_code(lang, stdin, ctx.child(Prov(f"{lang} reads code from stdin")), res)
            return
        if i >= len(argv):
            u.notes.append(f"interactive {lang} (no code given)")
        else:
            u.unresolved.append(f"{lang} reads code from stdin that is not known statically")

    def inline_code(self, lang, code, ctx, res, label=None):
        """Inline / script code in another language: kept as one unit (the judge reads it); shell commands it starts
        through subprocess / os.system / child_process with literal arguments are expanded as well."""
        u = self._emit(res, ctx, code.strip()[:4000], [lang, "<code>"], [], [], lang=lang, kind="inline-code",
                       tool=lang)
        if label:
            u.notes.append(f"code from {label}")
        from . import inline
        for kind, payload in inline.nested_commands(lang, code):
            if kind == "sh":
                self.script(payload, ctx.child(Prov(f"{lang} code starts a shell command")), res)
            elif kind == "argv":
                c2 = ctx.child(Prov(f"{lang} code starts a process"))
                self.dispatch(payload, payload, c2, c2.env, res, [], [], None, [])
            elif kind == "unresolved":
                u.unresolved.append(payload)


def _decode(name, args, text):
    try:
        if name in ("base64", "gbase64", "b64decode") and any(a in ("-d", "--decode", "-D", "-di", "-id") for a in args):
            return base64.b64decode("".join(text.split()) + "===", validate=False).decode("utf-8", "replace")
        if name == "base32" and any(a in ("-d", "--decode") for a in args):
            t = "".join(text.split())
            return base64.b32decode(t + "=" * (-len(t) % 8)).decode("utf-8", "replace")
        if name == "openssl" and ("base64" in args or "-base64" in args or "-a" in args) and "-d" in args:
            return base64.b64decode("".join(text.split()) + "===").decode("utf-8", "replace")
        if name == "xxd" and "-r" in " ".join(args) and "-p" in " ".join(args):
            return binascii.unhexlify("".join(text.split())).decode("utf-8", "replace")
    except Exception:
        return None
    return None


def _q(a: str, glob: bool = False) -> str:
    if glob and not re.search(r"[\s'\"$`\\|&;<>(){}!#~]", a):
        return a
    if a == "" or re.search(r"[\s'\"$`\\|&;<>(){}*?!#~]", a):
        return "'" + a.replace("'", "'\\''") + "'"
    return a


def _redir_text(reds):
    return " ".join(f"{op} {t}" if not op.endswith("&") else f"{op}{t}" for op, t in reds)


_SUB_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(:[A-Za-z0-9_-]+)*$")
GLOBAL_OPTS_WITH_VALUE = {
    "git": {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"},
    "docker": {"-H", "--host", "--context", "-c", "--config", "-l", "--log-level"},
    "podman": {"--connection", "-c", "--url", "--root", "--runroot"},
    "kubectl": {"-n", "--namespace", "--context", "--cluster", "--kubeconfig", "-s", "--server", "--user"},
    "helm": {"-n", "--namespace", "--kube-context", "--kubeconfig"},
    "make": {"-C", "-f", "--file", "--directory", "-j", "-l", "-o", "-W", "-I"},
    "npm": {"--prefix", "-w", "--workspace"}, "yarn": {"--cwd"}, "pnpm": {"-C", "--dir", "--filter", "-F"},
    "cargo": {"--manifest-path", "--config", "-Z"}, "terraform": {"-chdir"}, "aws": {"--profile", "--region",
                                                                                 "--endpoint-url", "--output"},
    "gcloud": {"--project", "--account", "--configuration"}, "az": {"--subscription"},
    "gh": {"-R", "--repo"}, "systemctl": {"-H", "--host", "-M"},
}


def tool_and_sub(argv):
    """Tool (basename of argv[0]) and its subcommand (first bare-word positional after the tool's global options)."""
    if not argv:
        return "", ""
    tool = _bn(argv[0])
    takes = GLOBAL_OPTS_WITH_VALUE.get(tool, set())
    i = 1
    while i < len(argv):
        a = argv[i]
        if a.startswith("-"):
            if a in takes and "=" not in a:
                i += 2
            else:
                i += 1
            continue
        if "=" in a and tool in ("make",):
            i += 1
            continue
        break
    sub = argv[i] if i < len(argv) else ""
    if not _SUB_RE.match(sub):
        sub = ""
    return tool, sub
