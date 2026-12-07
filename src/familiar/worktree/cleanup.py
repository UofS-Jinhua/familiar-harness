"""What isolation leaves on disk: the private snapshots of folders (H28) and the chats' worktrees (H29).

A snapshot directory (``worktree/direct.py``) is named by a hash of its folder's path; ``take`` writes the
folder into it since H28, and an older one is matched by hashing the folders the store knows. One whose
folder is gone, or that matches no folder at all, is an orphan: listed with the chats of deleted folders
and deleted only when the user says so. A folder that is only out of reach (an unplugged disk, a network
drive) looks gone too, which is why nothing here is deleted on sight.
"""

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from familiar import processes
from familiar.config import home_dir
from familiar.fsutil import tree_size
from familiar.store import ChatRecord, Store
from familiar.worktree import direct, git
from familiar.worktree import manager as wm
from familiar.worktree.commit_message import fallback_subject

SNAPSHOT_KEY = re.compile(r"^[0-9a-f]{16}$")


@dataclass
class SnapshotDir:
    """One directory under ``<home>/snapshots/``."""

    key: str  # the directory's name
    folder: str  # the folder it records (written by ``take``, or matched from a known folder); "" when neither
    size: int  # bytes
    reason: str  # why it is an orphan: "gone", "unreachable" (the folder's drive or share is not there), "unknown"
    chats: int  # chats of that folder still in the store (their clean-up takes the snapshot with them)


def _where(folder: str) -> str:
    """``""`` for a folder that is there, otherwise "gone" or "unreachable" (its drive or share is missing)."""
    if not folder:
        return "unknown"
    path = Path(folder)
    if path.is_dir():
        return ""
    return "gone" if not path.anchor or os.path.isdir(path.anchor) else "unreachable"


def _same(a: str, b: str) -> bool:
    return os.path.normcase(a) == os.path.normcase(b)


def _chats_of(store: Store, git_dir: Path) -> list[str]:
    return [c.id for c in store.list_chats(limit=-1) if direct.snapshot_dir(Path(c.work_dir)) == git_dir]


def running_in(store: Store, git_dir: Path) -> bool:
    """Whether a task is running (in any Familiar on this machine) in a chat whose folder *git_dir* records."""
    chats = set(_chats_of(store, git_dir))
    return any(chat_id in chats and processes.owner_alive(owner) for _, chat_id, owner in store.unfinished(False))


def _entry(store: Store, git_dir: Path, known: dict[str, str]) -> SnapshotDir:
    folder = direct.recorded_folder(git_dir) or known.get(git_dir.name, "")
    return SnapshotDir(git_dir.name, folder, tree_size(git_dir), _where(folder), len(_chats_of(store, git_dir)))


def _known(store: Store) -> dict[str, str]:
    return {direct.snapshot_dir(Path(folder)).name: folder for folder in store.known_folders()}


def snapshot_dirs(store: Store) -> list[SnapshotDir]:
    """Every snapshot directory with the folder it records and whether that folder is still there."""
    root = home_dir() / direct.SNAPSHOT_DIR
    if not root.is_dir():
        return []
    known = _known(store)
    return [_entry(store, path, known) for path in sorted(root.iterdir()) if path.is_dir()]


def orphan_snapshots(store: Store) -> list[SnapshotDir]:
    """The snapshot directories to offer for deletion: their folder is gone or unknown, and no chat of it is left.

    One whose folder still has chats goes with the last of them (``drop_with_last_chat``), so it is not
    listed twice.
    """
    return [entry for entry in snapshot_dirs(store) if entry.reason and not entry.chats]


def drop_with_last_chat(store: Store, folder: str | Path) -> bool:
    """Delete *folder*'s snapshot directory once its last chat is deleted; return whether it went.

    Asked again in the directory's lock: no chat of the folder is left, no task runs there, and the
    directory still records this folder.
    """
    git_dir = direct.snapshot_dir(Path(folder))
    if not git_dir.is_dir():
        return False

    def still_wanted() -> bool:
        recorded = direct.recorded_folder(git_dir)
        return bool(_chats_of(store, git_dir)) or running_in(store, git_dir) or bool(
            recorded and not _same(recorded, str(folder)))

    return direct.remove_snapshot(git_dir, still_wanted)


def drop_orphans(store: Store, keys: list[str]) -> tuple[int, int]:
    """Delete the chosen orphan snapshot directories; return how many went and their bytes.

    Each is checked again in its lock, so one whose folder came back, gained a chat or runs a task stays.
    """
    root = home_dir() / direct.SNAPSHOT_DIR
    count = size = 0
    for key in dict.fromkeys(keys):
        git_dir = root / key
        if not SNAPSHOT_KEY.match(key) or not git_dir.is_dir():
            continue
        bytes_ = tree_size(git_dir)

        def still_wanted(git_dir: Path = git_dir) -> bool:
            entry = _entry(store, git_dir, _known(store))
            return not entry.reason or bool(entry.chats) or running_in(store, git_dir)

        if direct.remove_snapshot(git_dir, still_wanted):
            count, size = count + 1, size + bytes_
    return count, size


