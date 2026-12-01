# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue:

- by email to **llachat.co@gmail.com** (subject "llav-gate security"), or
- through GitHub's private vulnerability reporting: the **Security** tab of github.com/llavlab/llav-gate, then
  "Report a vulnerability".

Include the llav-gate version (`llav-gate --version`), your platform, and the steps or files that reproduce the problem.
We will acknowledge the report, keep you informed while we work on a fix, and credit you in the release notes unless
you prefer otherwise.

## Supported versions

| version | supported |
|---|---|
| 0.1.x | yes |
| earlier (internal builds, never released) | no |

## What the package sends over the network

- **Model download only.** `llav-gate setup` (or the first `demo` without local weights) fetches llav 4B
  (`llavapp/llav-4b` on Hugging Face, URLs in `llav_gate/models.json`, the same files llavRAG uses), or from
  `LLAV_GATE_BASE_URL` / `LLAV_GATE_SKILL_URL` if you set them, and checks every file's sha256. `llav-gate doctor` reads a few seconds of
  one model file to estimate the download time; `--offline` skips that.

Nothing else leaves the machine. The judge server binds 127.0.0.1. The hooks, `check`, `expand` and `pilot` run
locally, and the pilot refuses any judge URL that is not on this machine. The tests make no network calls.

## What the package reads and runs

- It never executes a command it judges.
- It reads repository files, git data, archive listings, man pages and the bundled tldr pages, with size and time
  limits. Devices and FIFOs are never opened. Secret-looking values are redacted from everything it prints or logs.
- The hooks start `llav-gate serve` in the background when the judge is not running (`--no-autostart` turns this off).
- The pilot reads your Claude Code session history (`~/.claude/projects`) only after you confirm.
