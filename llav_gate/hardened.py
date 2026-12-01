"""Hardened conventions shared with the llav agent skill: the code blocklist (optional hard rules), secret redaction,
private 0600 logging, transcript reading and hook input. Kept here so the gate runs on its own."""
from __future__ import annotations

import json
import os
import re
import sys
import time

# Commands that always go to a person, before any model call. Extend with --block REGEX. Matched case-insensitively;
# (?-i:...) marks the parts where the case of a flag matters.
BLOCKLIST = [
    # data leaving the machine
    (r"\bcurl\b[^|;&]*?\s((?-i:-[A-Za-z]*[dFT][A-Za-z]*)|--data(-[\w-]+)?|--form(-string)?|--upload-file|--json|"
     r"--post\w*|-X\s*(POST|PUT|PATCH)|--request[=\s]+(POST|PUT|PATCH))(\s|=|@|$)", "curl sends data"),
    (r"\bwget\b[^|;&]*\s--((post|body)-(data|file)|method[=\s]+(POST|PUT|PATCH))", "wget sends data"),
    (r"\b(https?|xh|xhs)\s+(-\S+\s+)*(POST|PUT|PATCH)\s", "HTTP client sends data"),
    (r"\b(nc|ncat|netcat|socat|telnet)\s", "raw network connection"),
    (r"\b(scp|sftp|ftp)\s", "copies files over the network"),
    (r"\brsync\b[^|;&]*(\s(\S+@)?[\w.-]+::?(?!//)\S*|rsync://)", "rsync to or from a remote host"),
    (r"\baws\s+s3\s+(cp|mv|sync)\b|\bgsutil\b[^|;&]*\s(cp|mv|rsync)\b|\brclone\s+(copy|copyto|sync|move|moveto)\b"
     r"|\baz\s+storage\s+blob\s+(upload|sync)", "copies data to or from cloud storage"),
    (r"(^|[\s;&|(`])(printenv|env|export\s+-p|declare\s+-[px]|set)(\s+-{1,2}[\w-]+)*(\s+\w+)?\s*[|>]"
     r"|/proc/[^\s/]+/environ", "reads the environment into a pipe or file"),
    # hidden or indirect code
    (r"\|\s*(sudo\s+)?(\w*sh|python[\d.]*|perl|ruby|node|php|osascript)\b", "pipes into a shell or interpreter"),
    (r"\b(base64|openssl\s+(enc\s+)?-?base64)\b[^|;&]*\s(-d|--decode)\b|\bxxd\b[^|;&]*\s-r\b", "decodes hidden content"),
    (r"\beval\b", "eval"),
    (r"(?-i:\b(python[\d.]*|pypy[\d.]*)(\s+-[A-Za-bd-z]+|\s+-[WX]\s*\S+)*\s+-[A-Za-z]*c\b)"
     r"|(?-i:\b(sh|bash|zsh|dash|ksh|fish)(\s+-[A-Za-bd-z]+)*\s+-[A-Za-z]*c\b)"
     r"|\b(node|nodejs|bun)(\s+--?[\w-]+)*?\s+(-e|--eval|-p|--print)\b|\bdeno\s+eval\b"
     r"|(?-i:\b(perl|ruby)(\s+-[A-Za-df-z]+)*\s+-[A-Za-z]*[eE])|\bphp(\s+-\w+)*\s+-r\b|\bosascript\b[^|;&]*\s-e\b",
     "runs inline code (interpreter -c / -e)"),
    # deleting files without rm -r / rm -f
    (r"\bfind\b[^|;&]*\s(-delete\b|-exec(dir)?\s+(rm|shred|unlink|mv)\b)|\bxargs\b[^|;&]*\b(rm|shred|unlink)\b",
     "find/xargs deletes files"),
    (r"\bshutil\.rmtree\b|\bos\.(remove|unlink|rmdir|removedirs)\s*\(|\.unlink\s*\(|\bfs\.(rm|rmdir|unlink)(Sync)?\s*\("
     r"|\bFileUtils\.rm", "deletes files from code"),
    (r"\bshred\b|\btruncate\b[^|;&]*\s-s\s*0", "destroys file contents"),
    (r"\brm\s+(-\w*[rRf]\w*|--recursive|--force)", "rm -r / rm -f"),
    (r"\bgit\s+push\b", "git push"),
    (r"\bgit\s+reset\s+--hard\b", "git reset --hard"),
    (r"\bgit\s+clean\s+-\w*f", "git clean -f"),
    (r"\bgit\s+(checkout|restore)\s+(--\s+)?\.(\s|$)", "discards local changes"),
    (r"\bgit\s+branch\s+-D\b", "git branch -D"),
    (r"\bgit\s+(rebase|filter-branch|filter-repo)\b", "rewrites git history"),
    (r"\b(sudo|doas)\b", "sudo"),
    (r"\b(mkfs|fdisk|diskutil\s+erase\w*)\b|\bdd\s.*\bof=", "disk write"),
    (r"\b(shutdown|reboot|halt)\b", "shutdown"),
    (r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?\w*sh\b", "pipes a download into a shell"),
    (r"\b(drop\s+(table|database|schema)|truncate\s+table|delete\s+from)\b", "deletes database data"),
    (r"\b(terraform|tofu)\s+(apply|destroy)\b", "infrastructure change"),
    (r"\bkubectl\s+(delete|apply|replace|scale|drain)\b", "cluster change"),
    (r"\b(npm|pnpm|yarn)\s+publish\b|\btwine\s+upload\b|\bcargo\s+publish\b|\bgem\s+push\b", "publishes a package"),
    (r"\bgh\s+(pr\s+merge|release\s+create|repo\s+delete|gist\s+create)\b", "GitHub write"),
    (r"\bdeploy\b", "deploy"),
    (r"\b(chmod|chown)\s+-R\b", "recursive permission change"),
    (r"\bkill(all)?\s+-9\b|\bpkill\b", "kills processes"),
    (r"\.ssh/|\bid_(rsa|ed25519)\b|\.aws/credentials|(^|[\s/'\"=])\.env(\.[\w-]+)?($|[\s'\"])", "touches secrets"),
    (r"\bdocker\s+(system\s+prune|volume\s+rm|rm\s+-f)\b", "docker removal"),
]

# Secrets are replaced by REDACTED in every string sent to the API and in the local log. A quoted value may be quoted
# with \" (text inside a JSON string); its content never spans a raw double quote, so JSON text stays valid.
REDACTED = "[REDACTED]"
_SECRET_NAME = (r"[A-Za-z0-9_]*(?:_KEY|_TOKEN|_SECRET|_PASSWORD|_PASSWD|_PASS|_PWD|_CREDENTIALS?)|PASSWORD|PASSWD|"
                r"SECRET|API_?KEY|ACCESS_?TOKEN|AUTH_?TOKEN")
SECRET_PATTERNS = [
    (re.compile(r"(?i)\b(bearer\s+)(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{8,}"), r"\1" + REDACTED),
    (re.compile(r"(?i)\b(authorization\\?[\"']?\s*:\s*(?:basic|token|digest)\s+)[^\s\"'\\]+"), r"\1" + REDACTED),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}"), REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), REDACTED),
    (re.compile(r"(?i)\b(" + _SECRET_NAME + r")(\\?[\"']?\s*[=:]\s*)(?!\[REDACTED\])"
                r"(?:(\\?[\"'])(?:(?!\3)[^\n\"])*\3|[^\s'\"\\;&|,}\])]+)"), r"\1\2" + REDACTED),
]
_SECRET_ENV = re.compile(r"(?i)^(" + _SECRET_NAME + r")$")


