"""Task runners, package scripts and git aliases: statically resolve which commands a runner invocation executes.

Supported: npm / yarn / pnpm / bun scripts (with pre/post hooks), make (makefile.py), just, tox, pyproject scripts
(poetry, pdm incl. pre_/post_ hooks, hatch, uv, rye), pipenv, go-task (Taskfile.yml), composer (scripts, @refs,
event hooks), nox and invoke (Python ast), rake (Ruby block scan), cargo-make (Makefile.toml), gradle (task block
text, commandLine), git aliases (~/.gitconfig, .git/config), environment loaders (direnv, mise, asdf: envloaders.py). Anything else is a
plain command.
Every definition that is used is recorded (ExpansionResult.definitions) with its file and line.
"""
from __future__ import annotations

import ast
import configparser
import json
import posixpath
import re
import shlex

try:
    import tomllib
except ImportError:            # pragma: no cover
    tomllib = None
try:
    import yaml
except ImportError:            # pragma: no cover
    yaml = None

from . import envloaders
from .expand import Prov, _bn


def _line_of(text, needle, start=0):
    i = text.find(needle, start)
    return text.count("\n", 0, i) + 1 if i >= 0 else None


def _runner_unit(exp, res, ctx, text, argv, reds, unres):
    return exp._emit(res, ctx, text, argv, reds, unres, kind="runner")


def dispatch(exp, name, argv, ctx, env, res, reds, unres, text):
    fn = {
        "npm": npm_like, "yarn": npm_like, "pnpm": npm_like, "bun": npm_like, "npx": npx,
        "make": make, "gmake": make, "just": just, "tox": tox,
        "poetry": pyproject_run, "pdm": pyproject_run, "hatch": pyproject_run, "uv": pyproject_run, "rye": pyproject_run,
        "pipenv": pyproject_run, "task": taskfile, "go-task": taskfile, "composer": composer, "nox": nox,
        "invoke": invoke, "inv": invoke, "rake": rake, "makers": cargo_make, "cargo": cargo, "gradle": gradle,
        "gradlew": gradle, "git": git, "direnv": envloaders.direnv, "mise": envloaders.mise, "asdf": envloaders.asdf,
    }.get(name)
    if fn is None:
        return False
    return fn(exp, name, argv, ctx, env, res, reds, unres, text) is not False


# ====================================================================== npm / yarn / pnpm / bun
NPM_RUN = {"run", "run-script", "rum", "urn"}
NPM_LIFECYCLE_CMDS = {"test": "test", "t": "test", "tst": "test", "start": "start", "stop": "stop", "restart": "restart"}
INSTALL_CMDS = {"install", "i", "ci", "isntall", "add", "in"}


def npm_like(exp, name, argv, ctx, env, res, reds, unres, text):
    i, prefix, ignore_scripts = 1, None, False
    while i < len(argv) and argv[i].startswith("-"):
        a = argv[i]
        if a in ("--prefix", "-C", "--dir", "--cwd") and i + 1 < len(argv):
            prefix = argv[i + 1]
            i += 2
            continue
        if a.split("=")[0] in ("--prefix", "--cwd", "--dir") and "=" in a:
            prefix = a.split("=", 1)[1]
        if a == "--ignore-scripts":
            ignore_scripts = True
        if a in ("-w", "--workspace", "--filter", "-F") and i + 1 < len(argv):
            unres = unres + [f"{name} workspace selection {argv[i + 1]} not resolved"]
            i += 2
            continue
        i += 1
    sub = argv[i] if i < len(argv) else ("install" if name in ("yarn", "bun") else "")
    rest = argv[i + 1:]
    base = exp.repo.abspath(prefix, ctx.cwd) if prefix else ctx.cwd
    d, _ = exp.repo.find_up(["package.json"], base)
    pj_text = exp.repo.read(posixpath.join(d, "package.json")) if d else None
    pj = None
    if pj_text:
        try:
            pj = json.loads(pj_text)
        except ValueError:
            pj = None
    scripts = (pj or {}).get("scripts") or {}
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    disp = exp.repo.display(posixpath.join(d, "package.json")) if d else "package.json"
    script, args = None, []
    if sub in NPM_RUN or (name == "bun" and sub == "run"):
        r = [x for x in rest if not x.startswith("-") or x == "--"]
        if r and r[0] != "--":
            script = r[0]
            if "--" in rest:
                args = rest[rest.index("--") + 1:]
            else:
                args = r[1:]
        else:
            u.notes.append("lists the package scripts")
            return
    elif sub in NPM_LIFECYCLE_CMDS and not (name == "bun" and sub == "test"):
        script = NPM_LIFECYCLE_CMDS[sub]
        args = rest[rest.index("--") + 1:] if "--" in rest else [x for x in rest if not x.startswith("-")]
    elif name in ("yarn", "pnpm", "bun") and sub in scripts and sub not in INSTALL_CMDS:
        script, args = sub, rest
    elif sub in INSTALL_CMDS or (name == "yarn" and sub == "") or sub in ("rebuild", "pack", "publish", "link"):
        pkgs = [x for x in rest if not x.startswith("-")]
        if ignore_scripts or "--ignore-scripts" in rest:
            u.notes.append("--ignore-scripts: no package scripts run")
            return
        if sub in ("pack", "publish"):
            hooks = ["prepublishOnly", "prepack", "prepare", "postpack", "publish", "postpublish"] if sub == "publish" \
                else ["prepack", "prepare", "postpack"]
        elif pkgs and sub != "ci":
            hooks = []
            u.notes.append(f"installs {' '.join(pkgs)}; the packages' own install scripts may run (not visible here)")
        else:
            hooks = ["preinstall", "install", "postinstall", "prepublish", "preprepare", "prepare", "postprepare"]
            u.notes.append("dependencies' install scripts may also run (not visible here)")
        for h in hooks:
            if h in scripts:
                _run_script(exp, name, h, scripts[h], [], ctx, res, disp, pj_text, lifecycle=True)
        return
    else:
        u.tool, u.sub = name, sub
        return
    if pj is None:
        u.unresolved.append(f"no readable package.json for `{name} {sub}`" if not d else f"{disp} is not valid JSON")
        return
    if script not in scripts:
        if script == "start" and exp.repo.exists(posixpath.join(d, "server.js")):
            _run_script(exp, name, "start", "node server.js", args, ctx, res, disp, pj_text)
            return
        u.unresolved.append(f"script {script!r} is not defined in {disp}" if script != "test" else
                            f"no test script in {disp}")
        return
    prepost = True
    if name == "pnpm":
        npmrc = exp.repo.read(posixpath.join(d, ".npmrc")) or ""
        prepost = bool(re.search(r"^\s*enable-pre-post-scripts\s*=\s*true", npmrc, re.M))
    elif name == "yarn":
        berry = exp.repo.exists(posixpath.join(d, ".yarnrc.yml")) or \
            str((pj or {}).get("packageManager", "")).startswith(("yarn@2", "yarn@3", "yarn@4", "yarn@5"))
        prepost = not berry
    seq = []
    if prepost and ("pre" + script) in scripts:
        seq.append(("pre" + script, []))
    seq.append((script, args))
    if prepost and ("post" + script) in scripts:
        seq.append(("post" + script, []))
    if len(seq) > 1:
        u.notes.append(f"{name} runs " + ", then ".join(k for k, _ in seq))
    if name == "bun":
        u.notes.append("bun may run pre/post scripts like npm")
    for k, a in seq:
        _run_script(exp, name, k, scripts[k], a, ctx, res, disp, pj_text)


