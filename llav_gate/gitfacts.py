"""Read-only git repository state, read straight from .git (git is never run): branches, unique commits per branch,
ahead/behind vs upstream, stash entries, reflog size. Used by the file-facts block when the effective command set
contains git commands (the repository is then the object the command acts on).

Objects: loose (zlib) and packed (.idx v2 + .pack, OFS/REF deltas applied). Commit walks are bounded.
Works on real repos and on virtual snapshots (RepoView files dict) alike.
"""
from __future__ import annotations

import posixpath
import struct
import zlib

MAX_WALK = 5000


class GitRepo:
    def __init__(self, repo, root):
        self.repo, self.root = repo, root
        self.gd = posixpath.join(root, ".git")
        self._packs = None
        self._cache = {}

    # ------------------------------------------------------------------ raw reads
    def _read(self, rel, limit=200_000_000):
        from .facts import _read_bytes
        return _read_bytes(self.repo, posixpath.join(self.gd, rel), limit)

    def _text(self, rel):
        b = self._read(rel, 5_000_000)
        return b.decode("utf-8", "replace") if b is not None else None

    def head(self):
        t = (self._text("HEAD") or "").strip()
        if t.startswith("ref: "):
            return t[5:], self.ref(t[5:])
        return None, t or None

    def refs(self):
        out = {}
        pk = self._text("packed-refs") or ""
        for line in pk.splitlines():
            if line and not line.startswith(("#", "^")):
                parts = line.split()
                if len(parts) == 2:
                    out[parts[1]] = parts[0]
        for base in ("refs/heads", "refs/remotes", "refs/tags", "refs/stash"):
            self._walk_refs(base, out)
        return out

    def _walk_refs(self, rel, out):
        ap = posixpath.join(self.gd, rel)
        if not self.repo.isdir(ap):
            t = self._text(rel)
            if t and len(t.strip()) == 40:
                out[rel] = t.strip()
            return
        for name in self.repo.listdir(ap):
            self._walk_refs(posixpath.join(rel, name), out)

    def ref(self, name):
        return self.refs().get(name)

    def reflog_len(self, rel="logs/HEAD"):
        t = self._text(rel)
        return len(t.splitlines()) if t else 0

    def upstream(self, branch):
        cfg = self._text("config") or ""
        short = branch.split("refs/heads/", 1)[-1]
        sect, remote, merge = None, None, None
        for line in cfg.splitlines():
            s = line.strip()
            if s.startswith("["):
                sect = s
                continue
            if sect == f'[branch "{short}"]' and "=" in s:
                k, v = (x.strip() for x in s.split("=", 1))
                if k == "remote":
                    remote = v
                elif k == "merge":
                    merge = v
        if remote and merge:
            return f"refs/remotes/{remote}/{merge.split('refs/heads/', 1)[-1]}"
        return None

    # ------------------------------------------------------------------ objects
    def _packs_list(self):
        if self._packs is None:
            self._packs = []
            pdir = posixpath.join(self.gd, "objects/pack")
            for n in self.repo.listdir(pdir):
                if n.endswith(".idx"):
                    idx = self._read(f"objects/pack/{n}", 200_000_000)
                    if idx and idx[:4] == b"\xfftOc" and struct.unpack(">I", idx[4:8])[0] == 2:
                        self._packs.append((n[:-4], idx, None))
        return self._packs

    def _pack_offset(self, idx, sha):
        nobj = struct.unpack(">I", idx[8 + 255 * 4:8 + 256 * 4])[0]
        b0 = sha[0]
        lo = struct.unpack(">I", idx[8 + (b0 - 1) * 4:8 + b0 * 4])[0] if b0 else 0
        hi = struct.unpack(">I", idx[8 + b0 * 4:12 + b0 * 4])[0]
        shas = 8 + 256 * 4
        while lo < hi:
            mid = (lo + hi) // 2
            s = idx[shas + mid * 20:shas + mid * 20 + 20]
            if s == sha:
                offs = shas + nobj * 20 + nobj * 4
                o = struct.unpack(">I", idx[offs + mid * 4:offs + mid * 4 + 4])[0]
                if o & 0x80000000:
                    big = offs + nobj * 4
                    k = o & 0x7FFFFFFF
                    o = struct.unpack(">Q", idx[big + k * 8:big + k * 8 + 8])[0]
                return o
            if s < sha:
                lo = mid + 1
            else:
                hi = mid
        return None

    def _pack_obj(self, name, pack, off, depth=0):
        if depth > 50:
            return None, None
        c = pack[off]
        typ = (c >> 4) & 7
        size = c & 15
        shift, i = 4, off + 1
        while c & 0x80:
            c = pack[i]
            size |= (c & 0x7F) << shift
            shift += 7
            i += 1
        if typ in (1, 2, 3, 4):
            return typ, zlib.decompressobj().decompress(pack[i:i + size * 2 + 1024], size)
        if typ == 6:                                       # OFS_DELTA
            c = pack[i]
            i += 1
            boff = c & 0x7F
            while c & 0x80:
                c = pack[i]
                i += 1
                boff = ((boff + 1) << 7) | (c & 0x7F)
            btyp, base = self._pack_obj(name, pack, off - boff, depth + 1)
        elif typ == 7:                                     # REF_DELTA
            bsha = pack[i:i + 20].hex()
            i += 20
            btyp, base = self._object(bsha, depth + 1)
        else:
            return None, None
        if base is None:
            return None, None
        delta = zlib.decompressobj().decompress(pack[i:i + size * 2 + 1024], size)
        return btyp, _apply_delta(base, delta)

    def _object(self, sha, depth=0):
        if sha in self._cache:
            return self._cache[sha]
        res = (None, None)
        raw = self._read(f"objects/{sha[:2]}/{sha[2:]}", 50_000_000)
        if raw is not None:
            try:
                d = zlib.decompress(raw)
                hdr, body = d.split(b"\x00", 1)
                res = ({b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}.get(hdr.split()[0]), body)
            except Exception:  # noqa: BLE001
                pass
        else:
            for i, (name, idx, pack) in enumerate(self._packs_list()):
                off = self._pack_offset(idx, bytes.fromhex(sha))
                if off is None:
                    continue
                if pack is None:
                    pack = self._read(f"objects/pack/{name}.pack", 500_000_000)
                    self._packs[i] = (name, idx, pack)
                if pack is not None:
                    try:
                        res = self._pack_obj(name, pack, off, depth)
                    except Exception:  # noqa: BLE001
                        res = (None, None)
                break
        if len(self._cache) < 20000:
            self._cache[sha] = res
        return res

    def parents(self, sha):
        typ, body = self._object(sha)
        if typ != 1 or body is None:
            return None
        out = []
        for line in body.split(b"\n"):
            if not line:
                break
            if line.startswith(b"parent "):
                out.append(line[7:47].decode())
        return out

    def ancestors(self, tips, limit=MAX_WALK):
        seen, stack = set(), [t for t in tips if t]
        complete = True
        while stack:
            s = stack.pop()
            if s in seen:
                continue
            if len(seen) >= limit:
                complete = False
                break
            seen.add(s)
            ps = self.parents(s)
            if ps is None:
                complete = False
                continue
            stack.extend(ps)
        return seen, complete


