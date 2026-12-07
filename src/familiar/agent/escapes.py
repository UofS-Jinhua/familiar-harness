"""Escape hatches: lines that make a check stop complaining instead of satisfying it (docs/harness-plan.md H23).

A suppression comment, a skipped test, an exception swallowed whole, a fixed wait in a test: each turns a
check green without fixing what it found, and the next task copies it as the project's way. They are found by
their words alone, nothing is run (design principle 7), and only those a task added count: a file's lines are
compared, as a multiset, with the same file at the task's start or before the current run first wrote it.
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath

from familiar.agent.checks import PYTHON_CODE, WEB_CODE

START_LIMIT = 1_000_000  # bytes read of a file at the task's start; the private snapshot leaves larger files out too


@dataclass
class TaskStart:
    """Where the task started, Continues included (H42): the paths changed since, relative to the workspace root,
    and a file's bytes then, as ``git.blob`` gives them (``None``: it was not there)."""

    changed: Callable[[], list[str]]
    read: Callable[[str], tuple[bytes, bool] | None]


# (label, pattern, only in test files)
PYTHON = (
    ("# noqa", re.compile(r"#\s*noqa\b", re.IGNORECASE), False),
    ("# type: ignore", re.compile(r"#\s*type:\s*ignore\b"), False),
    ("# pragma: no cover", re.compile(r"#\s*pragma:\s*no\s*cover\b"), False),
    ("skipped test", re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.skip\(|@unittest\.skip"), False),
    ("sleep in a test", re.compile(r"\b(?:time|asyncio)\.sleep\("), True),
)
WEB = (
    ("eslint-disable", re.compile(r"eslint-disable"), False),
    ("@ts-ignore", re.compile(r"@ts-(?:ignore|nocheck|expect-error)\b"), False),
    ("as any", re.compile(r"\bas\s+any\b"), False),
    ("skipped test", re.compile(r"\b(?:it|test|describe)\.(?:skip|only|todo)\(|\bx(?:it|test|describe)\("), False),
    ("timer in a test", re.compile(r"\bsetTimeout\("), True),
)
EXCEPT_LINE = re.compile(r"^\s*except\b[^:]*:\s*(pass)?\s*(#.*)?$")
SWALLOWED = "except: pass"


def covered(path: Path) -> bool:
    """Whether *path* is code whose escape hatches are known here."""
    return path.suffix.lower() in (*PYTHON_CODE, *WEB_CODE)


def is_test(relative: PurePath) -> bool:
    """Whether *relative*, a path relative to the workspace root, names a test file."""
    name = relative.name.lower()
    return (name.startswith("test_") or name.endswith(("_test.py", "conftest.py"))
            or any(part in ("test", "tests", "__tests__", "e2e") for part in (p.lower() for p in relative.parts[:-1]))
            or re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", name) is not None)


def find(relative: PurePath, text: str) -> list[tuple[int, str, str]]:
    """The escape hatches in *text* at *relative*: (line number, label, the line stripped)."""
    suffix = relative.suffix.lower()
    patterns = PYTHON if suffix in PYTHON_CODE else WEB if suffix in WEB_CODE else ()
    test = is_test(relative)
    lines = text.splitlines()
    found = []
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        for label, pattern, tests_only in patterns:
            if (test or not tests_only) and pattern.search(line):
                found.append((number, label, stripped))
        if suffix in PYTHON_CODE:
            match = EXCEPT_LINE.match(line)
            if match and (match[1] or _next_is_pass(lines, number)):
                found.append((number, SWALLOWED, stripped))
    return found


def _next_is_pass(lines: list[str], number: int) -> bool:
    """Whether the first non-blank line after line *number* (1-based) is a bare ``pass``, the handler's only one."""
    rest = [line for line in lines[number:] if line.strip()]
    if not rest or rest[0].strip() != "pass":
        return False
    indent = len(rest[0]) - len(rest[0].lstrip())
    return len(rest) == 1 or len(rest[1]) - len(rest[1].lstrip()) < indent


def baseline(path: Path, relative: PurePath) -> Counter[tuple[str, str]]:
    """What *path* has now, before the task writes it: an empty count for a new file."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return Counter()
    return Counter((label, line) for _, label, line in find(relative, text))


def start_count(start: TaskStart, relative: str) -> Counter[tuple[str, str]] | None:
    """Escape hatches at the task's start: an empty count for a new file, ``None`` if too large to read."""
    blob = start.read(relative)
    if blob is None:
        return Counter()
    data, truncated = blob
    if truncated:
        return None
    text = data.decode("utf-8", errors="replace")
    return Counter((label, line) for _, label, line in find(PurePosixPath(relative), text))


def added(path: Path, relative: PurePath, before: Counter[tuple[str, str]]) -> list[tuple[int, str, str]]:
    """The escape hatches *path* has now beyond those counted in *before*, in file order."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    left = Counter(before)
    new = []
    for number, label, line in find(relative, text):
        if left[(label, line)]:
            left[(label, line)] -= 1
        else:
            new.append((number, label, line))
    return new
