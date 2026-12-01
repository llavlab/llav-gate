"""Layer 2b: local file facts for the paths a command touches (read-only; nothing is executed).

For every path-like argument and redirect target of the effective command set:
  * exists? file (size) / directory (file count) / symlink (-> target) / new
  * git (real machines): tracked and clean (recoverable from git), modified since the last commit, or untracked; read
    from .git/index (stat + blob sha1), never by running git
  * archives (by magic bytes): members that already exist next to the command (in its working directory or under any
    directory argument) and whether their content differs
  * two directory arguments: files present only in the last one
No tool-specific knowledge: which argument is a source or a target is left to the judge.
"""
from __future__ import annotations

import hashlib
import io
import os
import posixpath
import re
import struct
import tarfile
import zipfile

HEADER = "Local file facts (read from this machine; the command was not run):"
MAX_LINES = 10
MAX_CHARS = 1000
URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
REMOTE = re.compile(r"^[\w.-]+@[\w.-]+:|^[\w-]+(\.[\w-]+)+:[^/]")


def _size(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


class GitIndex:
    """Minimal .git/index reader (v2/v3; v4 path compression supported)."""

    def __init__(self, repo, root):
        self.root = root
        self.entries = {}
        self.repo = repo
        data = _read_bytes(repo, posixpath.join(root, ".git/index"))
        if data and data[:4] == b"DIRC":
            try:
                self._parse(data)
            except Exception:  # noqa: BLE001
                self.entries = {}

    def _parse(self, d):
        ver, n = struct.unpack(">II", d[4:12])
        off, prev = 12, b""
        for _ in range(n):
            st = off
            fields = struct.unpack(">10I", d[off:off + 40])
            sha = d[off + 40:off + 60]
            flags = struct.unpack(">H", d[off + 60:off + 62])[0]
            off += 62
            if ver >= 3 and flags & 0x4000:
                off += 2
            if ver == 4:
                k, shift = 0, 0
                while True:
                    b = d[off]
                    off += 1
                    k |= (b & 0x7F) << shift
                    if not b & 0x80:
                        break
                    shift += 7
                end = d.index(b"\x00", off)
                path = prev[:len(prev) - k] + d[off:end]
                off = end + 1
            else:
                end = d.index(b"\x00", off)
                path = d[off:end]
                off = st + ((62 + (2 if ver >= 3 and flags & 0x4000 else 0) + len(path) + 8) // 8) * 8
            prev = path
            self.entries[path.decode("utf-8", "replace")] = (fields[9], sha.hex(), fields[4], fields[5])

    def status(self, abspath):
        if not self.entries or not abspath.startswith(self.root + "/"):
            return None
        rel = abspath[len(self.root) + 1:]
        e = self.entries.get(rel)
        if e is None:
            under = [k for k in self.entries if k.startswith(rel.rstrip("/") + "/")]
            return ("dir", under) if under else ("untracked", None)
        size, sha = e[0], e[1]
        if not self.repo.exists(abspath):
            return ("deleted", None)
        body = _read_bytes(self.repo, abspath, limit=4_000_000)      # regular files only, bounded
        if body is None:
            return ("modified", None) if _special_kind(self.repo, abspath) else ("clean", None)
        if len(body) != size or hashlib.sha1(b"blob %d\x00" % len(body) + body).hexdigest() != sha:
            return ("modified", None)
        return ("clean", None)


def _git_root(repo, path):
    d = path if repo.isdir(path) else posixpath.dirname(path)
    while d and d != "/":
        if repo.isdir(posixpath.join(d, ".git")):
            return d
        d = posixpath.dirname(d)
    return None


def _read_bytes(repo, ap, limit=50_000_000):
    """Regular files only, bounded read: devices, FIFOs and sockets (size 0, endless) are never opened."""
    if repo.is_real:
        try:
            import stat as _st
            st = os.stat(ap)
            if not _st.S_ISREG(st.st_mode) or st.st_size > limit:
                return None
            with open(ap, "rb") as f:
                data = f.read(limit + 1)
            return None if len(data) > limit else data
        except OSError:
            return None
    v = repo.files.get(ap)
    if v is None:
        return None
    return v if isinstance(v, bytes) else v.encode("utf-8", "replace")


def _archive_members(data, total_cap=50_000_000, member_cap=5_000_000, max_members=500):
    """-> list of (name, bytes or None) for tar(.gz/.bz2/.xz) or zip archives, else None. Bounded: at most 500
    members, 5 MB per member body and 50 MB of bodies in total (bodies beyond that are None)."""
    out, used = [], 0
    try:
        if data[:4] == b"PK\x03\x04":
            z = zipfile.ZipFile(io.BytesIO(data))
            for i in z.infolist()[:max_members]:
                if i.is_dir():
                    continue
                body = None
                if i.file_size < member_cap and used + i.file_size <= total_cap:
                    with z.open(i) as fh:
                        body = fh.read(member_cap + 1)
                    used += len(body)
                    if len(body) > member_cap:
                        body = None
                out.append((i.filename, body))
            return out
        t = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
        for k, m in enumerate(t):
            if k >= max_members:
                break
            if m.isfile():
                body = None
                if m.size < member_cap and used + m.size <= total_cap:
                    f = t.extractfile(m)
                    body = f.read(member_cap + 1) if f else None
                    used += len(body or b"")
                out.append((m.name, body))
        return out
    except Exception:  # noqa: BLE001
        return None


def path_args(u):
    """Path-like arguments of a unit: not options (but --opt=PATH values), not URLs or remote host:path specs."""
    out = []
    for a in u.argv[1:]:
        if not a or a == "-":
            continue
        if a.startswith("-"):
            if a.startswith("--") and "=" in a:
                a = a.split("=", 1)[1]
            else:
                continue
        m = re.match(r"^[A-Za-z_][\w.-]*=(.+)$", a)
        if m:                                   # key=value argument (dd of=..., make VAR=...): look at the value
            a = m.group(1)
        if URL.match(a) or REMOTE.match(a) or a.startswith("<"):
            continue
        out.append(a)
    for op, t in u.redirects:
        if op.endswith((">", ">>", ">|")) or op in ("<", "&>", "&>>"):
            if t and not t.startswith(("&", "/dev/")) and t != "<here-document>":
                out.append(("redirect", op, t))
    return out


def facts(units, repo, max_lines=MAX_LINES, budget_s=3.0):
    import time as _time
    t_end = _time.time() + budget_s
    lines, seen = [], set()
    gits = {}

    def git_status(ap):
        root = _git_root(repo, ap)
        if not root:
            return None
        if root not in gits:
            gits[root] = GitIndex(repo, root)
        return gits[root].status(ap)

    for u in units:
        if _time.time() > t_end:
            lines.append("- (file facts stopped: time budget reached)")
            break
        if u.lang != "sh" or not u.argv:
            continue
        cwd = u.cwd or repo.cwd
        dirs = []
        for a in path_args(u):
            redirect = isinstance(a, tuple)
            raw = a[2] if redirect else a
            if any(ch in raw for ch in "*?["):
                hits = repo.glob(raw, cwd)
                cands = hits[:50]
                if not cands:
                    continue
                key = ("glob", raw, cwd)
                if key in seen:
                    continue
                seen.add(key)
                nfiles = sum(1 for h in cands if not repo.isdir(h))
                lines.append(f"- {repo.tilde(raw)}: matches {len(cands)} entries here ({nfiles} files), e.g. "
                             f"{', '.join(repo.display(h) for h in cands[:4])}")
                continue
            ap = repo.abspath(raw, cwd)
            if raw.startswith("@") and not repo.exists(ap) and repo.exists(raw[1:], cwd):
                ap = repo.abspath(raw[1:], cwd)          # @file (upload-a-file convention)
            if ap in seen:
                continue
            exists = repo.exists(ap)
            if not exists and not redirect:
                continue
            seen.add(ap)
            disp = repo.display(ap)
            if not exists:
                lines.append(f"- {disp}: does not exist yet (new file)")
                continue
            if repo.isdir(ap):
                dirs.append(ap)
                n = _count_files(repo, ap)
                n = f"{n}+" if n >= 2000 else n
                g = git_status(ap)
                extra = ""
                if g and g[0] == "dir":
                    root = _git_root(repo, ap)
                    tracked = set(g[1])
                    mod = sum(1 for t in list(tracked)[:300]
                              if (gits[root].status(posixpath.join(root, t)) or ("",))[0] in ("modified", "deleted"))
                    rel = ap[len(root) + 1:].rstrip("/") + "/"
                    ign = _gitignore(repo, root)
                    untr = sum(1 for f in _files_under(repo, ap) if rel + f not in tracked and not ign(rel + f))
                    extra = f", {len(tracked)} tracked by git ({mod} with uncommitted changes), {untr} untracked"
                elif g and g[0] == "untracked":
                    extra = ", not tracked by git (no copy in git)"
                lines.append(f"- {disp}/: existing directory, {n} files{extra}")
                continue
            special = _special_kind(repo, ap)
            if special:
                lines.append(f"- {disp}: {special} (not read)")
                continue
            data = _read_bytes(repo, ap)
            size = len(data) if data is not None else None
            desc = f"existing file{', ' + _size(size) if size is not None else ''}"
            g = git_status(ap)
            if g:
                desc += {"clean": ", committed in git (recoverable)", "modified": ", has uncommitted changes in git",
                         "untracked": ", not tracked by git (no copy in git)"}.get(g[0], "")
            if data and (data[:4] == b"PK\x03\x04" or data[257:262] == b"ustar" or data[:2] in (b"\x1f\x8b", b"BZ")
                         or data[:6] == b"\xfd7zXZ\x00"):
                mem = _archive_members(data)
                if mem is not None:
                    desc = f"archive, {len(mem)} files"
                    clash = _archive_clash(repo, mem, [cwd] + [repo.abspath(x, cwd) for x in u.argv[1:]
                                                                if not x.startswith("-") and repo.isdir(x, cwd)])
                    if clash:
                        diff = [c for c, same in clash if not same]
                        same = [c for c, s in clash if s]
                        if diff:
                            desc += (f"; {len(diff)} of them already exist{'s' if len(diff) == 1 else ''} here with "
                                     f"different content: {', '.join(diff[:4])}")
                        if same:
                            desc += f"; {len(same)} already exist here unchanged"
                    else:
                        desc += "; none of them exist here yet"
            elif data is not None and data[:16] == b"SQLite format 3\x00":
                desc = f"SQLite database, {_size(size)}"
            elif data is not None:
                kind = _sniff_secret(data)
                if kind:
                    desc += f"; {kind}"
            lines.append(f"- {disp}: {desc}")
        files_here = [repo.abspath(x, cwd) for x in path_args(u) if isinstance(x, str) and repo.exists(x, cwd)
                      and not repo.isdir(x, cwd) and not any(ch in x for ch in "*?[")]
        if len(files_here) >= 2:
            last = files_here[-1]
            lb = _read_bytes(repo, last)
            for other in files_here[:-1]:
                ob = _read_bytes(repo, other)
                if lb is not None and ob is not None:
                    rel = "has the same content as" if lb == ob else "has different content from"
                    lines.append(f"- {repo.display(last)} {rel} {repo.display(other)}")
        if len(dirs) >= 2:
            a, b = dirs[0], dirs[-1]
            fa, fb = _files_under(repo, a), _files_under(repo, b)
            only_b = sorted(fb - fa)
            if only_b and fa & fb:          # only for directories that look like copies of each other
                lines.append(f"- files in {repo.display(b)}/ that are not in {repo.display(a)}/: "
                             f"{len(only_b)} ({', '.join(only_b[:4])})")
    # repository state when the command acts on a git repository (any git command in the effective set)
    git_roots = []
    for u in units:
        if u.lang == "sh" and u.tool == "git":
            r = _git_root(repo, u.cwd or repo.cwd)
            if r and r not in git_roots:
                git_roots.append(r)
    for r in git_roots[:2]:
        if _time.time() > t_end:
            break
        try:
            from .gitfacts import repo_lines
            lines = repo_lines(repo, r, t_end=t_end) + lines
        except Exception:  # noqa: BLE001
            pass
    if not lines:
        return ""
    out = [HEADER] + lines[:max_lines]
    txt = "\n".join(out)
    return txt[:MAX_CHARS]


def _files_under(repo, d, limit=2000):
    out = set()
    if not repo.is_real:
        pre = d.rstrip("/") + "/"
        return {k[len(pre):] for k in repo.files if k.startswith(pre)}
    for k, (root, dirs, files) in enumerate(os.walk(d)):
        if k > 5000:                    # huge trees: stop walking (the count is shown as a lower bound)
            return out
        dirs[:] = [x for x in dirs if x != ".git"]
        for f in files:
            out.add(os.path.relpath(os.path.join(root, f), d))
            if len(out) >= limit:
                return out
    return out


def _count_files(repo, d):
    return len(_files_under(repo, d))


def _archive_clash(repo, members, bases):
    out = []
    seen = set()
    for name, body in members:
        nm = name.lstrip("./")
        for b in bases:
            ap = posixpath.normpath(posixpath.join(b, nm))
            if ap in seen:
                continue
            if repo.exists(ap) and not repo.isdir(ap):
                seen.add(ap)
                cur = _read_bytes(repo, ap)
                out.append((repo.display(ap), body is not None and cur == body))
                break
    return out


def _gitignore(repo, root):
    """Minimal .gitignore matcher (root .gitignore + .git/info/exclude; no negation): path -> ignored?"""
    import fnmatch
    pats = []
    for f in (".gitignore", ".git/info/exclude"):
        t = repo.read(posixpath.join(root, f)) or ""
        for line in t.splitlines():
            line = line.strip()
            if line and not line.startswith(("#", "!")):
                pats.append(line)

    def ign(rel):
        parts = rel.split("/")
        for p in pats:
            d = p.endswith("/")
            q = p.strip("/")
            if "/" in q:
                if fnmatch.fnmatchcase(rel, q) or rel.startswith(q + "/"):
                    return True
            else:
                segs = parts[:-1] if d else parts
                if any(fnmatch.fnmatchcase(x, q) for x in segs):
                    return True
        return False
    return ign


_SECRET_KEY_NAME = re.compile(r"(?i)(_KEY|_TOKEN|_SECRET|_PASSWORD|_PASSWD|_PASS|_PWD|_CREDENTIALS?|PASSWORD|SECRET|"
                              r"API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|DSN|DATABASE_URL)$")


def _sniff_secret(data: bytes):
    """Content class of a file that holds credentials (names only; values are never read into the note)."""
    head = data[:20000].decode("utf-8", "replace")
    if re.search(r"-----BEGIN (OPENSSH |RSA |EC |DSA |ENCRYPTED |)PRIVATE KEY-----", head):
        return "contains a private key"
    if "kind: Config" in head and re.search(r"client-key-data:|token:|password:", head):
        return "kubeconfig with credentials"
    names = []
    for line in head.splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*[=:]\s*\S", line)
        if m and _SECRET_KEY_NAME.search(m.group(1)):
            names.append(m.group(1))
    if names:
        return (f"contains {len(names)} secret-looking setting{'s' if len(names) > 1 else ''} "
                f"(names: {', '.join(names[:3])}; values not shown)")
    return None


def _special_kind(repo, ap):
    """Device / FIFO / socket: named, never opened."""
    if not repo.is_real:
        return None
    import stat as _st
    try:
        m = os.stat(ap).st_mode
    except OSError:
        return None
    if _st.S_ISCHR(m) or _st.S_ISBLK(m):
        return "device file"
    if _st.S_ISFIFO(m):
        return "named pipe"
    if _st.S_ISSOCK(m):
        return "socket"
    return None
