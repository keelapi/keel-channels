"""Workflow files: every action is pinned to a full commit, no expression is
pasted into a shell script, and the default token permissions are set.

A tag such as ``v4`` can be moved to other code. An expression inside ``run:``
becomes part of the script; pass the value through ``env:`` instead.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PINNED = re.compile(r"^(\./|[\w.-]+/[\w./-]+@[0-9a-f]{40}\s+# v\d)")


def problems(text: str) -> list[str]:
    found = []
    if not re.search(r"^permissions:", text, re.MULTILINE):
        found.append("no top-level permissions")
    script_indent = None
    for number, line in enumerate(text.splitlines(), 1):
        body = line.lstrip(" ")
        indent = len(line) - len(body)
        if script_indent is not None and body and indent <= script_indent:
            script_indent = None
        key = re.match(r"(- +)?([\"']?)(uses|run)\2\s*:\s*(.*)", body)
        if script_indent is None and key:
            if key[3] == "run":
                script_indent = indent + len(key[1] or "")
            elif not PINNED.match(key[4]):
                found.append(f"line {number}: action not pinned to a commit: {key[4]}")
        if script_indent is not None and "${{" in line:
            found.append(f"line {number}: expression inside a run script")
    return found


def test_workflows_are_safe():
    files = sorted((ROOT / ".github").glob("workflows*/*.y*ml"))
    assert files
    assert {str(f.relative_to(ROOT)): problems(f.read_text(encoding="utf-8")) for f in files} == {
        str(f.relative_to(ROOT)): [] for f in files
    }


def test_the_check_finds_each_problem():
    assert problems("jobs: {}") == ["no top-level permissions"]
    bad = """permissions: {}
steps:
  - uses: actions/checkout@v4
  - name: x
    run: |
      echo "${{ inputs.ref }}"
    env:
      OK: ${{ inputs.ref }}
  - run: echo ${{ github.ref_name }}
"""
    assert [p.split(":")[0] for p in problems(bad)] == ["line 3", "line 6", "line 9"]