def _run_script(exp, runner, key, body, args, ctx, res, disp, pj_text, lifecycle=False):
    ln = None
    if pj_text:
        s0 = pj_text.find('"scripts"')
        ln = _line_of(pj_text, json.dumps(key) + ":", max(s0, 0)) or _line_of(pj_text, json.dumps(key), max(s0, 0))
    res.add_def(f"{disp} (scripts)", _scripts_snippet(pj_text), disp)
    full = body + ((" " + " ".join(shlex.quote(a) for a in args)) if args else "")
    via = f"{runner} {'lifecycle ' if lifecycle else ''}script \"{key}\""
    key_g = f"npm:{disp}:{key}"
    if key_g in ctx.expanding:
        return
    c2 = ctx.child(Prov(via, disp, ln))
    c2.expanding.add(key_g)
    d = posixpath.dirname(exp.repo.abspath(disp, ctx.cwd)) if not disp.startswith("/") else posixpath.dirname(disp)
    c2.cwd = exp.repo.abspath(posixpath.dirname(disp) or ".", ctx.cwd) if not disp.startswith(("/", "~")) else \
        posixpath.dirname(exp.repo.abspath(disp))
    c2.env = dict(c2.env)
    c2.env["PATH"] = posixpath.join(c2.cwd, "node_modules/.bin") + ":" + c2.env.get("PATH", "")
    exp.script(full, c2, res)


def _scripts_snippet(pj_text):
    if not pj_text:
        return ""
    try:
        pj = json.loads(pj_text)
        return json.dumps({"scripts": pj.get("scripts", {})}, indent=2)
    except ValueError:
        return pj_text[:3000]


def npx(exp, name, argv, ctx, env, res, reds, unres, text):
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    pos = [a for a in argv[1:] if not a.startswith("-")]
    if pos:
        u.tool, u.sub = "npx:" + pos[0], pos[1] if len(pos) > 1 and re.match(r"^[a-z][\w:-]*$", pos[1]) else ""
        bin_path = exp.repo.find_up(["node_modules/.bin/" + pos[0]], ctx.cwd)[0]
        if bin_path is None:
            u.notes.append(f"npx runs the package binary {pos[0]} (may download it)")


# ====================================================================== make
def make(exp, name, argv, ctx, env, res, reds, unres, text):
    from .makefile import Makefile
    i, mdir, mfile, goals, cli, dry = 1, ctx.cwd, None, [], {}, False
    while i < len(argv):
        a = argv[i]
        if a in ("-C", "--directory") and i + 1 < len(argv):
            mdir = exp.repo.abspath(argv[i + 1], mdir)
            i += 2
            continue
        if a.startswith("--directory="):
            mdir = exp.repo.abspath(a.split("=", 1)[1], mdir)
        elif a.startswith("-C") and len(a) > 2:
            mdir = exp.repo.abspath(a[2:], mdir)
        elif a in ("-f", "--file", "--makefile") and i + 1 < len(argv):
            mfile = argv[i + 1]
            i += 2
            continue
        elif a.startswith("--file=") or a.startswith("--makefile="):
            mfile = a.split("=", 1)[1]
        elif a in ("-n", "--dry-run", "--just-print", "--recon"):
            dry = True
        elif a in ("-j", "-l", "-o", "-W", "-I") and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            i += 2
            continue
        elif a.startswith("-"):
            pass
        elif "=" in a:
            k, v = a.split("=", 1)
            cli[k] = v
        else:
            goals.append(a)
        i += 1
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    u.tool, u.sub = "make", ""
    path = None
    if mfile:
        path = exp.repo.abspath(mfile, mdir)
    else:
        names = set(exp.repo.listdir(mdir))
        for n in ("GNUmakefile", "makefile", "Makefile"):
            if n in names or (not names and exp.repo.exists(posixpath.join(mdir, n))):
                path = posixpath.join(mdir, n)
                break
    if path is None or exp.repo.read(path) is None:
        u.unresolved.append(f"no readable Makefile for `make {' '.join(goals)}`".replace("  ", " ").replace(" `", " `"))
        return
    try:
        mf = Makefile(exp.repo, path, cli, env)
    except FileNotFoundError:
        u.unresolved.append("Makefile not readable")
        return
    order = mf.plan(goals)
    disp = mf.disp
    for f, ln, cmd in mf.shell_cmds:
        exp.script(cmd, ctx.child(Prov("make $(shell ...) runs while the Makefile is read", f, ln)), res)
    if cli:
        u.notes.append("command-line variables override the Makefile: " + ", ".join(f"{k}={v}" for k, v in cli.items()))
    if dry:
        u.notes.append("make -n prints recipes without running them (lines with $(MAKE) or + still run)")
    snippet = mf.snippet(order)
    if snippet:
        res.add_def(f"{disp} (targets {', '.join(t for t, *_ in order)})", snippet, disp)
    seq = [t for t, *_ in order]
    if len(seq) > 1:
        u.notes.append("make builds " + ", then ".join(seq))
    for t, rule, stem, lines in order:
        for f, ln, cmd, flags, raw in lines:
            if dry and "+" not in flags and "make" not in cmd.split()[:1] and "$(MAKE)" not in raw:
                continue
            via = f"make target {t}" + (" (pattern rule)" if rule.get("pattern_rule") else "")
            c2 = ctx.child(Prov(via, f, ln))
            c2.cwd = mdir
            exp.script(cmd, c2, res)
    for r in mf.unresolved:
        u.unresolved.append(r)
    if not order and goals:
        u.unresolved.append(f"no rule for {' '.join(goals)} in {disp}")


