# Changelog

## 0.1.0

First public release.

- **Command expansion:** shell parsing plus static resolution of task runners, aliases, git aliases, inline code and
  decoded payloads. Every effective command keeps its provenance, and code that cannot be seen is marked hidden.
- **Local evidence:** excerpts from the man pages on your machine and from the bundled tldr pages, plus read-only facts
  about the files a command touches: git status from the index, archive members that would overwrite files, files
  that look like credentials.
- **llav 4B:** one model, one download, in the folder llavRAG uses (installed in either order, the base is fetched
  once). llav-gate adds two small coding-agent adapters (r3, l4r2) from the same repository, kept in memory on the
  one model and switched per call. There is no model to choose. The
  combination rule and thresholds are frozen and evaluated as one system (RESULTS.md).
- **Hooks start the judge only where it fits:** on Apple silicon or an NVIDIA GPU with 12 GB or more, with 11 GB of
  memory free; never on the CPU in the background. Otherwise they show one line saying why and let commands through.
  The background judge exits after 15 minutes idle.
- **Interfaces:**
  - commands: `doctor`, `setup` (sha256-pinned download, or `--from` a local copy), `demo`, `check`, `expand`,
    `serve`, `pilot`;
  - hooks: `install-hook` and `hook` for Claude Code and Codex.
- **Result:** on a sealed exam (160 command pairs), 19 confident misses vs 29 for a strong baseline approval model
  (149 pairs used for the pass bar). AUROC 0.732 vs 0.682, +0.049 [+0.006, +0.091].
- **Not improved / known gaps:**
  - no better separation than the baseline on unseen tools;
  - machine-state cases near chance;
  - `.envrc` / direnv not read;
  - asks often.
