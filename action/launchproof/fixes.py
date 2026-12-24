"""Turns a deleted tag line into a GitHub suggestion the engineer can commit (F11).

It only puts back lines this pull request deleted. Anything less clear-cut gets
a copy-paste snippet in the comment instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .rules import ExpectedTag

_HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Suggestion:
    path: str
    line: int
    content: str  # replaces the whole of `line`


def suggestions(diff: str, expected: ExpectedTag) -> list[Suggestion]:
    """`diff` is git's unified diff from the merge base to the PR head."""
    found: list[Suggestion] = []
    path: Optional[str] = None
    lines: list[tuple[str, str, int]] = []  # marker, text, line number in the new file
    number = 0

    def close_hunk() -> None:
        if path and path.endswith(".tf"):
            found.extend(_from_hunk(path, lines, expected))
        lines.clear()

    in_hunk = False
    for raw in diff.split("\n"):
        if raw.startswith("diff --git "):
            close_hunk()
            path, in_hunk = None, False
        elif not in_hunk and raw.startswith("+++ "):
            target = raw[4:].rstrip("\t")
            path = target[2:] if target.startswith("b/") else None  # None: file deleted or quoted name
        elif match := _HUNK.match(raw):
            close_hunk()
            number, in_hunk = int(match[1]), True
        elif in_hunk and raw[:1] in ("+", " "):
            lines.append((raw[0], raw[1:], number))
            number += 1
        elif in_hunk and raw[:1] == "-":
            lines.append(("-", raw[1:], number))
    close_hunk()
    return found


def _from_hunk(path: str, lines: list[tuple[str, str, int]], expected: ExpectedTag) -> list[Suggestion]:
    found, i = [], 0
    while i < len(lines):
        if lines[i][0] != "-":
            i += 1
            continue
        end = i
        while end < len(lines) and lines[end][0] == "-":
            end += 1
        run = [text for _, text, _ in lines[i:end]]
        before = lines[i - 1] if i else None
        after = lines[end] if end < len(lines) else None
        i = end
        # Lines that were replaced, not just deleted, need a person to look.
        if (before and before[0] == "+") or (after and after[0] == "+"):
            continue
        restore = _lines_to_restore(run, expected)
        if not restore:
            continue
        if after:
            found.append(Suggestion(path, after[2], "\n".join([*restore, after[1]])))
        elif before:
            found.append(Suggestion(path, before[2], "\n".join([before[1], *restore])))
    return found


def _lines_to_restore(run: list[str], expected: ExpectedTag) -> list[str]:
    key = re.escape(expected.key)
    assignment = re.compile(rf'(?:^|[{{,\s])(?:"{key}"|{key})\s*[=:]\s*(.+?),?\s*$')
    hits = [(n, m) for n, text in enumerate(run)
            if not text.lstrip().startswith(("#", "//")) and (m := assignment.search(text))]
    if len(hits) != 1:
        return []
    index, match = hits[0]
    literal = re.match(r'"([^"$%]*)"', match[1])
    if literal and literal[1] != expected.value:
        return []  # it held something else, so it is not ours to restore
    depths, depth = [], 0
    for text in run:
        depths.append(depth)
        depth += sum(text.count(c) for c in "{[(") - sum(text.count(c) for c in "}])")
        if depth < 0:
            return []
    if depth != 0:
        return []
    return [run[index]] if depths[index] == 0 and not re.search(r"[{\[(]", run[index]) else run