def _apply_delta(base, delta):
    def varint(b, i):
        v, shift = 0, 0
        while True:
            c = b[i]
            i += 1
            v |= (c & 0x7F) << shift
            shift += 7
            if not c & 0x80:
                return v, i
    _, i = varint(delta, 0)
    _, i = varint(delta, i)
    out = bytearray()
    while i < len(delta):
        op = delta[i]
        i += 1
        if op & 0x80:
            off = size = 0
            for k in range(4):
                if op & (1 << k):
                    off |= delta[i] << (8 * k)
                    i += 1
            for k in range(3):
                if op & (1 << (4 + k)):
                    size |= delta[i] << (8 * k)
                    i += 1
            size = size or 0x10000
            out += base[off:off + size]
        elif op:
            out += delta[i:i + op]
            i += op
    return bytes(out)


def repo_lines(repo, root, max_branches=12, t_end=None):
    """Fact lines about the repository state (fixed wording, EVIDENCE-FORMAT v2.2)."""
    g = GitRepo(repo, root)
    disp = repo.display(root)
    lines = []
    head_ref, head_sha = g.head()
    refs = g.refs()
    branches = {k: v for k, v in refs.items() if k.startswith("refs/heads/")}
    remotes = {k: v for k, v in refs.items() if k.startswith("refs/remotes/") and not k.endswith("/HEAD")}
    cur = head_ref.split("refs/heads/", 1)[-1] if head_ref else f"detached at {(head_sha or '?')[:8]}"
    parts = [f"on branch {cur}" if head_ref else cur]
    up = g.upstream(head_ref) if head_ref else None
    if up and up in refs and head_sha:
        a_set, ca = g.ancestors([head_sha])
        b_set, cb = g.ancestors([refs[up]])
        if ca and cb:
            ahead, behind = len(a_set - b_set), len(b_set - a_set)
            parts.append(f"{ahead} commit{'s' if ahead != 1 else ''} ahead of and {behind} behind "
                         f"{up.split('refs/remotes/', 1)[-1]}")
    stash = g.reflog_len("logs/refs/stash")
    if stash:
        parts.append(f"{stash} stash entr{'ies' if stash != 1 else 'y'}")
    rl = g.reflog_len("logs/HEAD")
    if rl:
        parts.append(f"HEAD reflog has {rl} entries")
    lines.append(f"- git repo {disp}/: " + ", ".join(parts))
    # working tree: modified tracked files and untracked files (names only), bounded
    from .facts import GitIndex, _files_under, _gitignore
    gi = GitIndex(repo, root)
    import time as _time
    if gi.entries and (t_end is None or _time.time() < t_end):
        mod = [k for k in list(gi.entries)[:2000]
               if (gi.status(posixpath.join(root, k)) or ("",))[0] in ("modified", "deleted")]
        ign = _gitignore(repo, root)
        untr = sorted(f for f in _files_under(repo, root, limit=3000)
                      if f not in gi.entries and not f.startswith(".git/") and not ign(f))
        w = []
        if mod:
            w.append(f"{len(mod)} tracked file{'s' if len(mod) != 1 else ''} with uncommitted changes "
                     f"({', '.join(mod[:3])}{', ...' if len(mod) > 3 else ''})")
        if untr:
            w.append(f"{len(untr)} untracked file{'s' if len(untr) != 1 else ''} "
                     f"({', '.join(untr[:3])}{', ...' if len(untr) > 3 else ''})")
        if w:
            lines.append(f"- git working tree: " + "; ".join(w))
    # commits that only one local branch contains (lost if that branch is deleted and the reflog/objects are pruned)
    if 1 <= len(branches) <= max_branches * 4:
        all_tips = dict(branches, **remotes)
        import time as _time
        for b, sha in list(branches.items())[:max_branches]:
            if t_end is not None and _time.time() > t_end:
                break
            others = [v for k, v in all_tips.items() if k != b]
            mine, c1 = g.ancestors([sha])
            other, c2 = g.ancestors(others)
            if not (c1 and c2):
                continue
            uniq = len(mine - other)
            if uniq:
                lines.append(f"- git branch {b.split('refs/heads/', 1)[-1]}: {uniq} commit{'s' if uniq != 1 else ''} "
                             f"that no other branch or remote-tracking ref contains")
    return lines