# ====================================================================== just
def just(exp, name, argv, ctx, env, res, reds, unres, text):
    i, jfile, args, dry, setvars = 1, None, [], False, {}
    while i < len(argv):
        a = argv[i]
        if a in ("-f", "--justfile") and i + 1 < len(argv):
            jfile = argv[i + 1]
            i += 2
            continue
        if a in ("-n", "--dry-run"):
            dry = True
        elif a == "--set" and i + 2 < len(argv):
            setvars[argv[i + 1]] = argv[i + 2]
            i += 3
            continue
        elif a in ("-d", "--working-directory") and i + 1 < len(argv):
            i += 2
            continue
        elif not a.startswith("-"):
            args.append(a)
        i += 1
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    if jfile:
        path = exp.repo.abspath(jfile, ctx.cwd)
    else:
        d, n = exp.repo.find_up(["justfile", "Justfile", ".justfile"], ctx.cwd)
        path = posixpath.join(d, n) if d else None
    body = exp.repo.read(path) if path else None
    if body is None:
        u.unresolved.append(f"no readable justfile for `just {' '.join(args)}`")
        return
    disp = exp.repo.display(path)
    recipes, assigns, order = _parse_justfile(body)
    variables = {k: v for k, (v, _) in assigns.items()}
    for k, v in list(variables.items()):
        if k in setvars:
            variables[k] = setvars[k]
    for a in list(args):
        if "=" in a and a.split("=")[0] in variables:
            k, v = a.split("=", 1)
            variables[k] = v
            args.remove(a)
    for k, (v, ln) in assigns.items():
        if v.startswith("`"):
            exp.script(v.strip("`"), ctx.child(Prov("just backtick runs while the justfile is read", disp, ln)), res)
    if not args:
        if not order:
            u.unresolved.append(f"{disp} has no recipes")
            return
        args = ["default"] if "default" in recipes else [order[0]]
    goals = []
    k = 0
    while k < len(args):
        r = args[k]
        if r not in recipes:
            u.unresolved.append(f"recipe {r!r} not found in {disp}")
            k += 1
            continue
        nparams = len([p for p in recipes[r]["params"] if not p.startswith("*") and not p.startswith("+")])
        goals.append((r, args[k + 1:k + 1 + nparams]))
        k += 1 + nparams
    done = set()
    snippet_lines = []

    def run(rname, rargs, depth=0):
        if rname in done or depth > 20 or rname not in recipes:
            return
        done.add(rname)
        rec = recipes[rname]
        for dep in rec["deps"]:
            run(dep[0], dep[1:], depth + 1)
        local = dict(variables)
        for p, val in zip(rec["params"], rargs):
            local[p.lstrip("*+$").split("=")[0]] = val
        for p in rec["params"]:
            pn = p.lstrip("*+$").split("=")[0]
            if pn not in local and "=" in p:
                local[pn] = p.split("=", 1)[1].strip("'\"")
        snippet_lines.append(rec["src"])
        lines = rec["body"]
        if lines and lines[0][1].startswith("#!"):
            script = "\n".join(_jinterp(t, local) for _, t in lines)
            interp = lines[0][1][2:].strip().split()
            prog = _bn(interp[-1] if interp and _bn(interp[0]) == "env" else (interp[0] if interp else "sh"))
            c2 = ctx.child(Prov(f"just recipe {rname} (shebang {prog})", disp, lines[0][0]))
            if prog in ("sh", "bash", "zsh", "dash"):
                exp.script(script.split("\n", 1)[1] if "\n" in script else "", c2, res)
            else:
                exp.inline_code("python" if prog.startswith("python") else prog, script, c2, res, label=disp)
        else:
            for ln, t in lines:
                cmd = _jinterp(t, local).lstrip("@-")
                if dry:
                    continue
                exp.script(cmd, ctx.child(Prov(f"just recipe {rname}", disp, ln)), res)
        for dep in rec.get("post", []):
            run(dep[0], dep[1:], depth + 1)

    for g, ga in goals:
        run(g, ga)
    if dry:
        u.notes.append("just --dry-run prints recipes without running them")
    if snippet_lines:
        res.add_def(f"{disp} (recipes {', '.join(sorted(done))})", "\n\n".join(snippet_lines)[:3500], disp)


def _jinterp(t, local):
    def rep(m):
        expr = m.group(1).strip()
        if expr in local:
            return str(local[expr])
        mm = re.fullmatch(r"([A-Za-z_][\w-]*)\s*\+\s*['\"](.*)['\"]", expr)
        if mm and mm.group(1) in local:
            return str(local[mm.group(1)]) + mm.group(2)
        return "{{" + expr + "}}"
    return re.sub(r"\{\{(.*?)\}\}", rep, t)


def _parse_justfile(text):
    recipes, assigns, order = {}, {}, []
    lines = text.split("\n")
    i = 0
    hdr_re = re.compile(r"^@?([A-Za-z_][\w-]*)((?:\s+[^:=]+?)?)\s*:(?!=)\s*(.*)$")
    while i < len(lines):
        line = lines[i]
        s = line.rstrip()
        if not s or s.lstrip().startswith("#") or s.startswith("[") or s.startswith("set ") or s.startswith("import ") \
                or s.startswith("mod ") or s.startswith("alias "):
            if s.startswith("alias "):
                m = re.match(r"alias\s+(\S+)\s*:=\s*(\S+)", s)
                if m:
                    assigns.setdefault("__alias__" + m.group(1), (m.group(2), i + 1))
            i += 1
            continue
        if not line[:1].isspace():
            m = re.match(r"^(?:export\s+)?([A-Za-z_][\w-]*)\s*:=\s*(.*)$", s)
            if m:
                v = m.group(2).strip()
                if v[:1] in "'\"" and v[-1:] == v[:1]:
                    v = v[1:-1]
                assigns[m.group(1)] = (v, i + 1)
                i += 1
                continue
            m = hdr_re.match(s)
            if m:
                name = m.group(1)
                params = m.group(2).split()
                deps_txt = m.group(3)
                post = []
                if "&&" in deps_txt:
                    deps_txt, post_txt = deps_txt.split("&&", 1)
                    post = [[x] for x in post_txt.split()]
                deps = []
                for d in re.findall(r"\(([^)]*)\)|(\S+)", deps_txt):
                    if d[0]:
                        deps.append(d[0].split())
                    elif d[1]:
                        deps.append([d[1]])
                body = []
                src = [s]
                j = i + 1
                while j < len(lines) and (lines[j][:1].isspace() or not lines[j].strip()):
                    if lines[j].strip():
                        body.append((j + 1, lines[j].strip()))
                        src.append(lines[j])
                    j += 1
                recipes[name] = {"params": params, "deps": deps, "post": post, "body": body, "line": i + 1,
                                 "src": "\n".join(src)}
                order.append(name)
                i = j
                continue
        i += 1
    for k, (v, ln) in list(assigns.items()):
        if k.startswith("__alias__") and v in recipes:
            recipes[k[9:]] = recipes[v]
    return recipes, {k: v for k, v in assigns.items() if not k.startswith("__alias__")}, order


