"""Environment loaders: tools that run repository files when a directory is entered, trusted or prepared.

  direnv   `direnv allow|permit|grant|edit [PATH]`, `reload`, `export SHELL`, `exec DIR CMD`: the .envrc runs (now, and for
           allow on every later entry into the directory). Inside .envrc the loading functions of direnv's stdlib are
           followed structurally: source_env / source_env_if_exists / source_up / source_up_if_exists (more .envrc-style
           files), dotenv / dotenv_if_exists (variables only), source_url (a downloaded script), and use NAME / layout NAME
           (the functions use_NAME / layout_NAME: from .envrc itself, the user's direnvrc / lib files, or direnv's own
           built-in set, which is named but not shown).
  mise     `mise run|r TASK` and `mise TASK` (tasks from [tasks] tables and task directories, with depends / depends_post),
           `mise exec|x ... -- CMD`, `mise install|i`, `mise use`, `mise trust`, `mise watch`, `mise plugins install`:
           tasks, [hooks], [env] _.source scripts and exec(...) templates.
  asdf     `asdf install` (each plugin's bin/download and bin/install scripts), `asdf plugin add NAME [URL]`,
           `asdf exec CMD`.
Nothing is executed. Every file that is used is recorded as a definition with its path; each command keeps its file
and line as provenance. Code that would run but cannot be read is flagged unresolved (the L3 hidden-code floor).
"""
from __future__ import annotations

import posixpath
import re
import shlex

try:
    import tomllib
except ImportError:            # pragma: no cover
    tomllib = None

from . import shparse as S
from .expand import Prov, _bn

DIRENV_VIA = "direnv runs .envrc"
DIRENV_LOADERS = {"source_env", "source_env_if_exists", "source_up", "source_up_if_exists", "source_url", "dotenv",
                  "dotenv_if_exists", "use", "layout"}
# use_* / layout_* functions that ship inside direnv itself (its stdlib, not repository code)
DIRENV_BUILTIN = {
    "layout_anaconda", "layout_go", "layout_julia", "layout_node", "layout_perl", "layout_php", "layout_pipenv",
    "layout_pyenv", "layout_python", "layout_python2", "layout_python3", "layout_ruby", "layout_pdm", "layout_poetry",
    "layout_uv", "use_guix", "use_julia", "use_nix", "use_flake", "use_node", "use_nodenv", "use_rbenv", "use_vim",
}
DIRENV_RC = ["~/.config/direnv/direnvrc", "~/.direnvrc"]
DIRENV_LIB = "~/.config/direnv/lib/*.sh"

MISE_CONFIGS = ["mise.local.toml", ".mise.local.toml", "mise.toml", ".mise.toml", "mise/config.toml",
                ".mise/config.toml", ".config/mise.toml", ".config/mise/config.toml"]
MISE_GLOBAL = ["~/.config/mise/config.toml"]
MISE_TASK_DIRS = ["mise-tasks", ".mise-tasks", "mise/tasks", ".mise/tasks", ".config/mise/tasks"]
MISE_SUBCOMMANDS = {
    "activate", "alias", "backends", "bin-paths", "cache", "completion", "config", "deactivate", "doctor", "en", "env",
    "exec", "x", "fmt", "generate", "implode", "install", "i", "install-into", "latest", "link", "ln", "list", "ls",
    "ls-remote", "outdated", "plugins", "plugin", "p", "prune", "registry", "reshim", "run", "r", "search", "self-update",
    "set", "settings", "shell", "sh", "sync", "tasks", "t", "test-tool", "tool", "tool-stub", "trust", "uninstall",
    "unset", "unuse", "upgrade", "up", "usage", "use", "u", "version", "watch", "w", "where", "which", "help", "mcp",
}
MISE_HOOKS_ON_ENTRY = ("enter", "cd", "leave")
EXEC_TEMPLATE = re.compile(r"""exec\(\s*command\s*=\s*(?P<q>["'])(?P<cmd>.*?)(?P=q)""")

