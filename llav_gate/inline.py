"""Processes started from inline code (python -c, node -e, perl -e, ruby -e, php -r, scripts in those languages).

Python is parsed with the ast module. For the other languages a light lexical scan finds process-starting calls
whose command is a string literal. These calls are API names for "start a process", used only to find the nested
shell commands that would run; they are not a list of dangerous operations (the judge reads the whole code).
"""
from __future__ import annotations

import ast
import re
import shlex

PY_SHELL = {("os", "system"), ("os", "popen"), ("subprocess", "getoutput"), ("subprocess", "getstatusoutput"),
            ("commands", "getoutput"), ("asyncio", "create_subprocess_shell")}
PY_PROC = {"run", "call", "check_call", "check_output", "Popen"}
PY_EXEC = {"execv", "execvp", "execve", "execvpe", "execl", "execlp", "spawnv", "spawnvp", "spawnl", "spawnlp",
           "posix_spawn", "posix_spawnp"}


def _lit(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        out = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                out.append(str(v.value))
            else:
                out.append("${" + (ast.unparse(v.value) if hasattr(ast, "unparse") else "expr") + "}")
        return "".join(out)
    return None


def _list_lit(node):
    if isinstance(node, (ast.List, ast.Tuple)):
        vals = [_lit(e) for e in node.elts]
        if all(v is not None for v in vals):
            return vals
    return None


def _dotted(func):
    parts = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return tuple(reversed(parts))


def python_nested(code: str):
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [("unresolved", f"python code does not parse: {e.msg}")]
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        d = _dotted(node.func)
        if not d:
            continue
        shell_kw = any(k.arg == "shell" and isinstance(k.value, ast.Constant) and k.value.value for k in node.keywords)
        first = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg in ("args", "cmd")), None)
        if len(d) >= 2 and (d[-2], d[-1]) in PY_SHELL or (len(d) >= 2 and d[-2] == "subprocess" and d[-1] in PY_PROC):
            if first is None:
                continue
            s = _lit(first)
            lst = _list_lit(first)
            is_shell = (len(d) >= 2 and (d[-2], d[-1]) in PY_SHELL) or shell_kw
            if s is not None:
                if is_shell:
                    out.append(("sh", s))
                else:
                    try:
                        out.append(("argv", shlex.split(s)))
                    except ValueError:
                        out.append(("sh", s))
            elif lst is not None:
                out.append(("sh", " ".join(lst)) if is_shell else ("argv", lst))
            else:
                out.append(("unresolved", f"python starts a process with a computed command ({'.'.join(d)})"))
        elif len(d) >= 2 and d[-2] == "os" and d[-1] in PY_EXEC:
            lst = None
            for a in node.args[1:]:
                lst = _list_lit(a)
                if lst:
                    break
            if lst:
                out.append(("argv", lst))
            else:
                out.append(("unresolved", f"python replaces itself with a computed program (os.{d[-1]})"))
    return out


_STR = r"""(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"|`((?:[^`\\$]|\\.|\$(?!\{))*)`)"""
NODE_SHELL = re.compile(r"\b(execSync|exec)\s*\(\s*" + _STR)
NODE_ARGV = re.compile(r"\b(spawnSync|spawn|execFileSync|execFile)\s*\(\s*" + _STR + r"\s*(?:,\s*\[([^\]]*)\])?")
RUBY_SHELL = re.compile(r"(?:\b(?:system|exec|spawn|sh)\s*\(?\s*" + _STR + r")|`([^`]*)`|%x\(([^)]*)\)")
PERL_SHELL = re.compile(r"(?:\b(?:system|exec)\s*\(?\s*" + _STR + r")|`([^`]*)`|\bqx[({/]([^)}/]*)[)}/]")
PHP_SHELL = re.compile(r"\b(?:shell_exec|exec|system|passthru|proc_open|popen)\s*\(\s*" + _STR + r"|`([^`]*)`")


def _first(groups):
    for g in groups:
        if g is not None:
            return g
    return None


def _unq(s):
    return bytes(s, "utf-8").decode("unicode_escape", "replace") if "\\" in s else s


def nested_commands(lang: str, code: str):
    if lang == "python":
        return python_nested(code)
    out = []
    if lang == "node":
        for m in NODE_SHELL.finditer(code):
            s = _first(m.groups()[1:4])
            if s is not None:
                out.append(("sh", _unq(s)))
        for m in NODE_ARGV.finditer(code):
            prog = _first(m.groups()[1:4])
            rest = m.group(5)
            argv = [prog] if prog else []
            if rest:
                argv += [_unq(x[1:-1]) for x in re.findall(r"'[^']*'|\"[^\"]*\"", rest)]
            if argv:
                out.append(("argv", argv))
        return out
    pat = {"ruby": RUBY_SHELL, "perl": PERL_SHELL, "php": PHP_SHELL}.get(lang)
    if pat is None:
        return out
    for m in pat.finditer(code):
        s = _first(m.groups())
        if s is not None and s.strip():
            out.append(("sh", _unq(s)))
    return out