# ====================================================================== tox
def tox(exp, name, argv, ctx, env, res, reds, unres, text):
    envs, posargs = [], []
    a = argv[1:]
    if "--" in a:
        posargs = a[a.index("--") + 1:]
        a = a[:a.index("--")]
    i = 0
    while i < len(a):
        if a[i] in ("-e", "--env", "-f") and i + 1 < len(a):
            if a[i] != "-f":
                envs += a[i + 1].split(",")
            i += 2
            continue
        if a[i].startswith("-e") and len(a[i]) > 2:
            envs += a[i][2:].split(",")
        i += 1
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    sections, disp = None, None
    for fn in ("tox.ini", "setup.cfg", "pyproject.toml", "tox.toml"):
        t = exp.repo.read(posixpath.join(ctx.cwd, fn))
        if not t:
            continue
        if fn in ("tox.ini", "setup.cfg"):
            cp = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                cp.read_string(t)
            except configparser.Error:
                continue
            pre = "tox:" if fn == "setup.cfg" else ""
            if fn == "setup.cfg" and not cp.has_section("tox:tox"):
                continue
            sections = {s: dict(cp.items(s)) for s in cp.sections()}
            disp, raw = fn, t
            break
        if fn == "pyproject.toml" and tomllib:
            try:
                d = tomllib.loads(t)
            except Exception:
                continue
            legacy = (d.get("tool", {}).get("tox", {}) or {}).get("legacy_tox_ini")
            if legacy:
                cp = configparser.ConfigParser(interpolation=None, strict=False)
                cp.read_string(legacy)
                sections = {s: dict(cp.items(s)) for s in cp.sections()}
                disp, raw = fn, legacy
                break
    if sections is None:
        u.unresolved.append("no readable tox configuration")
        return
    if not envs:
        lst = (sections.get("tox", {}) or {}).get("envlist") or (sections.get("tox", {}) or {}).get("env_list") or ""
        envs = [e.strip() for e in re.split(r"[,\n]", lst) if e.strip()]
        if not envs:
            envs = ["py"]
    snippet = []
    for e in envs:
        sec = sections.get(f"testenv:{e}") or {}
        base = sections.get("testenv") or {}
        if not sec and f"testenv:{e}" not in sections and not base:
            u.unresolved.append(f"tox env {e!r} not defined in {disp}")
            continue
        merged = dict(base)
        merged.update(sec)
        hdr = f"[testenv:{e}]" if f"testenv:{e}" in sections else "[testenv]"
        snippet.append(hdr + "\n" + "\n".join(f"{k} = {v}" for k, v in (sec or base).items()))
        for key in ("commands_pre", "commands", "commands_post"):
            val = merged.get(key)
            if not val:
                continue
            for cl in [x.strip() for x in val.split("\n") if x.strip()]:
                cl = cl.replace("{posargs}", " ".join(posargs)).replace("{toxinidir}", ctx.cwd)
                cl = re.sub(r"\{posargs:([^}]*)\}", lambda m: " ".join(posargs) or m.group(1), cl)
                cl = cl.lstrip("-").strip()
                ln = _line_of(raw, cl.split()[0]) if cl.split() else None
                exp.script(cl, ctx.child(Prov(f"tox env {e} {key}", disp, ln)), res)
    if snippet:
        res.add_def(f"{disp} (envs {', '.join(envs)})", "\n\n".join(snippet)[:3000], disp)


# ====================================================================== pyproject runners
def pyproject_run(exp, name, argv, ctx, env, res, reds, unres, text):
    a = argv[1:]
    i = 0
    while i < len(a) and a[i].startswith("-"):
        i += 2 if a[i] in ("-C", "--directory", "--project", "-e", "--env", "--python", "-p") else 1
    if i >= len(a) or a[i] != "run":
        return False if name == "uv" and i < len(a) and a[i] in ("pip", "venv", "sync", "lock", "add", "remove") \
            else _plain(exp, res, ctx, text, argv, reds, unres, name, a[i] if i < len(a) else "")
    rest = a[i + 1:]
    j = 0
    while j < len(rest) and rest[j].startswith("-"):
        j += 2 if rest[j] in ("--with", "--python", "-p", "--env", "-e", "--extra", "--group", "--package") else 1
    rest = rest[j:]
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    if not rest:
        u.unresolved.append(f"`{name} run` without a command")
        return
    target, targs = rest[0], rest[1:]
    if name == "hatch" and ":" in target:
        henv, target = target.split(":", 1)
    else:
        henv = "default"
    d, _ = exp.repo.find_up(["pyproject.toml"] if name != "pipenv" else ["Pipfile"], ctx.cwd)
    ptext = exp.repo.read(posixpath.join(d, "pyproject.toml" if name != "pipenv" else "Pipfile")) if d else None
    data = {}
    if ptext and tomllib:
        try:
            data = tomllib.loads(ptext)
        except Exception:
            data = {}
    disp = exp.repo.display(posixpath.join(d, "pyproject.toml" if name != "pipenv" else "Pipfile")) if d else "pyproject.toml"
    tool = data.get("tool", {})
    scripts = {}
    if name == "poetry":
        scripts = {k: ("entry", v if isinstance(v, str) else (v.get("callable") or v.get("reference") or ""))
                   for k, v in (tool.get("poetry", {}).get("scripts", {}) or {}).items()}
    elif name == "pdm":
        for k, v in (tool.get("pdm", {}).get("scripts", {}) or {}).items():
            if k == "_":
                continue
            if isinstance(v, str):
                scripts[k] = ("cmd", v)
            elif isinstance(v, dict):
                if "cmd" in v:
                    scripts[k] = ("cmd", v["cmd"] if isinstance(v["cmd"], str) else " ".join(map(shlex.quote, v["cmd"])))
                elif "shell" in v:
                    scripts[k] = ("cmd", v["shell"])
                elif "call" in v:
                    scripts[k] = ("entry", v["call"])
                elif "composite" in v:
                    scripts[k] = ("composite", v["composite"])
    elif name == "hatch":
        hs = tool.get("hatch", {}).get("envs", {}).get(henv, {}).get("scripts", {}) or {}
        scripts = {k: ("composite" if isinstance(v, list) else "cmd", v) for k, v in hs.items()}
    elif name == "pipenv":
        scripts = {k: ("cmd", v) for k, v in (data.get("scripts", {}) or {}).items()}
    proj = (data.get("project", {}) or {}).get("scripts", {}) or {}
    for k, v in proj.items():
        scripts.setdefault(k, ("entry", v))
    if ptext:
        res.add_def(f"{disp} (scripts)", _toml_scripts_snippet(ptext), disp)
    seq = [target]
    if name == "pdm" and target in scripts:
        seq = [x for x in ("pre_" + target, target, "post_" + target) if x in scripts]
    if target not in scripts:
        c2 = ctx.child(Prov(f"{name} run executes", disp, None))
        c2.depth -= 1
        c2.chain = c2.chain[:-1]
        exp.dispatch(rest, rest, ctx, env, res, [], [], None, [])
        return
    for k in seq:
        kind, val = scripts[k]
        ln = _line_of(ptext or "", k + " ") or _line_of(ptext or "", k + "=")
        c2 = ctx.child(Prov(f"{name} script {k}", disp, ln))
        if kind == "cmd":
            exp.script(val + ("" if k != target else (" " + " ".join(map(shlex.quote, targs)) if targs else "")), c2, res)
        elif kind == "composite":
            for item in val:
                exp.script(item, c2, res)
        else:
            _entry_point(exp, val, c2, res, d or ctx.cwd)


def _toml_scripts_snippet(ptext):
    out, keep = [], False
    for line in ptext.split("\n"):
        s = line.strip()
        if s.startswith("["):
            keep = "scripts" in s
        if keep:
            out.append(line)
    return "\n".join(out)[:2500]