ASDF_PLUGIN_SCRIPTS = ("bin/download", "bin/install", "bin/post-plugin-add")


# ---------------------------------------------------------------------------------------------------------- helpers
def _first_line(ao):
    try:
        return ao.pipelines[0].cmds[0].line or None
    except (AttributeError, IndexError):
        return None


def walk_file(exp, body, ctx, res, via, disp, cwd, args=None):
    """Walk a shell file top-level item by item, so every command keeps its own file:line provenance. Shell state
    (cd, variables, functions) carries from one line to the next, as when the file runs."""
    base = ctx.child()
    base.cwd = cwd
    if args is not None:
        base.args = list(args)
    try:
        tree = S.parse(body)
    except S.ParseError as e:
        c2 = base.child(Prov(via, disp, None))
        exp._emit(res, c2, body[:300], [], [], [f"could not parse {disp} as shell: {e}"])
        return
    for ao, _sep in tree.items:
        c2 = base.child(Prov(via, disp, _first_line(ao)))
        exp.walk(ao, c2, res)
        base.env.update(c2.env)
        base.cwd = c2.cwd


def in_direnv(ctx):
    return any(p.via == DIRENV_VIA for p in ctx.chain)


def _note(res, text):
    if text not in res.notes:
        res.notes.append(text)


# ---------------------------------------------------------------------------------------------------------- direnv
def _envrc_for(exp, target, cwd):
    """The .envrc a direnv command acts on: PATH (a file, or a directory's .envrc) or the nearest one upwards."""
    if target:
        ap = exp.repo.abspath(target, cwd)
        return posixpath.join(ap, ".envrc") if exp.repo.isdir(ap) else ap
    d, n = exp.repo.find_up([".envrc"], cwd)
    return posixpath.join(d, n) if d else None


def _load_envrc(exp, path, ctx, res, unit, via_note, optional=False):
    if path is None:
        unit.notes.append("no .envrc found from this directory upwards; direnv has nothing to run")
        return
    disp = exp.repo.display(path)
    body = exp.repo.read(path)
    if body is None:
        if exp.repo.exists(path):
            unit.unresolved.append(f"{disp} would run but is not readable here")
        elif not optional:
            unit.notes.append(f"{disp} does not exist; direnv has nothing to run")
        return
    key = "envrc:" + path
    if key in ctx.expanding:
        return
    res.add_def(f"{disp} (direnv)", body[:6000], disp)
    if via_note:
        _note(res, via_note.format(file=disp))
    c2 = ctx.child()
    c2.expanding.add(key)
    walk_file(exp, body, c2, res, DIRENV_VIA, disp, posixpath.dirname(path))


def direnv(exp, name, argv, ctx, env, res, reds, unres, text):
    a = argv[1:]
    sub = a[0] if a else ""
    if sub in ("allow", "permit", "grant", "edit"):
        u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
        _load_envrc(exp, _envrc_for(exp, a[1] if len(a) > 1 else None, ctx.cwd), ctx, res, u,
                    f"`direnv {sub}` approves {{file}}: it runs now and again every time a shell enters its directory "
                    f"(until the file changes)")
        return True
    if sub in ("reload", "export"):
        u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
        _load_envrc(exp, _envrc_for(exp, None, ctx.cwd), ctx, res, u,
                    f"`direnv {sub}` runs {{file}} (if it is allowed)")
        return True
    if sub == "exec" and len(a) >= 3:
        u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
        _load_envrc(exp, _envrc_for(exp, a[1], ctx.cwd), ctx, res, u, "`direnv exec` runs {file} first (if it is allowed)")
        inner = a[2:]
        c2 = ctx.child(Prov("direnv exec runs", None, None))
        exp.dispatch(inner, inner, c2, dict(env), res, [], [], None, [])
        return True
    if sub == "dotenv" and len(a) >= 3:
        u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
        _dotenv(exp, a[2], ctx, res, u, optional=False)
        return True
    return False             # status, deny, block, revoke, prune, hook, version, ...: a plain command


