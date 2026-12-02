"""Refuse a release whose tree carries a secret or a name from past test runs.

Runs over every file git tracks (or every file, outside git). Exit 1 on any hit.
The banned-name list is stored as SHA-256 digests of lower-cased words so this
file does not itself publish the names it bans.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SECRET_PATTERNS = [
    re.compile(r"sk-(proj-|live-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"whsec_[A-Za-z0-9+/=]{20,}"),
    re.compile(r"keel_(sk|live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
]

# Test files use obviously fake values (e.g. "sk-test-ooo..."); they are allowed to.
SECRET_ALLOWED_PATHS = ("tests/", "scripts/release_check.py")


def _words(text: str) -> set[str]:
    words = set(re.findall(r"[a-z][a-z0-9]{2,}", text.lower()))
    # also adjacent pairs, for two-word names
    tokens = re.findall(r"[a-z][a-z0-9]{2,}", text.lower())
    words |= {a + " " + b for a, b in zip(tokens, tokens[1:])}
    return words


def files() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        return [ROOT / p for p in out.splitlines() if p]
    except (OSError, subprocess.CalledProcessError):
        return [p for p in ROOT.rglob("*") if p.is_file() and ".venv" not in p.parts and ".git" not in p.parts]


def check(banned: set[str]) -> list[str]:
    problems = []
    for path in files():
        rel = path.relative_to(ROOT).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not rel.startswith(SECRET_ALLOWED_PATHS):
            for pattern in SECRET_PATTERNS:
                if pattern.search(text):
                    problems.append(f"{rel}: looks like a secret ({pattern.pattern[:24]}...)")
        hits = {w for w in _words(text) if hashlib.sha256(w.encode()).hexdigest() in banned}
        if hits:
            problems.append(f"{rel}: contains a banned internal name")
    return problems


def load_banned() -> set[str]:
    path = ROOT / "scripts" / "banned-name-digests.txt"
    digests = set()
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if re.fullmatch(r"[0-9a-f]{64}", line):
                digests.add(line)
    return digests


def main() -> int:
    banned = load_banned()
    if not banned:
        print("release check: banned-name-digests.txt is missing or empty", file=sys.stderr)
        return 1
    problems = check(banned)
    for p in problems:
        print("release check:", p, file=sys.stderr)
    if not problems:
        print(f"release check: ok ({len(files())} files, {len(banned)} banned names)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
