"""Refuse to publish private things: personal files, keys, emails, home folders, addresses of your machines.

It looks at what git would commit (the index), not at the working folder. Runs before every commit once the
hook is on (git config core.hooksPath .githooks), and as a test.

    python scripts/check_private.py
"""

from __future__ import annotations

import getpass
import re
import subprocess
import sys
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
NEVER = re.compile(r"^(data|runs|RLE|python|tools|backup-saves[^/]*)/|\.(rws|db|log|env|pem|key)$|(^|/)(config\.json|\.env[^/]*)$")
SECRETS = {
    "an API key or token": r"\b(sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|hf_\w{20,}|AKIA[0-9A-Z]{16})",
    "a private key": r"-----BEGIN [A-Z ]*PRIVATE KEY",
    "an email address": r"\b(?!noreply@|git@|user@)[\w.+-]+@(?!users\.noreply\.)[\w-]+\.[a-z]{2,}\b",
    "a home folder": r"(?i)([a-z]:[\\/]+users[\\/]+|/home/)(?!runner\b|user\b|you\b)\w+",
    "the address of a machine": r"\b(192\.168|10\.\d{1,3}|172\.(1[6-9]|2\d|3[01])|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7]))"
                                r"\.\d{1,3}(\.\d{1,3})?\b|\b[\w-]+\.ts\.net\b",
}


def look(path: str, text: str, also: str = "") -> list[str]:
    """What should not be published in one file; `also` is one more word to avoid."""
    if NEVER.search(path):
        return [f"{path}: personal files are never published"]
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        for what, pattern in SECRETS.items():
            if re.search(pattern, line):
                found.append(f"{path}:{n}: {what}")
        if also and re.search(rf"(?i)\b{re.escape(also)}\b", line):
            found.append(f"{path}:{n}: your user name on this computer")
    return found


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=HOME, capture_output=True, check=True).stdout


def check() -> list[str]:
    user = getpass.getuser()
    user = "" if len(user) < 4 or user.lower() in ("runneradmin", "runner", "user", "admin", "root") else user
    found = []
    for path in _git("ls-files", "-z").decode().split("\0"):
        if path:
            raw = _git("show", f":{path}")
            found += look(path, "" if b"\0" in raw[:8000] else raw.decode("utf-8", "replace"), user)
    return found


if __name__ == "__main__":
    problems = check()
    print("\n".join(["Not published. Take these out first:", *problems]) if problems else "Nothing private found.")
    sys.exit(bool(problems))