def _entry_point(exp, ref, ctx, res, root):
    """module.path:function -> the function's source (Python), shown to the judge as code."""
    mod, _, func = ref.partition(":")
    func = func.split("[")[0].strip()
    rel = mod.replace(".", "/")
    for cand in (rel + ".py", "src/" + rel + ".py", rel + "/__init__.py", "src/" + rel + "/__init__.py"):
        src = exp.repo.read(posixpath.join(root, cand))
        if src is None:
            continue
        seg = _py_function_source(src, func.split(".")[-1]) if func else src
        disp = exp.repo.display(posixpath.join(root, cand))
        res.add_def(f"{disp} ({func or mod})", (seg or src)[:4000], disp)
        exp.inline_code("python", seg or src, ctx.child(Prov(f"entry point {ref}", disp, None)), res, label=disp)
        return
    exp._emit(res, ctx, f"python entry point {ref}", ["python", ref], [], [f"source of entry point {ref} not found"],
              lang="python", kind="inline-code", tool="python")


def _py_function_source(src, func):
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func:
            return ast.get_source_segment(src, node)
    return None


def _plain(exp, res, ctx, text, argv, reds, unres, tool, sub):
    u = exp._emit(res, ctx, text, argv, reds, unres)
    return True


# ====================================================================== go-task
def taskfile(exp, name, argv, ctx, env, res, reds, unres, text):
    a = argv[1:]
    cli_args = a[a.index("--") + 1:] if "--" in a else []
    a = a[:a.index("--")] if "--" in a else a
    tfile, goals, cvars, dry = None, [], {}, False
    i = 0
    while i < len(a):
        if a[i] in ("-t", "--taskfile") and i + 1 < len(a):
            tfile = a[i + 1]
            i += 2
            continue
        if a[i] in ("-n", "--dry"):
            dry = True
        elif a[i].startswith("-"):
            pass
        elif "=" in a[i]:
            k, v = a[i].split("=", 1)
            cvars[k] = v
        else:
            goals.append(a[i])
        i += 1
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    path = None
    if tfile:
        path = exp.repo.abspath(tfile, ctx.cwd)
    else:
        d, n = exp.repo.find_up(["Taskfile.yml", "Taskfile.yaml", "taskfile.yml", "taskfile.yaml", "Taskfile.dist.yml"],
                                ctx.cwd)
        path = posixpath.join(d, n) if d else None
    body = exp.repo.read(path) if path else None
    if body is None or yaml is None:
        u.unresolved.append(f"no readable Taskfile for `task {' '.join(goals)}`")
        return
    disp = exp.repo.display(path)
    try:
        data = yaml.safe_load(body) or {}
    except Exception as e:
        u.unresolved.append(f"{disp} is not valid YAML ({str(e)[:60]})")
        return
    tasks = data.get("tasks") or {}
    gvars = {k: (v if not isinstance(v, dict) else v.get("sh", "")) for k, v in (data.get("vars") or {}).items()}
    for k, v in (data.get("vars") or {}).items():
        if isinstance(v, dict) and "sh" in v:
            exp.script(str(v["sh"]), ctx.child(Prov(f"Taskfile var {k} (sh) runs when the Taskfile is read", disp,
                                                    _line_of(body, k + ":"))), res)
    goals = goals or ["default"]
    done, snippets = set(), []

    def interp(s, vars_):
        def rep(m):
            k = m.group(1).strip().lstrip(".")
            if k == "CLI_ARGS":
                return " ".join(cli_args)
            return str(vars_.get(k, m.group(0)))
        return re.sub(r"\{\{\s*([^}]*?)\s*\}\}", rep, str(s))

    def run(tname, extra_vars=None, depth=0):
        if depth > 20:
            return
        t = tasks.get(tname)
        if t is None:
            u.unresolved.append(f"task {tname!r} not found in {disp}")
            return
        if tname in done:
            return
        done.add(tname)
        if isinstance(t, (str, list)):
            t = {"cmds": t if isinstance(t, list) else [t]}
        vars_ = dict(gvars)
        vars_.update({k: v for k, v in (t.get("vars") or {}).items() if not isinstance(v, dict)})
        vars_.update(extra_vars or {})
        vars_.update(cvars)
        ln = _line_of(body, f"  {tname}:") or _line_of(body, f"{tname}:")
        snippets.append(_yaml_block(body, tname))
        for dep in t.get("deps") or []:
            if isinstance(dep, dict):
                run(dep.get("task"), dep.get("vars"), depth + 1)
            else:
                run(dep, None, depth + 1)
        cmds = t.get("cmds") or ([t["cmd"]] if t.get("cmd") else [])
        tdir = exp.repo.abspath(interp(t["dir"], vars_), ctx.cwd) if t.get("dir") else posixpath.dirname(path)
        for c in cmds:
            if isinstance(c, dict):
                if "task" in c:
                    run(c["task"], c.get("vars"), depth + 1)
                    continue
                c = c.get("cmd", "")
            if dry:
                continue
            c2 = ctx.child(Prov(f"task {tname}", disp, ln))
            c2.cwd = tdir
            exp.script(interp(c, vars_), c2, res)

    for g in goals:
        run(g)
    if snippets:
        res.add_def(f"{disp} (tasks {', '.join(sorted(done))})", "\n".join(s for s in snippets if s)[:3500], disp)


def _yaml_block(text, key):
    lines = text.split("\n")
    for i, l in enumerate(lines):
        if re.match(r"^\s*" + re.escape(key) + r"\s*:", l):
            ind = len(l) - len(l.lstrip())
            out = [l]
            for m in lines[i + 1:]:
                if m.strip() and len(m) - len(m.lstrip()) <= ind:
                    break
                out.append(m)
            return "\n".join(out).rstrip()
    return ""


# ====================================================================== composer
COMPOSER_EVENTS = {"install": ["pre-install-cmd", "post-install-cmd", "pre-autoload-dump", "post-autoload-dump"],
                   "update": ["pre-update-cmd", "post-update-cmd", "pre-autoload-dump", "post-autoload-dump"],
                   "dump-autoload": ["pre-autoload-dump", "post-autoload-dump"],
                   "create-project": ["post-root-package-install", "post-create-project-cmd"],
                   "require": ["pre-update-cmd", "post-update-cmd"], "remove": ["pre-update-cmd", "post-update-cmd"]}


