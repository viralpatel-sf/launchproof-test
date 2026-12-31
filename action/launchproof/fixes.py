"""Offers the fix as a GitHub suggestion that the engineer can commit (F11).

It puts back a tag line this pull request deleted, or adds the tag to a resource
this pull request adds. GitHub only allows suggestions on lines in the diff, so
anything else gets a copy-paste snippet in the comment instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Iterator, Optional

from .rules import ExpectedTag, Finding

Line = tuple[str, str, int]  # marker, text, line number in the new file
_RESOURCE = re.compile(r'resource\s+"([A-Za-z0-9_]+)"\s+"([A-Za-z0-9_-]+)"\s*\{\s*')
_HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Suggestion:
    path: str
    line: int
    content: str  # replaces the whole of `line`, or of `start` to `line`
    start: Optional[int] = None
    restores: bool = True  # False: adds the tag to a new resource


def suggestions(diff: str, expected: ExpectedTag, missing: Iterable[Finding] = ()) -> list[Suggestion]:
    """`diff` is git's unified diff from the merge base to the PR head."""
    hunks = list(_hunks(diff))
    restored = [s for path, lines in hunks for s in _from_hunk(path, lines, expected)]
    # A restored default tag may cover the new resources too, so don't offer both.
    return restored or _for_new_resources(hunks, expected, missing)


def _hunks(diff: str) -> Iterator[tuple[str, list[Line]]]:
    found: list[tuple[str, list[Line]]] = []
    path: Optional[str] = None
    lines: list[Line] = []
    number = 0

    def close_hunk() -> None:
        if path and path.endswith(".tf"):
            found.append((path, list(lines)))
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
    yield from found


def _for_new_resources(hunks: list[tuple[str, list[Line]]], expected: ExpectedTag,
                       missing: Iterable[Finding]) -> list[Suggestion]:
    # "module.a.aws_sqs_queue.q[0]" is written as resource "aws_sqs_queue" "q".
    missing = list(missing)
    if any(f.type == "aws_autoscaling_group" or f.type.startswith("awscc_") for f in missing):
        return []  # those write their tags differently
    wanted = {tuple(re.sub(r"\[[^\]]*\]$", "", f.address).split(".")[-2:]) for f in missing}
    tag = f"{_quote(expected.key)} = {_quote(expected.value)}"
    found: dict[tuple[str, ...], list[Suggestion]] = {}
    for path, lines in hunks:
        for start, (marker, text, number) in enumerate(lines):
            header = _RESOURCE.fullmatch(text) if marker == "+" else None
            if not header or header.groups() not in wanted:
                continue
            block = _added_block(lines, start)
            if block is None:
                continue
            tags = [line for line in block if re.match(r"\s*tags\s*=", line[1])]
            if not tags:
                new = Suggestion(path, number, "\n".join([text, "  tags = {", f"    {tag}", "  }", ""]), restores=False)
            elif len(tags) == 1 and re.fullmatch(r"\s*tags\s*=\s*\{\s*", tags[0][1]):
                indent = re.match(r"\s*", tags[0][1])[0]  # type: ignore[index]
                new = Suggestion(path, tags[0][2], f"{tags[0][1]}\n{indent}  {tag}", restores=False)
            else:
                continue  # tags come from an expression, so a person needs to look
            found.setdefault(header.groups(), []).append(new)
    # The same name in two folders is ambiguous: only one of them may be the one that failed.
    # A fix for only some of the resources would leave the check red, so then offer none.
    if set(found) != wanted or any(len(places) != 1 for places in found.values()):
        return []
    return [places[0] for places in found.values()]


def _added_block(lines: list[Line], start: int) -> Optional[list[Line]]:
    """The whole resource, if this pull request adds all of it."""
    depth = 0
    for end in range(start, len(lines)):
        marker, text, _ = lines[end]
        if marker != "+":
            return None
        depth += text.count("{") - text.count("}")
        if depth == 0:
            return lines[start:end + 1]
    return None


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("${", "$${").replace("%{", "%%{") + '"'


def _from_hunk(path: str, lines: list[Line], expected: ExpectedTag) -> list[Suggestion]:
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
        if after and after[0] == "+" and not (before and before[0] == "+"):
            added = lines[end:]
            added = added[:next((n for n, line in enumerate(added) if line[0] != "+"), len(added))]
            restore = _lines_to_restore(run, expected)
            # Deleting a line makes "terraform fmt" realign its neighbours. If spacing
            # is all that differs, put the original lines back, tag included.
            if restore and _words(t for t in run if t not in restore) == _words(t for _, t, _ in added):
                found.append(Suggestion(path, added[-1][2], "\n".join(run),
                                        start=added[0][2] if len(added) > 1 else None))
            continue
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


def _words(lines: Iterable[str]) -> list[list[str]]:
    return [text.split() for text in lines]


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
