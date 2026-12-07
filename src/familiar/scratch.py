"""The scratch files a task leaves in ``./tmp`` of a folder it works in directly (docs/harness-plan.md H7).

The system prompt used to ask the model to delete its scratch files before finishing; the program does it
now. In a worktree there is nothing to do: ``./tmp`` is never committed and the worktree is the chat's own.
Working directly in the user's folder, ``Scratch.take`` notes what ``./tmp`` holds when the task starts and
``Scratch.clean`` deletes, when it ends, only the regular files that were not there then, and the folders
that held only them. A file that was there before is kept even if the task changed it; a symbolic link is
neither followed nor deleted.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

FOLDER = "tmp"


def _walk(top: Path) -> tuple[set[str], set[str]]:
    """The regular files and the folders under *top*, as paths relative to it (not following links)."""
    files: set[str] = set()
    folders: set[str] = set()
    if top.is_symlink() or not top.is_dir():
        return files, folders
    for here, dirs, names in os.walk(top, followlinks=False):
        base = Path(here)
        for name in dirs:
            if not (base / name).is_symlink():
                folders.add((base / name).relative_to(top).as_posix())
        for name in names:
            path = base / name
            if not path.is_symlink() and path.is_file():
                files.add(path.relative_to(top).as_posix())
    return files, folders


@dataclass
class Scratch:
    """``./tmp`` of *root* as a task found it."""

    root: Path
    existed: bool = False
    files: set[str] = field(default_factory=set)
    folders: set[str] = field(default_factory=set)

    @classmethod
    def take(cls, root: Path) -> "Scratch":
        top = root / FOLDER
        files, folders = _walk(top)
        return cls(root, top.is_dir() and not top.is_symlink(), files, folders)

    def clean(self) -> list[str]:
        """Delete what the task added; return the files deleted, as ``tmp/...`` paths, sorted."""
        top = self.root / FOLDER
        files, folders = _walk(top)
        removed = []
        for name in sorted(files - self.files):
            try:
                (top / name).unlink()
                removed.append(f"{FOLDER}/{name}")
            except OSError:
                pass  # in use (a log a process still holds on Windows) or gone: left as it is
        for name in sorted(folders - self.folders, key=lambda n: n.count("/"), reverse=True):
            try:
                (top / name).rmdir()  # only when empty: a file kept inside keeps its folder
            except OSError:
                pass
        if not self.existed:
            try:
                top.rmdir()
            except OSError:
                pass
        return removed