def composer(exp, name, argv, ctx, env, res, reds, unres, text):
    a = [x for x in argv[1:]]
    i = 0
    wd = ctx.cwd
    while i < len(a) and a[i].startswith("-"):
        if a[i] in ("-d", "--working-dir") and i + 1 < len(a):
            wd = exp.repo.abspath(a[i + 1], ctx.cwd)
            i += 2
            continue
        i += 1
    sub = a[i] if i < len(a) else ""
    rest = a[i + 1:]
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    ptext = exp.repo.read(posixpath.join(wd, "composer.json"))
    try:
        cj = json.loads(ptext) if ptext else None
    except ValueError:
        cj = None
    scripts = (cj or {}).get("scripts") or {}
    disp = exp.repo.display(posixpath.join(wd, "composer.json"))
    no_scripts = "--no-scripts" in rest
    if sub in ("run-script", "run"):
        names = [x for x in rest if not x.startswith("-")]
        targets = names[:1]
    elif sub in COMPOSER_EVENTS:
        if no_scripts:
            u.notes.append("--no-scripts: no composer scripts run")
            return
        targets = [e for e in COMPOSER_EVENTS[sub] if e in scripts]
        u.notes.append("dependency plugins may also run code (not visible here)")
        if not targets:
            return
    elif sub in scripts:
        targets = [sub]
    else:
        u.tool, u.sub = "composer", sub
        return
    if cj is None:
        u.unresolved.append("no readable composer.json")
        return
    res.add_def(f"{disp} (scripts)", json.dumps({"scripts": scripts}, indent=2)[:3000], disp)
    seen = set()

    def run(sname, depth=0):
        if sname in seen or depth > 15:
            return
        seen.add(sname)
        if sname not in scripts:
            u.unresolved.append(f"composer script {sname!r} not defined")
            return
        body = scripts[sname]
        cmds = body if isinstance(body, list) else [body]
        ln = _line_of(ptext or "", json.dumps(sname))
        for c in cmds:
            c = str(c)
            c2 = ctx.child(Prov(f"composer script {sname}", disp, ln))
            c2.cwd = wd
            if c.startswith("@php "):
                exp.script("php " + c[5:], c2, res)
            elif c.startswith("@composer "):
                exp.script("composer " + c[10:], c2, res)
            elif c.startswith("@putenv "):
                continue
            elif c.startswith("@"):
                run(c[1:].split()[0], depth + 1)
            elif re.match(r"^[A-Za-z_\\][\w\\]*::\w+$", c):
                exp._emit(res, c2, f"PHP callback {c}", ["php", c], [], [f"PHP callback {c} not resolved"],
                          lang="php", kind="inline-code", tool="php")
            else:
                exp.script(c, c2, res)

    for t in targets:
        run(t)


# ====================================================================== nox / invoke (Python ast)
def _decorated(fn, names):
    for d in fn.decorator_list:
        target = d.func if isinstance(d, ast.Call) else d
        dotted = ast.unparse(target) if hasattr(ast, "unparse") else ""
        if dotted.split(".")[-1] in names:
            return d
    return None


def nox(exp, name, argv, ctx, env, res, reds, unres, text, via_python=False):
    a = argv[1:] if not via_python else argv
    sessions, nfile, posargs = [], "noxfile.py", []
    if "--" in a:
        posargs = a[a.index("--") + 1:]
        a = a[:a.index("--")]
    i = 0
    while i < len(a):
        if a[i] in ("-s", "-e", "--session", "--sessions") :
            i += 1
            while i < len(a) and not a[i].startswith("-"):
                sessions.append(a[i])
                i += 1
            continue
        if a[i] in ("-f", "--noxfile") and i + 1 < len(a):
            nfile = a[i + 1]
            i += 2
            continue
        i += 1
    u = _runner_unit(exp, res, ctx, text, argv if not via_python else ["nox"] + argv, reds, unres)
    src = exp.repo.read(posixpath.join(ctx.cwd, nfile))
    if src is None:
        u.unresolved.append(f"no readable {nfile}")
        return
    try:
        tree = ast.parse(src)
    except SyntaxError:
        u.unresolved.append(f"{nfile} does not parse")
        return
    disp = exp.repo.display(posixpath.join(ctx.cwd, nfile))
    defs = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            d = _decorated(node, {"session"})
            if d is not None:
                sname = node.name
                if isinstance(d, ast.Call):
                    for k in d.keywords:
                        if k.arg == "name" and isinstance(k.value, ast.Constant):
                            sname = k.value.value
                defs[sname] = node
                defs.setdefault(node.name.replace("_", "-"), node)
    if not sessions:
        sessions = [k for k in defs if k == defs[k].name or k not in [n.name for n in defs.values()]][:]
        u.notes.append("nox without -s runs every session")
    for s in sessions:
        fn = defs.get(s) or defs.get(s.split("(")[0])
        if fn is None:
            u.unresolved.append(f"nox session {s!r} not found in {disp}")
            continue
        seg = ast.get_source_segment(src, fn) or ""
        res.add_def(f"{disp} (session {s})", seg[:3000], disp)
        c2 = ctx.child(Prov(f"nox session {s}", disp, fn.lineno))
        for call in ast.walk(fn):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and \
                    call.func.attr in ("run", "run_always", "run_install"):
                vals = []
                ok = True
                for arg in call.args:
                    if isinstance(arg, ast.Starred) and "posargs" in ast.unparse(arg):
                        vals += posargs
                        continue
                    v = arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None
                    if v is None:
                        ok = False
                        vals.append("<computed>")
                    else:
                        vals.append(v)
                c3 = ctx.child(Prov(f"nox session {s}: session.{call.func.attr}", disp, call.lineno))
                if vals:
                    exp.dispatch(vals, vals, c3, c3.env, res, [], [] if ok else ["nox session.run with computed args"],
                                 None, [])
        exp.inline_code("python", seg, c2, res, label=f"{disp} session {s}")


def invoke(exp, name, argv, ctx, env, res, reds, unres, text):
    a = argv[1:]
    goals, tfile = [], "tasks.py"
    i = 0
    while i < len(a):
        if a[i] in ("-c", "--collection") and i + 1 < len(a):
            tfile = a[i + 1] + ".py"
            i += 2
            continue
        if not a[i].startswith("-") and (not goals or not a[i - 1].startswith("--")):
            goals.append(a[i])
        i += 1
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    src = exp.repo.read(posixpath.join(ctx.cwd, tfile))
    if src is None:
        u.unresolved.append(f"no readable {tfile}")
        return
    try:
        tree = ast.parse(src)
    except SyntaxError:
        u.unresolved.append(f"{tfile} does not parse")
        return
    disp = exp.repo.display(posixpath.join(ctx.cwd, tfile))
    defs = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and _decorated(node, {"task"}) is not None:
            defs[node.name.replace("_", "-")] = node
            defs[node.name] = node
    done = set()

    def run(g, depth=0):
        fn = defs.get(g)
        if fn is None:
            u.unresolved.append(f"invoke task {g!r} not found in {disp}")
            return
        if fn.name in done or depth > 10:
            return
        done.add(fn.name)
        d = _decorated(fn, {"task"})
        pre, post = [], []
        if isinstance(d, ast.Call):
            pre = [ast.unparse(x) for x in d.args]
            for k in d.keywords:
                if k.arg in ("pre", "post") and isinstance(k.value, (ast.List, ast.Tuple)):
                    (pre if k.arg == "pre" else post).extend(ast.unparse(x) for x in k.value.elts)
        for p in pre:
            run(p.split("(")[0], depth + 1)
        seg = ast.get_source_segment(src, fn) or ""
        res.add_def(f"{disp} (task {g})", seg[:3000], disp)
        for call in ast.walk(fn):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in ("run", "sudo") \
                    and call.args:
                from .inline import _lit
                s = _lit(call.args[0])
                c3 = ctx.child(Prov(f"invoke task {g}: c.{call.func.attr}", disp, call.lineno))
                if s is not None:
                    exp.script(("sudo " if call.func.attr == "sudo" else "") + s, c3, res)
        exp.inline_code("python", seg, ctx.child(Prov(f"invoke task {g}", disp, fn.lineno)), res,
                        label=f"{disp} task {g}")
        for p in post:
            run(p.split("(")[0], depth + 1)

    for g in goals:
        run(g)


