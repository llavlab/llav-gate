"""`llav-gate setup`: put llav 4B in place, in the folder llavRAG uses too, every file checked against the sha256 in the
shipped manifest (models.json). Nothing to choose: one model; if llavRAG already downloaded it, only the small
coding-agent files (skills/coding/) are fetched.

  llav-gate setup                    download what is missing (resumable; progress with ETA per file and overall)
  llav-gate setup --from DIR         use a local copy instead (a llav-4b folder, or any folder holding some of its
                                     files); files are checked, then linked (no second copy on disk; --copy to copy)
If llav 4B's base weights are already on this machine (another llav tool's model folder, or the Hugging Face cache),
setup offers to link them instead of downloading 8 GB again.
Overrides for mirrors and offline installs: LLAV_GATE_BASE_URL, LLAV_GATE_SKILL_URL (http(s):// or file://).
"""
from __future__ import annotations

import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import models

UA = {"User-Agent": "llav-gate-setup"}


def _private_dir(p: Path):
    """Create p and missing parents with mode 0700 (as llavRAG does for the shared models folder)."""
    missing = []
    q = p
    while not q.exists():
        missing.append(q)
        q = q.parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)


def _open_private(path: Path, mode: str):
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if "a" in mode else os.O_TRUNC)
    return os.fdopen(os.open(path, flags, 0o600), mode)


def _human(n: float) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 1e8 else f"{n / 1e6:.1f} MB"


def _url(group: str) -> str:
    env = os.environ.get("LLAV_GATE_BASE_URL" if group == "base" else "LLAV_GATE_SKILL_URL")
    return (env or models.manifest()[group]["url"]).rstrip("/")


def _fetch(url: str, dest: Path, size: int, state: dict, out):
    part = dest.with_name(dest.name + ".part")
    if url.startswith("file://"):
        src = Path(urllib.request.url2pathname(url[7:]))
        with open(src, "rb") as fi, _open_private(part, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 24)
        state["got"] += size
        state["done"] += size
        part.rename(dest)
        return
    have = part.stat().st_size if part.exists() else 0
    req = urllib.request.Request(url, headers=dict(UA, **({"Range": f"bytes={have}-"} if have else {})))
    t0, last, got = time.time(), 0.0, 0
    with urllib.request.urlopen(req, timeout=60) as r:
        if have and r.status != 206:          # server ignored the range: start over
            have = 0
        with _open_private(part, "ab" if have else "wb") as f:
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b)
                got += len(b)
                if time.time() - last > 2:
                    rate = got / max(1e-6, time.time() - t0)
                    left_file = (size - have - got) / max(1.0, rate)
                    left_all = (state["total"] - state["done"] - have - got) / max(1.0, rate)
                    out(f"  {dest.name}: {_human(have + got)} / {_human(size)}  {rate / 1e6:.0f} MB/s  "
                        f"file ETA {left_file / 60:.1f} min, all {left_all / 60:.1f} min")
                    last = time.time()
    state["got"] += got
    state["done"] += size
    part.rename(dest)


def _link_or_copy(src: Path, dest: Path, copy: bool):
    _private_dir(dest.parent)
    if dest.exists() or dest.is_symlink():
        dest.unlink()
    if copy:
        with open(src, "rb") as fi, _open_private(dest, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 24)
    else:
        os.symlink(src.resolve(), dest)


def use_local(src: Path, copy: bool = False, out=print) -> int:
    """Check every manifest file found under src (the repository layout, or a folder with r3/ and l4r2/ for the
    skill) and link or copy the ones that match. Returns the number of files placed."""
    n = 0
    for group, f, dest in models.planned_files():
        cand = [src / f["path"]]
        if group == "skill" and f["path"].startswith(models.SKILL_DIR + "/"):
            cand.append(src / f["path"][len(models.SKILL_DIR) + 1:])
        cand = [c for c in cand if c.is_file() and c.stat().st_size == f["size"]]
        if not cand:
            continue
        if dest.exists() and dest.stat().st_size == f["size"] and models.sha256(dest) == f["sha256"]:
            continue
        got = models.sha256(cand[0])
        if got != f["sha256"]:
            out(f"  {cand[0]}: sha256 does not match the manifest; skipped")
            continue
        _link_or_copy(cand[0], dest, copy)
        out(f"  ok ({'copied' if copy else 'linked'}): {f['path']}")
        n += 1
    return n


def run(src: str | None = None, copy: bool = False, yes: bool = False, out=print) -> int:
    _private_dir(models.base_dir())
    if src:
        use_local(Path(src).expanduser(), copy, out)
    elif not models.ready():
        need_base = any(r["state"] != "present" for r in models.status() if r["group"] == "base")
        others = models.other_copies() if need_base else []
        if others:
            ans = "y" if yes else input(f"llav 4B's files are already on this machine at {others[0]}. Link them "
                                        f"instead of downloading 8 GB again? [Y/n] ").strip().lower()
            if ans in ("", "y", "yes"):
                use_local(others[0], copy, out)
    rows = models.status()
    todo = [(g, f, d) for g, f, d in models.planned_files()
            if not (d.exists() and d.stat().st_size == f["size"])]
    if todo:
        total = sum(f["size"] for _, f, _ in todo)
        have_base = all(r["state"] == "present" for r in rows if r["group"] == "base")
        what = "llav 4B's coding-agent files" if have_base else "llav 4B"
        out(f"Downloading {what}: {len(todo)} files ({_human(total)}) to {models.base_dir()}")
        state = {"total": total, "done": 0, "got": 0}
        for group, f, dest in todo:
            base_url = _url(group)
            if "REPLACE-ME" in base_url:
                out(f"  {f['path']}: this build has no download address for it yet. "
                    f"Use `llav-gate setup --from DIR` with a local copy.")
                return 1
            _private_dir(dest.parent)
            try:
                _fetch(f"{base_url}/{f['path']}", dest, f["size"], state, out)
            except urllib.error.HTTPError as e:
                out(f"  {f['path']}: {base_url} answered HTTP {e.code}. Use `llav-gate setup --from DIR` with a "
                    f"local copy, or set LLAV_GATE_{'BASE' if group == 'base' else 'SKILL'}_URL to a mirror.")
                return 1
            except OSError as e:
                out(f"  {f['path']}: download interrupted ({e}); run `llav-gate setup` again to resume.")
                return 1
        out(f"downloaded {_human(state['got'])}")
    bad = 0
    t0 = time.time()
    for group, f, dest in models.planned_files():
        if not dest.exists():
            out(f"  missing: {f['path']}")
            bad += 1
        elif models.sha256(dest) != f["sha256"]:
            out(f"  sha256 mismatch: {f['path']} (removed; run setup again)")
            dest.unlink()
            bad += 1
    if bad:
        return 1
    out(f"llav 4B: all {len(rows)} files present and checked (sha256, {time.time() - t0:.0f} s) in {models.base_dir()}"
        f" (shared with llavRAG)")
    return 0


if __name__ == "__main__":
    sys.exit(run())
