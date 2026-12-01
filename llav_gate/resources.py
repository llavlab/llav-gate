"""Can this machine start the judge right now? Used by the hooks (before starting `llav-gate serve` in the background)
and by `doctor`, so both say the same thing. The judge runs only on a GPU: Apple silicon (MLX, unified memory) or an
NVIDIA GPU with 12 GB or more (CUDA). It is never started on the CPU in the background; `llav-gate serve --device cpu`
does that only when you ask for it."""
from __future__ import annotations

import importlib.util
import os
import platform
import re
import subprocess

NEED_GB = 11            # measured peak 10.9 GB on an M5 Max: llav 4B in float16 + two adapters + work
NVIDIA_MIN_GB = 12
IDLE_EXIT_S = 900       # the background judge exits after 15 minutes without requests


def available_gb():
    """Memory that can be used without swapping, in GB (macOS: free + inactive + speculative + purgeable pages;
    Linux: MemAvailable). None if unknown."""
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3).stdout
            page = int(re.search(r"page size of (\d+)", out).group(1))
            pages = 0
            for k in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
                m = re.search(rf"{k}:\s+(\d+)", out)
                pages += int(m.group(1)) if m else 0
            return pages * page / 2 ** 30
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 2 ** 20
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None
    return None


def requirement_text() -> str:
    return (f"needs an Apple silicon GPU or an NVIDIA GPU with {NVIDIA_MIN_GB} GB or more, and {NEED_GB} GB of free "
            f"memory")


def judge_can_start(device: str | None = None) -> tuple[bool, str]:
    """(True, backend) when the judge can run here on a GPU now; (False, why) otherwise."""
    device = device or os.environ.get("LLAV_GATE_DEVICE") or ""
    if device == "cpu":
        return False, "LLAV_GATE_DEVICE=cpu is set, and the hooks never start a CPU judge"
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        if importlib.util.find_spec("mlx") is None or importlib.util.find_spec("mlx_lm") is None:
            return False, "MLX is not installed"
        avail = available_gb()
        if avail is not None and avail < NEED_GB:
            return False, f"only {avail:.1f} GB of memory is free"
        return True, "mlx"
    try:
        import torch
        if not torch.cuda.is_available():
            return False, "no Apple silicon GPU and no NVIDIA GPU with CUDA"
        total = torch.cuda.get_device_properties(0).total_memory / 2 ** 30
        if total < NVIDIA_MIN_GB:
            return False, f"the GPU has {total:.0f} GB"
        free = torch.cuda.mem_get_info()[0] / 2 ** 30
        if free < NEED_GB - 1:
            return False, f"only {free:.1f} GB of GPU memory is free"
        return True, "torch"
    except Exception:  # noqa: BLE001
        return False, "no Apple silicon GPU and no NVIDIA GPU with CUDA"


def not_started_line(why: str) -> str:
    return f"llav-gate: judge not started: {why}. It {requirement_text()}. Run `llav-gate doctor`."
