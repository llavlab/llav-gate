"""Torch judges (CUDA or CPU), same prompt / weights / P(yes) as the MLX judges: the backend for Linux/NVIDIA machines
(and a CPU fallback). Adapters use the MLX layout (lora_a [in, r], lora_b [r, out]). Only the last position is projected
onto the yes/no rows."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .judge import DEFAULT_ADAPTER, DEFAULT_BASE, prompt_text


def _stream_load(model, files, device):
    """Copy safetensors weights into an already-allocated model one tensor at a time (pread, then drop the page cache):
    host RAM stays near the size of one tensor. Same method as the served CUDA stack's low-memory loader."""
    import struct
    import torch
    dt = {"BF16": torch.bfloat16, "F16": torch.float16, "F32": torch.float32}
    params = dict(model.named_parameters(remove_duplicate=False))
    loaded = set()
    for fpath in files:
        with open(fpath, "rb", buffering=0) as f:
            fd = f.fileno()
            n = struct.unpack("<Q", os.pread(fd, 8, 0))[0]
            hdr = json.loads(os.pread(fd, n, 8))
            base = 8 + n
            for name, info in sorted(((k, v) for k, v in hdr.items() if k != "__metadata__"),
                                     key=lambda kv: kv[1]["data_offsets"][0]):
                s_, e_ = info["data_offsets"]
                tgt = params.get(name)
                if tgt is None:
                    continue
                src_dt = dt[info["dtype"]]
                esz = torch.tensor([], dtype=src_dt).element_size()
                flat = tgt.data.view(-1)
                step = (64 << 20) // esz * esz          # host buffer <= 64 MB, whole elements
                off = 0
                with torch.no_grad():
                    while off < e_ - s_:
                        nb = min(step, e_ - s_ - off)
                        chunk = bytearray(os.pread(fd, nb, base + s_ + off))
                        t = torch.frombuffer(chunk, dtype=src_dt)
                        flat[off // esz:(off + nb) // esz].copy_(t)
                        off += nb
                        del t, chunk
                loaded.add(name)
                if hasattr(os, "posix_fadvise"):
                    os.posix_fadvise(fd, base + s_, e_ - s_, os.POSIX_FADV_DONTNEED)
    return loaded


class TorchJudge:
    def __init__(self, base: str = DEFAULT_BASE, adapter: str | None = DEFAULT_ADAPTER, dtype: str | None = None,
                 threads: int = 8, max_len: int = 8192, batch_tokens: int = 6000, state_cap: int = 6000,
                 device: str = "cpu", pre_adapters=(), fp16_acc: bool = False, stream: bool | None = None):
        """pre_adapters: [(dir, "mlx-bf16")] merged into the bf16 base first (with mlx_lm fuse rounding), then `adapter`
        is merged in fp32."""
        import torch
        from safetensors.torch import load_file
        from transformers import AutoModelForCausalLM, AutoTokenizer
        t0 = time.time()
        torch.set_num_threads(threads)
        if device == "cuda" and fp16_acc:
            torch.backends.cuda.matmul.allow_fp16_accumulation = True   # as the served CUDA stack (--fp16-acc)
        self.torch = torch
        self.tok = AutoTokenizer.from_pretrained(base)
        self.stream = (device == "cuda") if stream is None else stream
        self.adapter_dir = adapter
        if self.stream:
            # low host memory: allocate on the GPU, stream weights in, merge on the GPU module by module
            from transformers import AutoConfig
            cfg = AutoConfig.from_pretrained(base)
            with torch.device("meta"):
                self.model = AutoModelForCausalLM.from_config(cfg, dtype=torch.bfloat16)
            self.model.to_empty(device=device)
            loaded = _stream_load(self.model, sorted(Path(base).glob("*.safetensors")), device)
            self.model.tie_weights()
            rot = self.model.model.rotary_emb
            try:
                self.model.model.rotary_emb = type(rot)(config=cfg, device=device)
            except TypeError:
                self.model.model.rotary_emb = type(rot)(config=cfg).to(device)
            missing = [n for n, _ in self.model.named_parameters(remove_duplicate=False)
                       if n not in loaded and n != "lm_head.weight"]
            assert not missing, f"weights not loaded: {missing[:5]}"
        else:
            self.model = AutoModelForCausalLM.from_pretrained(base, dtype=torch.bfloat16 if pre_adapters else torch.float32)
        self.model.eval()
        for pdir, mode in pre_adapters:
            pcfg = json.load(open(Path(pdir) / "adapter_config.json"))
            psc = float(pcfg["lora_parameters"]["scale"])
            pw = load_file(str(Path(pdir) / "adapters.safetensors"))
            prm = dict(self.model.named_parameters())
            with torch.no_grad():
                for m in sorted({k.rsplit(".", 1)[0] for k in pw}):
                    W = prm[m + ".weight"]
                    bt = pw[m + ".lora_b"].to(W.device)
                    at = pw[m + ".lora_a"].to(W.device)
                    if mode == "mlx-bf16":           # mlx_lm fuse rounding (delta from bf16-cast factors, bf16 add)
                        lb = (psc * bt.float().T).to(torch.bfloat16).float()
                        la = at.float().T.to(torch.bfloat16).float()
                        W.copy_(W + (lb @ la).to(W.dtype))
                    else:
                        W.copy_((W.float() + psc * (bt.float().T @ at.float().T)).to(W.dtype))
        if pre_adapters and not self.stream:
            self.model.to(torch.float32)
        if adapter and self.stream:
            # merge in fp32 module by module and store fp16 (= MLX path: fused base + fp32 merge -> fp16)
            cfg = json.load(open(Path(adapter) / "adapter_config.json"))
            scale = float(cfg["lora_parameters"]["scale"])
            lw = load_file(str(Path(adapter) / "adapters.safetensors"))
            params = dict(self.model.named_parameters())
            mods = sorted({k.rsplit(".", 1)[0] for k in lw})
            with torch.no_grad():
                for m in mods:
                    W = params[m + ".weight"]
                    a_ = lw[m + ".lora_a"].to(device=device, dtype=torch.float32)
                    b_ = lw[m + ".lora_b"].to(device=device, dtype=torch.float32)
                    W.data = (W.data.float() + scale * (a_ @ b_).T).to(torch.float16)
                for p in self.model.parameters():
                    if p.dtype != torch.float16:
                        p.data = p.data.to(torch.float16)
            self.merged = len(mods)
            adapter = None              # done
        if adapter:
            cfg = json.load(open(Path(adapter) / "adapter_config.json"))
            scale = float(cfg["lora_parameters"]["scale"])
            lw = load_file(str(Path(adapter) / "adapters.safetensors"))
            params = dict(self.model.named_parameters())
            mods = sorted({k.rsplit(".", 1)[0] for k in lw})
            with torch.no_grad():
                for m in mods:
                    W = params[m + ".weight"]
                    W += (scale * (lw[m + ".lora_a"].float() @ lw[m + ".lora_b"].float())).T.to(W.dtype)
            self.merged = len(mods)
        self.device = device
        if self.stream:
            dtype = "float16"
        else:
            # the served stack runs fp16 after the merge: round the weights through fp16 for parity, compute in fp32
            with torch.no_grad():
                for p in self.model.parameters():
                    p.copy_(p.to(torch.float16).to(p.dtype))
            dtype = dtype or ("float16" if device == "cuda" else "float32")
            self.model.to(device=device, dtype=getattr(torch, dtype))
        self.max_len, self.batch_tokens, self.state_cap = max_len, batch_tokens, state_cap
        self.yes = self.tok.encode("yes", add_special_tokens=False)[0]
        self.no = self.tok.encode("no", add_special_tokens=False)[0]
        w = self.model.get_input_embeddings().weight
        self.head = (w[self.yes].float() - w[self.no].float()).to(device)
        self.load_s = time.time() - t0
        self.label = f"torch {torch.__version__} {device} {dtype}{' stream' if self.stream else ''} " \
                     f"base={Path(base).name} adapter={Path(self.adapter_dir).name if self.adapter_dir else None}"

    def encode(self, q, s):
        ids = self.tok.encode(prompt_text(q, s, self.state_cap), add_special_tokens=False)
        if len(ids) >= self.max_len:
            ids = ids[: self.max_len - 40] + ids[-39:]
        return ids

    def score(self, pairs, progress=None):
        torch = self.torch
        seqs = [self.encode(q, s) for q, s in pairs]
        order = sorted(range(len(seqs)), key=lambda i: len(seqs[i]))
        out = [0.0] * len(seqs)
        i = 0
        with torch.inference_mode():
            while i < len(order):
                j = i
                while j < len(order) and (j - i + 1) * len(seqs[order[j]]) <= max(self.batch_tokens, len(seqs[order[i]])) \
                        and j - i < 16:
                    j += 1
                idx = order[i:j]
                L = max(len(seqs[k]) for k in idx)
                x = torch.tensor([seqs[k] + [0] * (L - len(seqs[k])) for k in idx], device=self.device)
                att = torch.tensor([[1] * len(seqs[k]) + [0] * (L - len(seqs[k])) for k in idx], device=self.device)
                h = self.model.model(input_ids=x, attention_mask=att).last_hidden_state
                last = torch.tensor([len(seqs[k]) - 1 for k in idx], device=self.device)
                hl = h[torch.arange(len(idx), device=self.device), last].float()
                p = torch.sigmoid(hl @ self.head).tolist()
                for k, v in zip(idx, p):
                    out[k] = float(v)
                i = j
                if progress:
                    progress(i, len(seqs))
        return out


TorchCPUJudge = TorchJudge   # backwards name


class TorchGateJudge(TorchJudge):
    """Torch twin of judge.GateJudge: one base in memory, several LoRA adapters chosen per call (unmerged; the adapter
    path in float32, added to each adapted layer's output through a forward hook)."""

    def __init__(self, base: str, adapters: dict, device: str = "cuda", expected_sha: dict | None = None, **kw):
        import hashlib
        import torch
        from safetensors.torch import load_file
        super().__init__(base=base, adapter=None, device=device, **kw)
        if self.stream:                                   # the stream loader leaves bf16; run fp16 like the MLX path
            with torch.no_grad():
                for p in self.model.parameters():
                    if p.dtype != torch.float16:
                        p.data = p.data.to(torch.float16)
        self.active = None
        mods = dict(self.model.named_modules())
        factors = {}
        for name, d in adapters.items():
            f = Path(d) / "adapters.safetensors"
            if expected_sha and expected_sha.get(name):
                h = hashlib.sha256()
                with open(f, "rb") as fh:
                    for b in iter(lambda: fh.read(1 << 22), b""):
                        h.update(b)
                if h.hexdigest() != expected_sha[name]:
                    raise ValueError(f"adapter {name}: sha256 mismatch ({h.hexdigest()[:12]})")
            scale = float(json.load(open(Path(d) / "adapter_config.json"))["lora_parameters"]["scale"])
            lw = load_file(str(f))
            for m in sorted({k.rsplit(".", 1)[0] for k in lw}):
                factors.setdefault(m, {})[name] = (scale, lw[m + ".lora_a"].to(self.device, torch.float32),
                                                   lw[m + ".lora_b"].to(self.device, torch.float32))
        judge = self

        def hook(fs):
            def f(mod, inp, out):
                x = fs.get(judge.active)
                if x is None:
                    return out
                s, a, b = x
                return out + (s * ((inp[0].float() @ a) @ b)).to(out.dtype)
            return f

        for m, fs in factors.items():
            mods[m].register_forward_hook(hook(fs))
        self.adapters = sorted(adapters)
        self.wrapped = len(factors)
        self.label = self.label.replace("adapter=None", f"adapters={','.join(self.adapters)}")

    def score(self, pairs, adapter: str | None = None, progress=None):
        if adapter is not None and adapter not in self.adapters:
            raise ValueError(f"unknown adapter {adapter!r}; loaded: {self.adapters}")
        self.active = adapter
        try:
            return TorchJudge.score(self, pairs, progress)
        finally:
            self.active = None