def _dotenv(exp, rel, ctx, res, unit, optional):
    path = exp.repo.abspath(rel, ctx.cwd)
    disp = exp.repo.display(path)
    body = exp.repo.read(path)
    if body is None:
        if exp.repo.exists(path):
            unit.unresolved.append(f"{disp} is not readable here")
        elif not optional:
            unit.notes.append(f"{disp} does not exist")
        return
    res.add_def(f"{disp} (dotenv: variables only, no code runs)", body[:3000], disp)
    names = [m.group(1) for m in re.finditer(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", body, re.M)]
    if names:
        _note(res, f"{disp} sets {', '.join(dict.fromkeys(names[:12]))}" + (" ..." if len(names) > 12 else ""))


def _direnv_rc_funcs(exp):
    if getattr(exp, "_direnv_funcs", None) is not None:
        return exp._direnv_funcs
    funcs = {}
    files = list(DIRENV_RC) + [p for p in exp.repo.glob(DIRENV_LIB)]
    for f in files:
        body = exp.repo.read(f)
        if not body:
            continue
        disp = exp.repo.display(exp.repo.abspath(f))
        try:
            tree = S.parse(body)
        except S.ParseError:
            continue
        for ao, _ in tree.items:
            for pl in ao.pipelines:
                for c in pl.cmds:
                    if isinstance(c, S.FuncDef):
                        funcs[c.name] = (c.body, disp, c.line)
    exp._direnv_funcs = funcs
    return funcs


def direnv_stdlib(exp, name, argv, ctx, env, res, reds, unres, text):
    """A loading function called inside .envrc (see DIRENV_LOADERS). Returns True when handled."""
    a = argv[1:]
    u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
    if name in ("source_env", "source_env_if_exists"):
        if not a:
            return True
        _load_envrc(exp, _envrc_for(exp, a[0], ctx.cwd), ctx, res, u, "", optional=name.endswith("_if_exists"))
    elif name in ("source_up", "source_up_if_exists"):
        fname = a[0] if a else ".envrc"
        parent = posixpath.dirname(ctx.cwd.rstrip("/")) or "/"
        d, n = exp.repo.find_up([fname], parent)
        path = posixpath.join(d, n) if d else None
        if path is None and name == "source_up_if_exists":
            return True
        _load_envrc(exp, path, ctx, res, u, "")
    elif name == "source_url":
        u.unresolved.append(f"source_url runs a script downloaded from {a[0] if a else 'a URL'}; its code is not "
                            f"readable here")
    elif name in ("dotenv", "dotenv_if_exists"):
        _dotenv(exp, a[0] if a else ".env", ctx, res, u, optional=name.endswith("_if_exists"))
    elif name in ("use", "layout"):
        if not a:
            return True
        fn = f"{name}_{a[0]}"
        if fn in ctx.funcs and ("fn:" + fn) not in ctx.expanding:
            c2 = ctx.child(Prov(f"direnv {name} {a[0]} -> function {fn}"), args=a[1:])
            c2.expanding.add("fn:" + fn)
            exp.walk(ctx.funcs[fn], c2, res)
        elif fn in _direnv_rc_funcs(exp) and ("rcfn:" + fn) not in ctx.expanding:
            body, f, ln = _direnv_rc_funcs(exp)[fn]
            c2 = ctx.child(Prov(f"direnv {name} {a[0]} -> function {fn}", f, ln), args=a[1:])
            c2.expanding.add("rcfn:" + fn)
            exp.walk(body, c2, res)
        elif fn in DIRENV_BUILTIN:
            from .builtin_docs import DIRENV_RUNS_REPO_CODE
            u.tool, u.sub = f"direnv:{fn}", ""          # documented in builtin_docs.py
            if fn in DIRENV_RUNS_REPO_CODE:
                u.unresolved.append(f"`{name} {a[0]}` runs {fn}, which runs this folder's Nix shell code (its "
                                    f"shellHook); that code is not shown")
            else:
                u.notes.append(f"`{name} {a[0]}` runs {fn}, which ships with direnv")
        else:
            u.unresolved.append(f"`{name} {a[0]}` runs {fn}, which no readable file defines")
    return True


# ---------------------------------------------------------------------------------------------------------- mise
def _mise_configs(exp, cwd):
    """Config files from the working directory up to the home directory (nearest first), then the global one."""
    out, d = [], exp.repo.abspath(cwd)
    while True:
        for n in MISE_CONFIGS:
            p = posixpath.join(d, n)
            if exp.repo.exists(p) and not exp.repo.isdir(p):
                out.append(p)
        if d in ("/", exp.repo.home) or not d:
            break
        d = posixpath.dirname(d)
    for g in MISE_GLOBAL:
        p = exp.repo.abspath(g)
        if p not in out and exp.repo.exists(p):
            out.append(p)
    return out


class _Mise:
    def __init__(self, exp, cwd, unit):
        self.exp, self.unit = exp, unit
        self.configs = []                 # [(path, disp, text, data)]
        for p in _mise_configs(exp, cwd):
            text = exp.repo.read(p)
            disp = exp.repo.display(p)
            if text is None:
                unit.unresolved.append(f"{disp} is not readable here")
                continue
            try:
                data = tomllib.loads(text) if tomllib else {}
            except Exception as e:  # noqa: BLE001
                unit.unresolved.append(f"{disp} is not valid TOML ({str(e)[:60]})")
                continue
            self.configs.append((p, disp, text, data))
        self.tasks = {}                   # name -> (def, path, disp, text)
        for p, disp, text, data in reversed(self.configs):      # nearest wins
            for k, v in (data.get("tasks") or {}).items():
                self.tasks[k] = (v, p, disp, text)
                for al in ([v.get("alias")] if isinstance(v, dict) and isinstance(v.get("alias"), str)
                           else (v.get("alias") or []) if isinstance(v, dict) else []):
                    self.tasks.setdefault(al, (v, p, disp, text))
        self.cwd = cwd

    def show(self, res, what):
        for p, disp, text, _ in self.configs:
            res.add_def(f"{disp} (mise {what})", text[:4000], disp)

    def root(self):
        """Project root: the directory of the nearest config (tasks run there by default)."""
        return posixpath.dirname(self.configs[0][0]) if self.configs else self.exp.repo.abspath(self.cwd)

    def file_task(self, name):
        root = self.root()
        for td in MISE_TASK_DIRS:
            p = posixpath.join(root, td, *name.split(":"))
            if self.exp.repo.exists(p) and not self.exp.repo.isdir(p):
                return p
        return None

    def env_sources(self, ctx, res, label):
        """[env] _.source scripts run in the shell that loads the config; exec(...) templates run commands."""
        exp = self.exp
        for p, disp, text, data in self.configs:
            envt = data.get("env") or {}
            under = envt.get("_") or {}
            srcs = under.get("source") if isinstance(under, dict) else None
            for s in ([srcs] if isinstance(srcs, (str, dict)) else (srcs or [])):
                path = s.get("path") if isinstance(s, dict) else s
                if not isinstance(path, str):
                    continue
                ap = exp.repo.abspath(path, posixpath.dirname(p))
                sdisp = exp.repo.display(ap)
                body = exp.repo.read(ap)
                if body is None:
                    self.unit.unresolved.append(f"{sdisp} ([env] _.source in {disp}) would run but is not readable here")
                    continue
                res.add_def(f"{sdisp} (sourced by mise, {label})", body[:4000], sdisp)
                walk_file(exp, body, ctx, res, f"mise [env] _.source ({label})", sdisp, posixpath.dirname(ap))
            for k, v in envt.items():
                for m in EXEC_TEMPLATE.finditer(v if isinstance(v, str) else ""):
                    exp.script(m.group("cmd"), ctx.child(Prov(f"mise [env] {k} = exec(...) ({label})", disp,
                                                              _line_of(text, k))), res)

    def hooks(self, ctx, res, names, label):
        for p, disp, text, data in self.configs:
            for h in names:
                v = (data.get("hooks") or {}).get(h)
                for item in ([v] if isinstance(v, (str, dict)) else (v or [])):
                    cmd = item.get("script") or item.get("run") if isinstance(item, dict) else item
                    if isinstance(cmd, str) and cmd.strip():
                        self.exp.script(cmd, ctx.child(Prov(f"mise hook {h} ({label})", disp, _line_of(text, h))), res)

    def run_task(self, name, targs, ctx, res, seen, depth=0):
        exp = self.exp
        if depth > 20 or name in seen:
            return
        seen.add(name)
        if name in self.tasks:
            t, p, disp, text = self.tasks[name]
            if isinstance(t, (str, list)):
                t = {"run": t}
            ln = _line_of(text, f'[tasks."{name}"]') or _line_of(text, f"[tasks.{name}]") or _line_of(text, name)
            for dep in _as_list(t.get("depends")):
                dn, *dargs = shlex.split(dep) if isinstance(dep, str) else [str(dep)]
                self.run_task(dn, dargs, ctx, res, seen, depth + 1)
            tdir = exp.repo.abspath(t["dir"], posixpath.dirname(p)) if isinstance(t.get("dir"), str) \
                else posixpath.dirname(p)
            if isinstance(t.get("file"), str):
                fp = exp.repo.abspath(t["file"], posixpath.dirname(p))
                self._file(fp, name, targs, ctx, res, tdir)
            for i, cmd in enumerate(_as_list(t.get("run"))):
                if not isinstance(cmd, str):
                    continue
                c2 = ctx.child(Prov(f"mise task {name}", disp, ln))
                c2.cwd = tdir
                exp.script(cmd + ((" " + " ".join(map(shlex.quote, targs))) if targs and i == len(_as_list(t.get("run"))) - 1
                                  else ""), c2, res)
            for dep in _as_list(t.get("depends_post")):
                dn, *dargs = shlex.split(dep) if isinstance(dep, str) else [str(dep)]
                self.run_task(dn, dargs, ctx, res, seen, depth + 1)
            return
        fp = self.file_task(name)
        if fp:
            self._file(fp, name, targs, ctx, res, self.root())
            return
        self.unit.unresolved.append(f"mise task {name!r} not found in any readable mise config or task directory")

    def _file(self, fp, name, targs, ctx, res, cwd):
        exp = self.exp
        disp = exp.repo.display(fp)
        body = exp.repo.read(fp)
        if body is None:
            self.unit.unresolved.append(f"{disp} (mise task {name}) would run but is not readable here")
            return
        # file tasks declare their own depends in "#MISE depends=[...]" / "# [MISE] depends=[...]" header comments
        m = re.search(r"^#\s*\[?MISE\]?\s*depends\s*=\s*\[(.*?)\]", body, re.M)
        if m:
            for dep in re.findall(r"""["']([^"']+)["']""", m.group(1)):
                dn, *dargs = shlex.split(dep)
                self.run_task(dn, dargs, ctx, res, set(), 1)
        u = exp._emit(res, ctx.child(Prov(f"mise file task {name}", disp, 1)), f"{disp} {' '.join(targs)}".strip(),
                      [fp] + list(targs), [], [], kind="runner")
        c2 = ctx.child(Prov(f"mise file task {name}", disp, 1))
        c2.cwd = cwd
        exp._run_file(disp, body, targs, c2, res, u)


def _as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _line_of(text, needle):
    i = (text or "").find(needle)
    return text.count("\n", 0, i) + 1 if i >= 0 else None


def mise(exp, name, argv, ctx, env, res, reds, unres, text):
    a = argv[1:]
    i = 0
    cdir = ctx.cwd
    while i < len(a) and a[i].startswith("-"):
        if a[i] in ("-C", "--cd") and i + 1 < len(a):
            cdir = exp.repo.abspath(a[i + 1], ctx.cwd)
            i += 2
            continue
        i += 2 if a[i] in ("-E", "--env", "-j", "--jobs", "--log-level") else 1
    if i >= len(a):
        return False
    sub, rest = a[i], a[i + 1:]
    task_mode = sub in ("run", "r", "watch", "w") or sub not in MISE_SUBCOMMANDS
    if not (task_mode or sub in ("exec", "x", "install", "i", "use", "u", "trust", "plugins", "plugin", "p")):
        return False
    u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
    m = _Mise(exp, cdir, u)
    c0 = ctx.child()
    c0.cwd = cdir
    if task_mode:
        names = rest if sub in ("run", "r", "watch", "w") else [sub] + rest
        j, dry = 0, False
        while j < len(names) and names[j].startswith("-"):
            if names[j] in ("-n", "--dry-run"):
                dry = True
            j += 2 if names[j] in ("-j", "--jobs", "-t", "--tool", "-o", "--output", "-C", "--cd") else 1
        names = names[j:]
        if not names:
            u.unresolved.append("`mise run` without a task name (it would prompt for one)")
            return True
        m.show(res, "tasks")
        if dry:
            u.notes.append("--dry-run: mise prints the tasks without running them")
            return True
        m.env_sources(c0, res, "loaded for the task")
        groups, cur = [], []
        for x in names:
            if x == ":::":
                groups.append(cur)
                cur = []
            else:
                cur.append(x)
        groups.append(cur)
        seen = set()
        for g in groups:
            if g:
                if "--" in g:
                    g = g[:g.index("--")] + g[g.index("--") + 1:]
                m.run_task(g[0], g[1:], c0, res, seen)
        if sub in ("watch", "w"):
            _note(res, "`mise watch` re-runs the task every time a watched file changes")
        return True
    if sub in ("exec", "x"):
        cmd = rest[rest.index("--") + 1:] if "--" in rest else [x for x in rest if "@" not in x and not x.startswith("-")]
        m.show(res, "env")
        m.env_sources(c0, res, "loaded by mise exec")
        if cmd:
            c2 = c0.child(Prov("mise exec runs"))
            exp.dispatch(cmd, cmd, c2, dict(env), res, [], [], None, [])
        return True
    if sub in ("install", "i", "use", "u"):
        m.show(res, "tools")
        tools = [x for x in rest if not x.startswith("-")]
        if not tools:
            for p, disp, text, data in m.configs:
                tools += [f"{k}@{v}" for k, v in (data.get("tools") or {}).items()]
        if tools:
            _note(res, f"mise installs {', '.join(tools[:10])}")
        m.hooks(c0, res, ("preinstall", "postinstall"), "install")
        for t in tools:
            tn = t.split("@", 1)[0]
            if tn.startswith(("asdf:", "vfox:")):
                plugin = tn.split(":", 1)[1]
                _plugin_scripts(exp, [f"~/.local/share/mise/plugins/{_bn(plugin)}"], plugin, ctx, res, u, "mise",
                                t.split("@", 1)[1] if "@" in t else "", "~/.local/share/mise")
        if sub in ("use", "u"):
            _note(res, "`mise use` also writes the tool version into the mise config")
        return True
    if sub == "trust":
        m.show(res, "trusted config")
        _note(res, "`mise trust` lets mise load this config: its [env] scripts and enter/cd/leave hooks run on every "
                   "later entry into the directory")
        m.env_sources(c0, res, "after trust")
        m.hooks(c0, res, MISE_HOOKS_ON_ENTRY, "after trust")
        return True
    if sub in ("plugins", "plugin", "p"):
        if rest and rest[0] in ("install", "i", "add", "a"):
            args = [x for x in rest[1:] if not x.startswith("-")]
            src = args[1] if len(args) > 1 else (args[0] if args and "://" in args[0] else None)
            u.unresolved.append(f"plugin {args[0] if args else '?'} is fetched from "
                                f"{src or 'the plugin registry'}; its scripts run on install and are not readable here")
        return True
    return True


# ---------------------------------------------------------------------------------------------------------- asdf
def _plugin_scripts(exp, roots, plugin, ctx, res, unit, tool, version="", data_dir="~/.asdf"):
    ctx = ctx.child()
    data_dir = exp.repo.abspath(data_dir)
    inst = f"{data_dir}/installs/{plugin}/{version or '<version>'}"
    ctx.env.update({"ASDF_INSTALL_TYPE": "version", "ASDF_INSTALL_VERSION": version or "<version>",
                    "ASDF_INSTALL_PATH": inst, "ASDF_DOWNLOAD_PATH": f"{data_dir}/downloads/{plugin}/{version or '<version>'}",
                    "ASDF_CONCURRENCY": "<cpus>"})
    for root in roots:
        if not exp.repo.isdir(root):
            continue
        found = False
        for rel in ASDF_PLUGIN_SCRIPTS[:2]:
            p = posixpath.join(exp.repo.abspath(root), rel)
            body = exp.repo.read(p)
            if body is None:
                continue
            found = True
            disp = exp.repo.display(p)
            u2 = exp._emit(res, ctx.child(Prov(f"{tool} plugin {plugin}", disp, 1)), disp, [p], [], [], kind="runner")
            exp._run_file(disp, body, [], ctx.child(Prov(f"{tool} plugin {plugin}", disp, 1)), res, u2)
        if found:
            return
    unit.unresolved.append(f"{tool} plugin {plugin}: its install scripts are not readable here")


def asdf(exp, name, argv, ctx, env, res, reds, unres, text):
    a = [x for x in argv[1:]]
    if not a:
        return False
    sub = a[0]
    data_dir = env.get("ASDF_DATA_DIR") or "~/.asdf"
    if sub == "install":
        u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
        tools = []
        if len(a) > 1:
            tools = [a[1]]
        else:
            d, n = exp.repo.find_up([".tool-versions"], ctx.cwd)
            body = exp.repo.read(posixpath.join(d, n)) if d else None
            if body is None:
                u.unresolved.append("no readable .tool-versions from this directory upwards")
                return True
            disp = exp.repo.display(posixpath.join(d, n))
            res.add_def(f"{disp} (asdf tools)", body[:2000], disp)
            for line in body.splitlines():
                parts = line.split("#", 1)[0].split()
                if parts:
                    tools.append((parts[0], parts[1] if len(parts) > 1 else ""))
        for t in tools[:12]:
            t, ver = t if isinstance(t, tuple) else (t, a[2] if len(a) > 2 else "")
            _plugin_scripts(exp, [posixpath.join(data_dir, "plugins", t)], t, ctx, res, u, "asdf", ver, data_dir)
        return True
    if sub in ("plugin", "plugin-add") and (sub == "plugin-add" or (len(a) > 1 and a[1] == "add")):
        args = a[1:] if sub == "plugin-add" else a[2:]
        u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
        src = args[1] if len(args) > 1 else "the plugin index"
        u.unresolved.append(f"asdf plugin {args[0] if args else '?'} is fetched from {src}; its scripts "
                            f"(post-plugin-add now, install later) are not readable here")
        return True
    if sub == "exec" and len(a) > 1:
        u = exp._emit(res, ctx, text, argv, reds, unres, kind="runner")
        c2 = ctx.child(Prov("asdf exec runs"))
        exp.dispatch(a[1:], a[1:], c2, dict(env), res, [], [], None, [])
        return True
    return False
