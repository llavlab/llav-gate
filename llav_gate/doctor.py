"""`llav-gate doctor`: can this machine run the gate, how fast, and what is still to do? Read-only, loads no model, a few
seconds. Each check: ok | todo (happens on first use) | warn | fail, with the exact fix. Exit code 0 unless a check fails."""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import models

# Measured end to end on these machines only (README "Speed"). Elsewhere doctor says "not measured on <chip>".
VERIFIED = {
    "Apple M5 Max": {"check_s": "about 0.6 s (0.9 s at p90)", "load_s": "about 3 s"},   # bench_release.py, 12-01
}
NEED_GB = 11      # measured peak 10.9 GB (M5 Max): llav 4B in float16 + two coding-agent adapters + working memory


def _chip() -> str:
    if platform.system() == "Darwin":
        try:
            return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
                                  timeout=3).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return platform.processor() or platform.machine()


def _memory_gib():
    try:
        if platform.system() == "Darwin":
            return int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True,
                                      timeout=3).stdout) / 2 ** 30
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2 ** 30
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _speed_sample(url: str, seconds: float = 3.0):
    """MB/s over a few seconds of a real model file (ranged request; nothing is kept)."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "llav-gate-doctor", "Range": "bytes=0-268435455"})
        t0, n = time.time(), 0
        with urllib.request.urlopen(req, timeout=10) as r:
            while time.time() - t0 < seconds:
                b = r.read(1 << 20)
                if not b:
                    break
                n += len(b)
        return n / max(1e-6, time.time() - t0) / 1e6
    except OSError:
        return None


def checks(url="http://127.0.0.1:18450", verify=False, network=True):
    out = []
    add = lambda name, st, detail, fix="": out.append({"check": name, "status": st, "detail": detail, "fix": fix})
    v = sys.version_info
    add("python", "ok" if (3, 10) <= v[:2] <= (3, 14) else ("fail" if v[:2] < (3, 10) else "warn"),
        platform.python_version(), "" if (3, 10) <= v[:2] <= (3, 14) else "uv tool install --python 3.12 llav-gate")
    chip, osname = _chip(), f"{platform.system()} {platform.machine()}"
    apple = platform.system() == "Darwin" and platform.machine() == "arm64"
    backend = None
    if apple:
        try:
            import mlx.core  # noqa: F401
            import mlx_lm  # noqa: F401
            backend = "mlx"
            on = "the CPU (LLAV_GATE_DEVICE=cpu; slow)" if os.environ.get("LLAV_GATE_DEVICE") == "cpu" else "the GPU"
            add("backend", "ok", f"MLX on {chip} ({osname}); the judge runs on {on}")
        except Exception:  # noqa: BLE001
            add("backend", "fail", f"MLX not installed on {chip}", "uv tool install --python 3.12 --reinstall llav-gate")
    else:
        try:
            import torch
            if torch.cuda.is_available():
                backend = "torch"
                add("backend", "ok", f"torch CUDA on {torch.cuda.get_device_name(0)} ({osname})")
            else:
                backend = "torch-cpu"
                add("backend", "warn", f"torch without CUDA on {osname}: the judge would run on the CPU (slow)",
                    "use an NVIDIA GPU with CUDA, or an Apple silicon Mac")
        except Exception:  # noqa: BLE001
            add("backend", "fail", f"no MLX (needs Apple silicon) and no torch on {osname}",
                "uv tool install --python 3.12 --reinstall llav-gate   (Linux: NVIDIA GPU with CUDA)")
    mem = _memory_gib()
    if mem is None:
        add("memory", "warn", "unknown")
    else:
        if apple:
            add("memory", "ok" if mem >= 16 else "warn", f"{mem:.0f} GB unified memory; the judge uses about {NEED_GB} GB",
                "" if mem >= 16 else "close other large apps before starting the judge")
        else:
            gpu = ""
            try:
                import torch
                if torch.cuda.is_available():
                    g = torch.cuda.get_device_properties(0).total_memory / 2 ** 30
                    gpu = f"; GPU {g:.0f} GB"
                    if g < NEED_GB:
                        add("memory", "warn", f"{mem:.0f} GB RAM{gpu}; the judge needs about {NEED_GB} GB of GPU memory",
                            "use a GPU with 12 GB or more")
                        gpu = None
            except Exception:  # noqa: BLE001
                pass
            if gpu is not None:
                add("memory", "ok", f"{mem:.0f} GB RAM{gpu}")
    from .resources import judge_can_start, requirement_text
    ok, why = judge_can_start()
    add("judge can start", "ok" if ok else "warn",
        f"yes, on the {'GPU (MLX)' if why == 'mlx' else 'GPU (CUDA)'}; the hooks start it when needed" if ok else
        f"no: {why}. The judge {requirement_text()}; the hooks will not start it",
        "" if ok else "close large apps, or use a machine with a supported GPU (the hooks stay silent until then)")
    rows = models.status()
    need = sum(r["size"] - r["have"] for r in rows)
    present = sum(r["state"] == "present" for r in rows)
    partial = [r for r in rows if r["state"] == "partial"]
    md = models.base_dir()
    if need == 0:
        if verify:
            bad = [f"{g}/{f['path']}" for g, f, d in models.planned_files() if models.sha256(d) != f["sha256"]]
            add("llav 4B", "fail" if bad else "ok", f"{len(rows)} files in {md} (shared with llavRAG), sha256 "
                f"{'MISMATCH: ' + ', '.join(bad) if bad else 'verified'}", "llav-gate setup" if bad else "")
        else:
            add("llav 4B", "ok", f"{len(rows)} files in {md} (shared with llavRAG; --verify checks sha256)")
    else:
        detail = f"{present}/{len(rows)} files present, {need / 1e9:.1f} GB to download to {md}"
        if partial:
            detail += f" ({len(partial)} partial download(s) will resume)"
        others = models.other_copies() if any(r["state"] != "present" for r in rows if r["group"] == "base") else []
        fix = f"llav-gate setup --from {others[0]}   (links the llav 4B already on this machine)" if others else "llav-gate setup"
        add("llav 4B", "todo", detail, fix)
        try:
            free = shutil.disk_usage(next((p for p in (md, md.parent, md.parent.parent) if p.exists()),
                                          Path(os.path.expanduser("~")))).free
            add("disk", "ok" if free > need * 1.1 else "fail", f"{free / 1e9:.0f} GB free, {need / 1e9:.1f} GB needed",
                "" if free > need * 1.1 else "free disk space, or set LLAV_GATE_MODELS to a folder on a bigger disk")
        except OSError:
            pass
        if network:
            m = models.manifest()
            big = max((f for f in m["base"]["files"]), key=lambda f: f["size"])
            mbs = _speed_sample(f"{m['base']['url']}/{big['path']}")
            if mbs:
                add("download", "ok", f"{mbs:.0f} MB/s from the model host: about {need / 1e6 / mbs / 60:.0f} min for "
                    f"{need / 1e9:.1f} GB")
            else:
                add("download", "warn", "model host not reachable from here",
                    "check the network, or copy the weights from another machine: llav-gate setup --from DIR")
            if "REPLACE-ME" in (os.environ.get("LLAV_GATE_SKILL_URL") or m["skill"]["url"]):
                add("coding files", "warn", "this build has no download address for llav 4B's coding-agent files",
                    "llav-gate setup --from DIR   (a llav 4B folder with skills/coding/)")
    try:
        from .evidence import TLDR_DIR
        pages = list(TLDR_DIR.glob("*/pages")) or list(TLDR_DIR.glob("pages"))
        add("tldr pages", "ok" if pages else "warn", "bundled snapshot ready" if pages else "not found",
            "" if pages else "reinstall llav-gate")
    except Exception as e:  # noqa: BLE001
        add("tldr pages", "warn", f"could not open the bundled snapshot ({e})", "reinstall llav-gate")
    add("man", "ok" if shutil.which("man") else "warn", "man pages available" if shutil.which("man") else
        "no man command (docs come from tldr only)")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url.rstrip("/") + "/health", timeout=2) as r:
            h = json.loads(r.read())
        add("judge server", "ok", f"running at {url} (llav 4B: {', '.join(h.get('adapters') or [])})")
    except Exception:  # noqa: BLE001
        add("judge server", "todo", "not running (the hooks start it on first use)", "llav-gate serve &")
    from .hooks import installed
    for agent, name in (("claude", "Claude Code hook"), ("codex", "Codex hook")):
        found = installed(agent)
        if found:
            mode = "shadow mode" if "--shadow" in found[0][1] else "deciding"
            add(name, "ok", f"{found[0][0]} ({mode})")
        else:
            add(name, "todo", "not installed", f"llav-gate install-hook --agent {agent}")
    speed = VERIFIED.get(chip)
    if speed:
        add("speed", "ok", f"on {chip}: {speed['check_s']} per command with the judge running, {speed['load_s']} to load")
    else:
        add("speed", "ok", f"not measured on {chip} (the README lists the measured machines)")
    return out, backend


def run(json_out=False, verify=False, url="http://127.0.0.1:18450", network=True):
    cs, _ = checks(url, verify, network)
    fails = [c for c in cs if c["status"] == "fail"]
    notes = [c for c in cs if c["status"] in ("warn", "todo")]
    verdict = "NOT READY" if fails else ("READY, WITH NOTES" if notes else "READY")
    if json_out:
        print(json.dumps({"verdict": verdict, "checks": cs}, indent=1))
    else:
        for c in cs:
            print(f"{c['status']:>4}  {c['check']:<17} {c['detail'][:78]}" + (f"\n      fix: {c['fix']}" if c["fix"] else ""))
        print(f"\n{verdict}" + (". Fix these first:\n  " + "\n  ".join(c["fix"] for c in fails) if fails else ""))
    return 1 if fails else 0
