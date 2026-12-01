"""Where llav 4B lives, and what it must be.

There is one llav model, llav 4B, in one place: the same folder and the same pinned files as llavRAG 0.3
($LLAVRAG_HOME/models/llavrag-judge-4b-lic-r1200, default ~/.llavrag/models/...). Whichever tool comes first downloads
the base once; llav-gate adds only the small coding-agent files from the same Hugging Face repository (skills/coding/:
two LoRA adapters switched per call).
  r3    reads the gate's expanded state (effective commands with provenance, local docs, file facts)
  l4r2  reads only the request (command + task); trained further on commands labelled by their observed effects
Every file is pinned by sha256 in the download manifest (models.json). $LLAV_GATE_MODELS moves the models folder.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "models.json"
ADAPTERS = ("r3", "l4r2")
SKILL_DIR = "skills/coding"
GROUPS = ("base", "skill")


def models_dir() -> Path:
    """The models folder shared with llavRAG ($LLAVRAG_HOME/models, default ~/.llavrag/models)."""
    if os.environ.get("LLAV_GATE_MODELS"):
        return Path(os.environ["LLAV_GATE_MODELS"]).expanduser()
    return Path(os.environ.get("LLAVRAG_HOME") or os.path.expanduser("~/.llavrag")).expanduser() / "models"


def manifest() -> dict:
    return json.loads(MANIFEST.read_text())


def base_dir() -> Path:
    return models_dir() / manifest()["dir"]


def adapter_dir(name: str) -> Path:
    return base_dir() / SKILL_DIR / name


def expected_sha() -> dict:
    """{adapter name: sha256 of its adapters.safetensors} from the manifest."""
    out = {}
    for f in manifest()["skill"]["files"]:
        rel = f["path"][len(SKILL_DIR) + 1:] if f["path"].startswith(SKILL_DIR + "/") else f["path"]
        name, fn = rel.split("/", 1)
        if fn == "adapters.safetensors":
            out[name] = f["sha256"]
    return out


def sha256(path: Path, block: int = 1 << 24) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(block), b""):
            h.update(b)
    return h.hexdigest()


def planned_files():
    """[(group, manifest file entry, local destination)] for every file the judge needs."""
    m = manifest()
    return [(g, f, base_dir() / f["path"]) for g in GROUPS for f in m[g]["files"]]


def status():
    """Per file: present (right size), partial (.part file, bytes so far) or missing. No hashing (fast)."""
    rows = []
    for group, f, dest in planned_files():
        part = dest.with_name(dest.name + ".part")
        if dest.exists() and dest.stat().st_size == f["size"]:
            rows.append({"group": group, "path": f["path"], "state": "present", "size": f["size"], "have": f["size"]})
        elif part.exists():
            rows.append({"group": group, "path": f["path"], "state": "partial", "size": f["size"],
                         "have": part.stat().st_size})
        else:
            rows.append({"group": group, "path": f["path"], "state": "missing", "size": f["size"], "have": 0})
    return rows


def ready() -> bool:
    return all(r["state"] == "present" for r in status())


def other_copies():
    """Other folders on this machine that already hold llav 4B's base files (the Hugging Face cache); checked by size
    here, by sha256 when linked or copied. llavRAG's copy needs no search: it is the same folder."""
    m = manifest()
    want = {f["path"]: f["size"] for f in m["base"]["files"]}
    hf = Path(os.environ.get("HF_HOME") or os.path.expanduser("~/.cache/huggingface")) / "hub"
    snaps = hf / f"models--{m['hf_repo'].replace('/', '--')}" / "snapshots"
    cands = sorted(snaps.iterdir()) if snaps.is_dir() else []
    return [d for d in cands
            if (d / "model.safetensors").exists() and (d / "model.safetensors").stat().st_size == want.get("model.safetensors")]