# ----- chat worktrees (H29) ------------------------------------------------------------------------------

DAY = 86400.0
AUTO_KEEP_KEY = "worktree_auto_keep_days"  # settings: days without a task before a chat's worktree is kept
AUTO_KEEP_DAYS = 14  # when the setting is absent; 0 turns it off


@dataclass
class WorktreeRow:
    """A chat whose worktree folder is on disk, for the panel."""

    chat_id: str
    title: str
    project: str  # the folder the chat was started in
    repo: str
    path: str  # the worktree folder
    branch: str
    base: str
    last: float  # when its last task started or ended (the chat's creation when it has none)
    ahead: int  # commits on the chat branch past where it started
    dirty: bool  # uncommitted changes in the worktree
    local: list[str]  # files only this folder has (ignored or junk, not rebuildable): never kept automatically
    running: str  # "here", "elsewhere" (another Familiar on this machine) or ""


def running_chats(store: Store, here: str | None) -> dict[str, str]:
    """Which chats have a task running: in this server (*here*), or in another live Familiar process."""
    return {chat_id: "here" if chat_id == here else "elsewhere"
            for _, chat_id, owner in store.unfinished() if chat_id == here or processes.owner_alive(owner)}


def repositories(store: Store) -> list[Path]:
    """The repositories of every folder Familiar knows that is still there."""
    found: dict[str, Path] = {}
    for folder in store.known_folders():
        path = Path(folder)
        if path.is_dir():
            repo = git.repo_root(path)
            if repo is not None:
                found.setdefault(os.path.normcase(str(repo)), repo)
    return list(found.values())


def last_activity(store: Store, chat: ChatRecord) -> float:
    tasks = store.tasks(chat.id)
    return max([chat.updated, chat.created, *(t.finished or t.created for t in tasks)])


def worktree_rows(store: Store, running: dict[str, str], local: bool = True) -> list[WorktreeRow]:
    """Every chat with a worktree folder on disk, newest activity first."""
    chats = {c.id: c for c in store.list_chats(limit=-1) if c.branch}
    rows = []
    for repo in repositories(store):
        if not git.has_commits(repo):
            continue
        for wt in wm.pending(repo):
            chat = chats.get(wt.chat_id)
            if chat is None or not (wt.path / ".git").exists():
                continue
            rows.append(WorktreeRow(
                chat.id, chat.title, chat.work_dir, str(repo), str(wt.path), wt.branch, wt.base,
                last_activity(store, chat), len(wm.commits(wt)), git.is_dirty(wt.path),
                wm.local_only(wt.path) if local else [], running.get(chat.id, "")))
    return sorted(rows, key=lambda r: r.last, reverse=True)


def stray_worktrees(store: Store) -> list[wm.StrayWorktree]:
    """Worktree folders no chat owns and git's stale worktree entries, in every known repository."""
    known = {c.id for c in store.list_chats(limit=-1)}
    return [s for repo in repositories(store) for s in wm.strays(repo, known.__contains__)]


def remove_stray(store: Store, repo: str, path: str) -> bool:
    """Delete a stray the panel listed, if it is still one (checked again in the repository's lock)."""
    if not any(os.path.normcase(str(r)) == os.path.normcase(repo) for r in repositories(store)):
        return False
    known = {c.id for c in store.list_chats(limit=-1)}
    return wm.remove_stray(Path(repo), Path(path), known.__contains__)


def auto_keep_days(store: Store) -> int:
    try:
        return max(0, int(store.settings().get(AUTO_KEEP_KEY, AUTO_KEEP_DAYS)))
    except (TypeError, ValueError):
        return AUTO_KEEP_DAYS


def auto_keep(store: Store, busy: Callable[[str], bool], now: float | None = None,
              days: int | None = None) -> list[dict[str, Any]]:
    """Keep every worktree idle for longer than the setting: commit what is left, remove the folder, keep the branch.

    Only that undoable step (the next task in the chat makes the worktree again from its branch), never a
    discard. A chat whose folder holds files that would not survive in the branch is left for the user, and
    so is one with a task running; both are asked again in the repository's lock. Returns what happened to
    each idle chat: ``{chat_id, title, branch, repo, status, local}``.
    """
    days = auto_keep_days(store) if days is None else days
    if days <= 0:
        return []
    now = time.time() if now is None else now
    done = []
    for row in worktree_rows(store, {}, local=False):
        if now - row.last < days * DAY or busy(row.chat_id):
            continue
        wt = wm.load(Path(row.repo), row.chat_id)
        if wt is None:
            continue
        tasks = [t.task for t in store.tasks(row.chat_id)]
        try:
            status, local, _, _ = wm.keep_if_recoverable(
                wt, lambda diff: fallback_subject(tasks[-1] if tasks else "work in progress"),
                lambda: busy(row.chat_id))
        except (git.GitError, OSError, TimeoutError) as e:
            status, local = f"failed: {e}", []
        done.append({"chat_id": row.chat_id, "title": row.title, "branch": row.branch, "repo": row.repo,
                     "status": status, "local": local})
    return done
