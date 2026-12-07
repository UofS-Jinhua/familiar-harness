"""A task-start snapshot of the other chats in the user's project folder."""

from datetime import datetime
from itertools import combinations
from pathlib import Path

from familiar.agent.rules import feature
from familiar.store import ChatRecord, Store
from familiar.worktree import git, manager

MAX_SESSIONS = 5
MAX_CHARS = 800
HEADING = "## Other sessions in this project"
BOUNDARY = "Changes on another session's unmerged branch are not in your working copy."
SEARCH_BOUNDARY = BOUNDARY.removesuffix(".") + "; use SearchHistory for details."


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _title(chat: ChatRecord) -> str:
    return _short(" ".join(chat.title.split()), 32)


def _outcome(chat: ChatRecord) -> str:
    if chat.last_verdict == "failing":
        return "failed checks"
    return "completed" if chat.last_reason in ("finished", "implicit_finish") else "unfinished"


def other_sessions(store: Store, work_dir: Path, chat_id: str) -> str:
    """Summarize recent peers and overlapping pending branches, including the current chat's."""
    chats = sorted(store.list_chats(work_dir, limit=-1), key=lambda chat: chat.updated, reverse=True)
    others = [chat for chat in chats if chat.id != chat_id]
    if not others:
        return ""
    boundary = BOUNDARY
    if feature("search-history"):
        boundary = SEARCH_BOUNDARY

    status = manager.repo_status(work_dir)
    branches = {branch.chat_id: branch for branch in status.pending}
    relevant = {chat.id for chat in chats}
    files = {wt.chat_id: set(git.out("diff", "--name-only", wt.baseline, wt.branch, cwd=wt.repo).splitlines())
             for wt in manager.pending(status.repo) if wt.chat_id in relevant} if branches else {}
    titles = {chat.id: _title(chat) for chat in chats}
    conflicts = [(left, right, sorted(files[left] & files[right]))
                 for left, right in combinations(files, 2) if files[left] & files[right]]

    rows = {}
    for chat in others[:MAX_SESSIONS]:
        branch = branches.get(chat.id)
        state = "direct in folder"
        if chat.branch:
            state = f"pending {branch.commits} commits" if branch is not None else "closed"
        first_line = chat.last_task.partition("\n")[0].strip()
        task = (f"{_short(first_line, 56)}; {_outcome(chat)}"
                if chat.task_count else "no tasks yet")
        when = datetime.fromtimestamp(chat.updated).strftime("%Y-%m-%d %H:%M")
        rows[chat.id] = f'- "{_title(chat)}" | {when} | {task} | {state}'

    while rows:
        visible = {chat_id, *(chat.id for chat in others)}
        # Shorten file lists before dropping the oldest session as a whole line. Warnings for a dropped
        # session leave with it, so the snapshot stays bounded even when every pair overlaps.
        for count in (3, 1):
            warnings = []
            for left, right, shared in conflicts:
                if left not in visible or right not in visible:
                    continue
                names = ", ".join(_short(name, 120) for name in shared[:count])
                if len(shared) > count:
                    names += f" and {len(shared) - count} more"
                warnings.append(f'"{titles[left]}" / "{titles[right]}": {names}')
            warning = ["Merge conflicts: " + "; ".join(warnings)] if warnings else []
            block = "\n".join([HEADING, *rows.values(), *warning, boundary])
            if len(block) <= MAX_CHARS:
                return block
        dropped = others.pop().id
        if dropped in rows:
            del rows[dropped]
    return ""