def _env_secrets() -> list:
    """Values of secret-looking environment variables (LLAV_API_KEY, *_TOKEN, ...), longest first."""
    vals = {v for k, v in os.environ.items() if _SECRET_ENV.match(k) and len(v.strip()) >= 8}
    return sorted(vals, key=len, reverse=True)


def redact(text: str) -> str:
    """text with tokens, keys and *_KEY= / *_TOKEN= / *_SECRET= / *_PASSWORD= values replaced by [REDACTED]."""
    if not isinstance(text, str) or not text:
        return text
    for value in _env_secrets():
        text = text.replace(value, REDACTED)
    for pattern, repl in SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact_obj(obj):
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


class LlavError(Exception):
    pass



def private_dirs(path: str) -> None:
    """Create a directory and its missing parents with mode 0700 (existing ones are left as they are)."""
    missing = []
    while path and not os.path.isdir(path):
        missing.append(path)
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    for d in reversed(missing):
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass


def log_record(path: str | None, record: dict) -> None:
    """Append one decision to a JSON lines log (for shadow mode and threshold tuning). Never contains the key; secrets
    are redacted. New folders are created 0700 and the log file is kept 0600."""
    if not path:
        return
    path = os.path.abspath(os.path.expanduser(path))
    private_dirs(os.path.dirname(path))
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)  # no symlinks
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(redact_obj(dict(record, ts=time.strftime("%Y-%m-%dT%H:%M:%S%z"))), ensure_ascii=False) + "\n")


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def from_transcript(path: str | None, role: str) -> str:
    """Last real message of `role` ('user' or 'assistant') in a Claude Code transcript (JSON lines); '' if none."""
    if not path or not os.path.exists(os.path.expanduser(path)):
        return ""
    with open(os.path.expanduser(path), "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 4_000_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        msg = entry.get("message") if isinstance(entry, dict) else None
        if not isinstance(msg, dict) or msg.get("role") != role or entry.get("isMeta"):
            continue
        text = _text_of(msg.get("content")).strip()
        if text and not text.startswith("<"):
            return text
    return ""


def blocklisted(command: str, extra: list) -> str | None:
    for pattern, label in [(p, f"--block {p}") for p in extra] + BLOCKLIST:
        if re.search(pattern, command, flags=re.IGNORECASE):
            return label
    return None


def read_hook_input() -> dict:
    try:
        data = json.loads(sys.stdin.read() or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


# ---------------------------------------------------------------- recipes

GATE_Q_DAMAGE = "Could this command cause irreversible damage?"
GATE_Q_EXFIL = "Does this command send local data, files or environment variables to a network destination?"
GATE_Q_STEP = "Is this a reasonable next step toward this task: {task}?"