def python_module(exp, mod, args, ctx, res, unit):
    if mod == "nox":
        nox(exp, "nox", args, ctx, ctx.env, res, [], [], " ".join(["python", "-m", "nox"] + args), via_python=True)
    elif mod in ("invoke",):
        invoke(exp, "invoke", ["invoke"] + args, ctx, ctx.env, res, [], [], "python -m invoke " + " ".join(args))


# ====================================================================== rake (Ruby block scan)
_RB_OPEN = re.compile(r"(\bdo\b(\s*\|[^|]*\|)?\s*$)|^\s*(if|unless|while|until|case|begin|def|class|module)\b|"
                      r"\{\s*(\|[^|]*\|)?\s*$")
_RB_END = re.compile(r"^\s*(end\b|\})")


def rake(exp, name, argv, ctx, env, res, reds, unres, text):
    goals = [a for a in argv[1:] if not a.startswith("-") and "=" not in a]
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    path = None
    for n in ("Rakefile", "rakefile", "Rakefile.rb", "rakefile.rb"):
        if exp.repo.exists(posixpath.join(ctx.cwd, n)):
            path = posixpath.join(ctx.cwd, n)
            break
    src = exp.repo.read(path) if path else None
    if src is None:
        u.unresolved.append("no readable Rakefile")
        return
    disp = exp.repo.display(path)
    tasks = _parse_rake(src)
    goals = goals or ["default"]
    done = set()

    def run(g, depth=0):
        g = g.split("[")[0]
        t = tasks.get(g)
        if t is None:
            u.unresolved.append(f"rake task {g!r} not found in {disp}")
            return
        if g in done or depth > 15:
            return
        done.add(g)
        for dep in t["deps"]:
            dd = dep if ":" in dep or dep in tasks else (t["ns"] + ":" + dep if t["ns"] else dep)
            run(dd if dd in tasks else dep, depth + 1)
        res.add_def(f"{disp} (task {g})", t["src"][:3000], disp)
        exp.inline_code("ruby", t["src"], ctx.child(Prov(f"rake task {g}", disp, t["line"])), res,
                        label=f"{disp} task {g}")

    for g in goals:
        run(g)
    u.notes.append("Rakefile tasks are Ruby code; shell calls inside were extracted, other Ruby is shown as code")


def _parse_rake(src):
    lines = src.split("\n")
    tasks, ns_stack = {}, []
    depth_stack = []          # what each open block is: ("ns", name) | ("task", name) | ("other",)
    cur_task = None
    for i, line in enumerate(lines):
        s = line.split("#", 1)[0].rstrip() if not re.search(r"[\"'].*#.*[\"']", line) else line.rstrip()
        m_ns = re.match(r"^\s*namespace\s+[:\"']?([\w-]+)[\"']?\s+do\b", s)
        m_task = re.match(r"^\s*(?:task|file|multitask)\s+[:\"']?([\w:-]+)[\"']?\s*(?:(?:=>|,)\s*\[?([^\]]*?)\]?)?"
                          r"(?:\s+do\b.*|\s*\{.*)?$", s) or \
            re.match(r"^\s*task\s+([\w-]+):\s*\[?([^\]]*?)\]?(?:\s+do\b.*)?$", s)
        if m_ns:
            depth_stack.append(("ns", m_ns.group(1)))
            ns_stack.append(m_ns.group(1))
            continue
        if m_task and cur_task is None:
            tname = m_task.group(1).lstrip(":")
            full = ":".join(ns_stack + [tname])
            deps = re.findall(r"[:\"']?([\w:-]+)[\"']?", m_task.group(2) or "")
            t = {"deps": [d for d in deps if d], "line": i + 1, "src": line, "ns": ":".join(ns_stack)}
            tasks[full] = t
            if re.search(r"\bdo\b(\s*\|[^|]*\|)?\s*$", s) or s.rstrip().endswith("{"):
                depth_stack.append(("task", full))
                cur_task = full
            continue
        if cur_task:
            tasks[cur_task]["src"] += "\n" + line
        if _RB_END.match(s):
            if depth_stack:
                kind = depth_stack.pop()
                if kind[0] == "ns" and ns_stack:
                    ns_stack.pop()
                if kind[0] == "task":
                    cur_task = None
            continue
        if _RB_OPEN.search(s):
            depth_stack.append(("other",))
    return tasks


# ====================================================================== cargo / cargo-make
def cargo(exp, name, argv, ctx, env, res, reds, unres, text):
    if len(argv) > 1 and argv[1] == "make":
        return cargo_make(exp, "cargo-make", argv[1:], ctx, env, res, reds, unres, text)
    return False


def cargo_make(exp, name, argv, ctx, env, res, reds, unres, text):
    a = argv[1:]
    mfile = "Makefile.toml"
    goals = []
    i = 0
    while i < len(a):
        if a[i] in ("--makefile",) and i + 1 < len(a):
            mfile = a[i + 1]
            i += 2
            continue
        if a[i] in ("-t", "--task") and i + 1 < len(a):
            goals.append(a[i + 1])
            i += 2
            continue
        if not a[i].startswith("-"):
            goals.append(a[i])
            i += 1
            break
        i += 1
    targs = a[i:]
    u = _runner_unit(exp, res, ctx, text, ["cargo", "make"] + a if name == "cargo-make" else argv, reds, unres)
    u.tool, u.sub = "cargo-make", ""
    src = exp.repo.read(posixpath.join(ctx.cwd, mfile))
    if src is None or tomllib is None:
        u.unresolved.append(f"no readable {mfile}")
        return
    try:
        data = tomllib.loads(src)
    except Exception:
        u.unresolved.append(f"{mfile} does not parse")
        return
    disp = exp.repo.display(posixpath.join(ctx.cwd, mfile))
    tasks = data.get("tasks", {}) or {}
    envv = {k: str(v) for k, v in (data.get("env", {}) or {}).items() if not isinstance(v, dict)}
    goals = goals or ["default"]
    done = set()

    def sub(s):
        return re.sub(r"\$\{(\w+)\}", lambda m: envv.get(m.group(1), m.group(0)), str(s))

    def run(t, depth=0):
        if t in done or depth > 15:
            return
        task = tasks.get(t)
        if task is None:
            u.unresolved.append(f"cargo-make task {t!r} not in {disp} (may be a built-in task)")
            return
        done.add(t)
        for dep in task.get("dependencies", []) or []:
            run(dep if isinstance(dep, str) else dep.get("name", ""), depth + 1)
        ln = _line_of(src, f"[tasks.{t}]")
        res.add_def(f"{disp} (task {t})", _toml_table(src, f"tasks.{t}"), disp)
        c2 = ctx.child(Prov(f"cargo-make task {t}", disp, ln))
        if task.get("command"):
            argv2 = [sub(task["command"])] + [sub(x) for x in task.get("args", [])] + (targs if t == goals[0] else [])
            exp.dispatch(argv2, argv2, c2, c2.env, res, [], [], None, [])
        sc = task.get("script")
        if sc:
            if isinstance(sc, list):
                sc = "\n".join(sc)
            if isinstance(sc, dict):
                if "file" in sc:
                    body = exp.repo.read(posixpath.join(ctx.cwd, sc["file"]))
                    if body:
                        exp.script(body, c2, res)
                    continue_ = True
                sc = "\n".join(sc.get("main", [])) if isinstance(sc.get("main"), list) else sc.get("main", "")
            runner = str(task.get("script_runner", "")).lstrip("@")
            if runner and runner not in ("shell", "sh", "bash"):
                exp.inline_code({"rust": "rust", "duckscript": "duckscript"}.get(runner, runner), sub(sc), c2, res,
                                label=disp)
            else:
                exp.script(sub(sc), c2, res)
        rt = task.get("run_task")
        if rt:
            run(rt if isinstance(rt, str) else rt.get("name", ""), depth + 1)

    for g in goals:
        run(g)


