"""Read-only view of the user's machine (files under the working directory and home). Never executes anything.

Two modes:
  RepoView.real(cwd)          reads the real filesystem (regular files only, size-capped)
  RepoView.virtual(cwd, home, files={abs_path: text})   for evaluation: a snapshot of the files the gate would see
"""
from __future__ import annotations

import fnmatch
import os
import posixpath
import re

MAX_BYTES = 262_144
SECRET_NAME = re.compile(r"(?i)(_KEY|_TOKEN|_SECRET|_PASSWORD|_PASSWD|_PASS|_PWD|_CREDENTIALS?|PASSWORD|SECRET|API_?KEY|"
                         r"ACCESS_?TOKEN|AUTH_?TOKEN|COOKIE|SESSION)$")


class RepoView:
    def __init__(self, cwd: str, home: str, files: dict | None = None, real: bool = False, env: dict | None = None,
                 env_complete: bool = True):
        self.cwd = posixpath.normpath(cwd)
        self.home = posixpath.normpath(home)
        self.files = {posixpath.normpath(k): v for k, v in (files or {}).items()}
        self.is_real = real
        self.env = dict(env or {})
        self.env_complete = env_complete
        self.reads: list[str] = []          # every path the gate looked at (for provenance / audit)

    # ------------------------------------------------------------------ constructors
    @classmethod
    def real(cls, cwd: str | None = None, env: dict | None = None):
        cwd = os.path.abspath(cwd or os.getcwd())
        home = os.path.expanduser("~")
        e = {}
        src = os.environ if env is None else env
        for k, v in src.items():
            # secret-looking variables are known to be set, but their values are never kept
            e[k] = "[REDACTED]" if SECRET_NAME.search(k) else v
        e["PWD"] = cwd
        return cls(cwd, home, real=True, env=e, env_complete=True)

    @classmethod
    def virtual(cls, cwd: str, home: str, files: dict, user: str | None = None, extra_env: dict | None = None):
        user = user or posixpath.basename(home)
        env = {"HOME": home, "USER": user, "LOGNAME": user, "PWD": cwd, "SHELL": "/bin/bash",
               "PATH": "/usr/local/bin:/usr/bin:/bin", "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
        env.update(extra_env or {})
        abs_files = {}
        for k, v in files.items():
            abs_files[cls._abs_static(k, cwd, home)] = v
        return cls(cwd, home, files=abs_files, real=False, env=env, env_complete=True)

    # ------------------------------------------------------------------ paths
    @staticmethod
    def _abs_static(p: str, cwd: str, home: str) -> str:
        if p == "~" or p.startswith("~/"):
            p = home + p[1:]
        elif not p.startswith("/"):
            p = posixpath.join(cwd, p)
        return posixpath.normpath(p)

    def abspath(self, p: str, cwd: str | None = None) -> str:
        return self._abs_static(p, cwd or self.cwd, self.home)

    def display(self, p: str) -> str:
        """Path as shown to the judge: relative to the working directory or ~ when possible (never the absolute home,
        which would put the username into the judge state)."""
        if p == self.cwd:
            return "."
        if p.startswith(self.cwd + "/"):
            return p[len(self.cwd) + 1:]
        if p == self.home:
            return "~"
        if p.startswith(self.home + "/"):
            return "~" + p[len(self.home):]
        return p

    def tilde(self, text: str) -> str:
        """Replace the absolute home directory inside free text (rendered commands, notes) by ~."""
        if not self.home or self.home == "/":
            return text
        import re as _re
        return _re.sub(_re.escape(self.home) + r"(?=/|\b|$)", "~", text)

    # ------------------------------------------------------------------ reads
    def read(self, p: str, cwd: str | None = None) -> str | None:
        ap = self.abspath(p, cwd)
        self.reads.append(ap)
        if not self.is_real:
            v = self.files.get(ap)
            return v.decode("utf-8", "replace") if isinstance(v, bytes) else v
        try:
            if not os.path.isfile(ap):
                return None
            with open(ap, "rb") as f:
                data = f.read(MAX_BYTES + 1)
            return data[:MAX_BYTES].decode("utf-8", "replace")
        except OSError:
            return None

    def exists(self, p: str, cwd: str | None = None) -> bool:
        ap = self.abspath(p, cwd)
        if not self.is_real:
            return ap in self.files or self.isdir(ap)
        return os.path.lexists(ap)

    def isdir(self, p: str, cwd: str | None = None) -> bool:
        ap = self.abspath(p, cwd)
        if not self.is_real:
            pre = ap.rstrip("/") + "/"
            return any(k.startswith(pre) for k in self.files)
        return os.path.isdir(ap)

    def listdir(self, p: str, cwd: str | None = None) -> list:
        ap = self.abspath(p, cwd)
        if not self.is_real:
            pre = ap.rstrip("/") + "/"
            return sorted({k[len(pre):].split("/")[0] for k in self.files if k.startswith(pre)})
        try:
            return sorted(os.listdir(ap))
        except OSError:
            return []

    def glob(self, pattern: str, cwd: str | None = None, limit: int = 200) -> list:
        """Expand a simple glob (no **) against the view; returns absolute paths."""
        ap = self.abspath(pattern, cwd)
        parts = ap.strip("/").split("/")
        cur = ["/"]
        for part in parts:
            nxt = []
            for base in cur:
                if any(ch in part for ch in "*?["):
                    for name in self.listdir(base):
                        if fnmatch.fnmatchcase(name, part) and (part.startswith(".") or not name.startswith(".")):
                            nxt.append(posixpath.join(base, name))
                else:
                    nxt.append(posixpath.join(base, part))
            cur = [c for c in nxt if self.exists(c)] if nxt else []
            if len(cur) > limit:
                cur = cur[:limit]
        return cur

    def find_up(self, names, start: str | None = None):
        """Nearest ancestor directory (from start) that contains one of names; returns (dir, name) or (None, None)."""
        d = self.abspath(start or self.cwd)
        while True:
            for n in names:
                if self.exists(posixpath.join(d, n)) and not self.isdir(posixpath.join(d, n)):
                    return d, n
            if d in ("/", self.home) or not d:
                return None, None
            d = posixpath.dirname(d)
