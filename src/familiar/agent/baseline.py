"""The files as they were before the agent changed them, put back for the length of one command.

A check that fails is held against the change (``checks.py``): finish is refused once and the verdict is
``failing``. Measured on SWE-bench Verified (eval-freeze-3): 12 of the 28 refusals of code that already passed
the hidden tests were checks that failed on the original code as well (an offline container, a Python-version
incompatibility, a test that was already broken). To tell those apart the program runs the failing check once
more on the code as it was, and compares which tests fail (``CheckLog.compare_with_original``).

"As it was" is the state of the work tree when the agent first ran (``begin``), rebuilt without touching git:

* a file the agent wrote with Write or Edit: its bytes before the first such write (``keep``);
* any other file that differs from HEAD now and did not at the start (a Bash ``sed -i``, a script that wrote
  code, a sub-agent): HEAD's version, or no file at all when it is untracked;
* anything the program cannot rebuild -- a file that was already changed at the start and has changed again
  without Write or Edit, a new commit, a renamed file -- makes the swap refuse (``Unavailable``) rather than
  run on a mixture of old and new code.

Ignored files (build output, caches) are left as they are. Before the swap the current files are copied to a
folder of their own (kept if putting them back fails), and each file is put back only if it still holds what the
swap wrote: a file someone else saved meanwhile is left alone, and the agent's version stays in that folder.
Modification times move forward on both writes, so neither Python's byte-code cache nor a build tool keeps a
result compiled from the other version.
"""

import contextlib
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from familiar.procutil import quiet
from familiar.worktree import git

MAX_ENTRIES = 2000  # a work tree with more changed or untracked files is not one this is for (a dataset, a venv)
FORWARD_SECONDS = 2  # how far ahead of the previous version's modification time each write is dated


class Unavailable(Exception):
    """The files as they were cannot be rebuilt here; the message says why."""


def _stat(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _entries(root: Path) -> dict[str, str]:
    """Each changed or untracked (non-ignored) path relative to *root*, with its two-letter status."""
    entries = git.status_entries(root, untracked="all")
    if len(entries) > MAX_ENTRIES:
        raise Unavailable(f"more than {MAX_ENTRIES} changed or untracked files")
    found = {}
    for entry in entries:
        if entry.original is not None:
            raise Unavailable(f"`{entry.original}` was renamed")
        found[entry.path] = entry.index + entry.worktree
    return found


class Baseline:
    """What the work tree held when the agent started, enough to put it back for one command."""

    def __init__(self) -> None:
        self.root: Path | None = None
        self.why_not = "it was never recorded"  # why the files as they were cannot be rebuilt; "" when they can
        self._head = ""
        self._dirty: dict[str, tuple[int, int] | None] = {}  # changed at the start: size and mtime then
        self._kept: dict[str, bytes | None] = {}  # bytes before the agent's first Write or Edit (None: no file)

    def begin(self, root: Path) -> None:
        """Record the work tree as the agent finds it (once; later calls keep the first record)."""
        if self.root is not None:
            return
        self.root = Path(root).resolve()
        try:
            top = git.repo_root(self.root)
            if top is None or top != self.root or not git.has_commits(self.root):
                self.why_not = "the folder is not the top of a git work tree with commits"
                return
            self._head = git.head(self.root)
            self._dirty = {path: _stat(self.root / path) for path in _entries(self.root)}
            self.why_not = ""
        except (Unavailable, git.GitError, OSError) as e:
            self.why_not = str(e) or type(e).__name__

    def keep(self, path: Path) -> None:
        """Before a Write or Edit of *path*: remember its bytes, the first time only."""
        if self.root is None or self.why_not:
            return
        try:
            relative = Path(path).resolve().relative_to(self.root).as_posix()
        except ValueError:
            return
        if relative not in self._kept:
            try:
                self._kept[relative] = (self.root / relative).read_bytes()
            except FileNotFoundError:
                self._kept[relative] = None
            except OSError:
                self.why_not = f"`{relative}` could not be read before it was written"

    def _plan(self) -> dict[str, bytes | None]:
        """Each path that differs from the start, with what it held then (None: no file)."""
        assert self.root is not None
        if git.head(self.root) != self._head:
            raise Unavailable("a commit was made since the task started")
        now = _entries(self.root)
        plan: dict[str, bytes | None] = {}
        for path in set(now) | set(self._dirty) | set(self._kept):
            if path in self._kept:
                plan[path] = self._kept[path]
            elif path not in self._dirty:  # clean at the start: it held HEAD's version, or nothing
                if now[path] == "??":
                    plan[path] = None
                else:
                    plan[path] = _in_head(self.root, path)
            elif _stat(self.root / path) != self._dirty[path]:
                raise Unavailable(f"`{path}` was already changed at the start and changed again outside Write or Edit")
        # Only what differs from the start now: a kept file the agent wrote back as it was needs nothing.
        return {path: data for path, data in plan.items() if _read(self.root / path) != data}

    @contextlib.contextmanager
    def swapped(self) -> Iterator[list[str]]:
        """The files as they were, for the body of the ``with``; yields the paths put back. ``Unavailable``
        when that cannot be done safely; then nothing was changed."""
        if self.root is None or self.why_not:
            raise Unavailable(self.why_not or "it was never recorded")
        try:
            plan = self._plan()
        except (git.GitError, OSError, subprocess.SubprocessError) as e:
            raise Unavailable(str(e) or type(e).__name__) from e
        root = self.root
        aside = Path(tempfile.mkdtemp(prefix="familiar-baseline-"))
        current: dict[str, bytes | None] = {}
        written: dict[str, bytes | None] = {}
        try:
            for path in plan:
                data = _read(root / path)
                current[path] = data
                if data is not None:
                    (aside / path).parent.mkdir(parents=True, exist_ok=True)
                    (aside / path).write_bytes(data)
            for path, data in plan.items():
                _put(root / path, data)
                written[path] = data
            yield sorted(plan)
        finally:
            failed = []
            for path, data in written.items():
                target = root / path
                if _read(target) != data:  # someone else saved it meanwhile: theirs stays
                    failed.append(path)
                    continue
                try:
                    _put(target, current[path])
                except OSError:
                    failed.append(path)
            if failed:
                (aside / "NOT-PUT-BACK.txt").write_text("\n".join(failed) + "\n", encoding="utf-8")
            else:
                shutil.rmtree(aside, ignore_errors=True)


def _in_head(root: Path, path: str) -> bytes | None:
    """HEAD's bytes of *path* (``None``: HEAD has no such file, as for a file staged as new)."""
    shown = subprocess.run(["git", "cat-file", "blob", f"HEAD:{path}"], cwd=root, capture_output=True,
                           check=False, timeout=60, **quiet())
    return shown.stdout if shown.returncode == 0 else None


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        return b""


def _put(path: Path, data: bytes | None) -> None:
    """Write *data* to *path* (``None``: remove it), dated after both its previous version and now."""
    before = _stat(path)
    if data is None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = max(time.time_ns(), before[1] if before else 0) + FORWARD_SECONDS * 1_000_000_000
    os.utime(path, ns=(stamp, stamp))