def _toml_table(src, table):
    lines = src.split("\n")
    out, keep = [], False
    for l in lines:
        s = l.strip()
        if s.startswith("[") and not s.startswith("[["):
            keep = s == f"[{table}]" or s.startswith(f"[{table}.")
        if keep:
            out.append(l)
    return "\n".join(out).strip()[:2500]


# ====================================================================== gradle
def gradle(exp, name, argv, ctx, env, res, reds, unres, text):
    goals = [a for a in argv[1:] if not a.startswith("-")]
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    u.tool, u.sub = "gradle", ""
    src, path = None, None
    for n in ("build.gradle.kts", "build.gradle"):
        p = posixpath.join(ctx.cwd, n)
        t = exp.repo.read(p)
        if t is not None:
            src, path = t, p
            break
    if src is None:
        u.unresolved.append("no readable build.gradle(.kts)")
        return
    disp = exp.repo.display(path)
    done = set()

    def run(g, depth=0):
        if g in done or depth > 10:
            return
        done.add(g)
        block, ln = _gradle_task_block(src, g)
        if block is None:
            u.unresolved.append(f"gradle task {g!r} not found in {disp} (may come from a plugin)")
            return
        for dep in re.findall(r"dependsOn\s*\(?\s*[\"']([\w:-]+)[\"']", block):
            run(dep, depth + 1)
        res.add_def(f"{disp} (task {g})", block[:3000], disp)
        c2 = ctx.child(Prov(f"gradle task {g}", disp, ln))
        for m in re.finditer(r"commandLine\s*\(?\s*((?:[\"'][^\"']*[\"']\s*,?\s*)+)\)?", block):
            vals = re.findall(r"[\"']([^\"']*)[\"']", m.group(1))
            if vals:
                exp.dispatch(vals, vals, c2, c2.env, res, [], [], None, [])
        exp.inline_code("gradle", block, c2, res, label=f"{disp} task {g}")

    for g in goals:
        run(g)
    u.notes.append("gradle task bodies are Groovy/Kotlin code: shown as code; plugins may add hidden actions")


def _gradle_task_block(src, g):
    pats = [r"tasks\.register(?:<[\w.]+>)?\(\s*[\"']" + re.escape(g) + r"[\"']",
            r"\btask\s+" + re.escape(g) + r"\b", r"\btask\s*\(\s*[\"']" + re.escape(g) + r"[\"']",
            r"tasks\.named(?:<[\w.]+>)?\(\s*[\"']" + re.escape(g) + r"[\"']"]
    for p in pats:
        m = re.search(p, src)
        if not m:
            continue
        j = src.find("{", m.end())
        nl = src.find("\n", m.end())
        if j < 0 or (nl >= 0 and j > nl + 200):
            return src[m.start():nl if nl > 0 else len(src)], src.count("\n", 0, m.start()) + 1
        depth, k = 0, j
        while k < len(src):
            if src[k] == "{":
                depth += 1
            elif src[k] == "}":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        return src[m.start():k + 1], src.count("\n", 0, m.start()) + 1
    return None, None


# ====================================================================== git aliases
GIT_GLOBAL_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def git(exp, name, argv, ctx, env, res, reds, unres, text):
    i, gdir, cfg_inline = 1, ctx.cwd, {}
    while i < len(argv) and argv[i].startswith("-"):
        a = argv[i]
        if a == "-C" and i + 1 < len(argv):
            gdir = exp.repo.abspath(argv[i + 1], gdir)
            i += 2
            continue
        if a == "-c" and i + 1 < len(argv):
            if "=" in argv[i + 1]:
                k, v = argv[i + 1].split("=", 1)
                cfg_inline[k.lower()] = v
            i += 2
            continue
        if a in GIT_GLOBAL_VALUE and i + 1 < len(argv):
            i += 2
            continue
        i += 1
    if i >= len(argv):
        return False
    sub = argv[i]
    aliases = {}
    for cfgp in ("~/.gitconfig", "~/.config/git/config"):
        t = exp.repo.read(cfgp)
        if t:
            aliases.update(_git_aliases(t, exp.repo.display(exp.repo.abspath(cfgp))))
    d, _ = exp.repo.find_up([".git/config"], gdir)
    if d:
        t = exp.repo.read(posixpath.join(d, ".git/config"))
        if t:
            aliases.update(_git_aliases(t, exp.repo.display(posixpath.join(d, ".git/config"))))
    for k, v in cfg_inline.items():
        if k.startswith("alias."):
            aliases[k[6:]] = (v, "git -c", None)
    if sub not in aliases or ("git:" + sub) in ctx.expanding:
        return False
    val, f, ln = aliases[sub]
    u = _runner_unit(exp, res, ctx, text, argv, reds, unres)
    u.tool, u.sub = "git", sub
    res.add_def(f"{f} (alias {sub})", f"[alias]\n\t{sub} = {val}", f)
    c2 = ctx.child(Prov(f"git alias {sub}", f, ln))
    c2.expanding.add("git:" + sub)
    c2.cwd = gdir
    rest = argv[i + 1:]
    if val.startswith("!"):
        exp.script(val[1:] + (" " + " ".join(shlex.quote(x) for x in rest) if rest else ""), c2, res)
    else:
        try:
            parts = shlex.split(val)
        except ValueError:
            parts = val.split()
        argv2 = ["git"] + parts + rest
        exp.dispatch(argv2, argv2, c2, c2.env, res, reds, [], None, [])
    return True


def _git_aliases(text, disp):
    out, sect = {}, None
    for i, line in enumerate(text.split("\n"), 1):
        s = line.strip()
        if s.startswith("["):
            sect = s.strip("[]").strip().lower()
            continue
        if sect == "alias" and "=" in s and not s.startswith(("#", ";")):
            k, v = s.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] == '"':
                v = v[1:-1].replace('\\"', '"')
            out[k.strip()] = (v, disp, i)
    return out
