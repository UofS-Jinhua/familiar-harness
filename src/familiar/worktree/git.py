"""A small wrapper around the git command line."""

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from familiar.procutil import quiet

FALLBACK_IDENTITY = ("-c", "user.name=Familiar", "-c", "user.email=familiar@localhost")
REOPEN_REFS = "refs/familiar/reopen/"


class GitError(Exception):
    """A git command failed."""

    def __init__(self, args: tuple[str, ...], result: subprocess.CompletedProcess[str]):
        detail = (result.stderr or result.stdout).strip()
        super().__init__(f"git {' '.join(args)} failed ({result.returncode}): {detail}")
        self.result = result


def git(*args: str, cwd: Path, check: bool = True, timeout: float = 300,
        input: str | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run git in *cwd* without prompts, with paths printed unquoted (so non-ASCII names survive)."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", **(env or {})}
    result = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args], cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, timeout=timeout, input=input, **quiet(),
    )
    if check and result.returncode != 0:
        raise GitError(args, result)
    return result


def current_tree(*args: str, cwd: Path, pathspecs: tuple[str, ...]) -> str:
    """Stage current files through a disposable index. The caller holds the repository lock."""
    with tempfile.TemporaryDirectory(prefix="familiar-checkpoint-") as temporary:
        index = Path(temporary) / "index"
        original = Path(out(*args, "rev-parse", "--path-format=absolute", "--git-path", "index", cwd=cwd))
        shutil.copyfile(original, index)
        env = {"GIT_INDEX_FILE": str(index)}
        git(*args, "add", "-A", "--", ".", *pathspecs, cwd=cwd, env=env)
        return git(*args, "write-tree", cwd=cwd, env=env).stdout.strip()


def checkpoint(*args: str, cwd: Path, task_id: str, steps: list[int], parent: str,
               pathspecs: tuple[str, ...]) -> tuple[str, list[str]]:
    """Record current files; move only checkpoint refs. The caller holds the repository lock."""
    tree = current_tree(*args, cwd=cwd, pathspecs=pathspecs)
    parents = ("-p", parent) if parent else ()
    commit = git(*identity_args(cwd, *args), *args, "commit-tree", tree, *parents,
                 "-m", f"familiar: checkpoint {task_id} steps {','.join(map(str, steps))}", cwd=cwd).stdout.strip()
    refs = [f"refs/familiar/checkpoints/{task_id}/{step}" for step in steps]
    for ref in refs:
        git(*args, "update-ref", ref, commit, cwd=cwd)
    return commit, refs


def changed_since(*args: str, cwd: Path, ref: str, pathspecs: tuple[str, ...]) -> list[str]:
    """Paths different from a retained checkpoint, without changing the real index or files."""
    if not succeeds(*args, "show-ref", "--verify", "--quiet", ref, cwd=cwd):
        return []
    tree = current_tree(*args, cwd=cwd, pathspecs=pathspecs)
    paths = git(*args, "diff", "--name-only", "--no-renames", "-z", ref, tree, cwd=cwd).stdout
    return [path for path in paths.split("\0") if path][:10]


def changed_paths(*args: str, cwd: Path, base: str, pathspecs: tuple[str, ...]) -> list[str]:
    """Paths added or changed since *base* (a commit or tree), untracked files included and deleted ones not,
    without changing the real index or files. The caller holds the lock."""
    tree = current_tree(*args, cwd=cwd, pathspecs=pathspecs)
    paths = git(*args, "diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", base, tree, cwd=cwd).stdout
    return [path for path in paths.split("\0") if path]


def checkpoint_diff(*args: str, cwd: Path, before: str, after: str, pathspecs: tuple[str, ...],
                    generated: tuple[str, ...], limit: int) -> str:
    """One step's diff for its reviewer (``review_diff``); an empty *after* compares current files through a
    temporary index."""
    tree = after or current_tree(*args, cwd=cwd, pathspecs=pathspecs)
    return review_diff(*args, revs=(before, tree), cwd=cwd, pathspecs=pathspecs, generated=generated, limit=limit)


def review_diff(*args: str, revs: tuple[str, ...], cwd: Path, pathspecs: tuple[str, ...],
                generated: tuple[str, ...], limit: int) -> str:
    """A diff for a reviewer: the stat of every changed file, then the patch of all but *generated* ones (lock
    files, built bundles), cut at *limit* characters; ``""`` when nothing changed. *args* are git's own options,
    *revs* what ``git diff`` compares (none: the working tree against the index)."""
    diff = (*args, "diff", "--no-ext-diff", "--no-color")
    stat = git(*diff, "--stat=120", *revs, "--", ".", *pathspecs, cwd=cwd).stdout.rstrip()
    if not stat:
        return ""
    patch = git(*diff, *revs, "--", ".", *pathspecs, *generated, cwd=cwd).stdout
    text = stat + "\n\n" + patch
    return text[:limit] + ("\n[... diff truncated; read the files themselves]" if len(text) > limit else "")


STAT_SUMMARY = re.compile(r"^ \d+ files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?$", re.MULTILINE)


def changed_lines(diff: str) -> int:
    """Lines added and removed in a ``review_diff``, by its stat's summary line: the patch after it may be cut, and
    leaves out lock files and bundles. Counted from the patch when the summary itself was cut off."""
    found = STAT_SUMMARY.search(diff)
    if found:
        return sum(int(n or 0) for n in found.groups())
    changed, hunk = 0, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            hunk = False
        elif line.startswith("@@ "):
            hunk = True
        elif hunk and line.startswith(("+", "-")):
            changed += 1
    return changed


def delete_checkpoints(*args: str, cwd: Path, task_ids: list[str]) -> None:
    """Delete each task's refs through git, including packed refs. The caller holds the lock."""
    for task_id in task_ids:
        refs = out(*args, "for-each-ref", "--format=%(refname)",
                   f"refs/familiar/checkpoints/{task_id}/", cwd=cwd)
        for ref in refs.splitlines():
            git(*args, "update-ref", "-d", ref, cwd=cwd)


def hold_reopen(*args: str, cwd: Path, task_id: str, step: int, sha: str) -> None:
    """Keep the checkpoint where a step was reopened. The caller holds the lock."""
    git(*args, "update-ref", f"{REOPEN_REFS}{task_id}/{step}", sha, cwd=cwd)


def release_reopen(*args: str, cwd: Path, task_id: str, step: int) -> None:
    """Drop a step's reopen ref. The caller holds the lock."""
    git(*args, "update-ref", "-d", f"{REOPEN_REFS}{task_id}/{step}", cwd=cwd)


def delete_reopens(*args: str, cwd: Path, task_ids: list[str]) -> None:
    """Delete each task's reopen refs, including packed refs. The caller holds the lock."""
    for task_id in task_ids:
        refs = out(*args, "for-each-ref", "--format=%(refname)", f"{REOPEN_REFS}{task_id}/", cwd=cwd)
        for ref in refs.splitlines():
            git(*args, "update-ref", "-d", ref, cwd=cwd)


def blob(*args: str, rev: str, path: str, cwd: Path, limit: int) -> tuple[bytes, bool] | None:
    """The first *limit* bytes of *path* (relative to *cwd*) as of *rev*, and whether there was more.

    ``None`` when the file is not in that commit or tree. Bytes, not text: the file may be in any encoding.
    """
    spec = f"{rev}:./{path}"
    size = git(*args, "cat-file", "-s", spec, cwd=cwd, check=False)
    if size.returncode != 0:
        return None
    if int(size.stdout.strip() or 0) > 8 * limit:
        return b"", True  # far too large to show; not worth reading
    result = subprocess.run(["git", *args, "cat-file", "blob", spec], cwd=cwd, capture_output=True, timeout=60,
                            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"), **quiet())
    if result.returncode != 0:
        return None
    data = result.stdout
    if len(data) <= limit:
        return data, False
    return data[:data.rfind(b"\n", 0, limit) + 1 or limit], True


def out(*args: str, cwd: Path) -> str:
    """Stdout of a successful git command, stripped."""
    return git(*args, cwd=cwd).stdout.strip()


def succeeds(*args: str, cwd: Path) -> bool:
    return git(*args, cwd=cwd, check=False).returncode == 0


def repo_root(path: Path) -> Path | None:
    """The top-level directory of the repository containing *path*, or ``None``."""
    directory = path if path.is_dir() else path.parent
    result = git("rev-parse", "--show-toplevel", cwd=directory, check=False)
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def common_dir(repo: Path) -> Path:
    """The shared ``.git`` directory (the same for every worktree of the repository)."""
    return Path(out("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo))


def has_commits(repo: Path) -> bool:
    return succeeds("rev-parse", "--verify", "--quiet", "HEAD", cwd=repo)


def current_branch(directory: Path) -> str | None:
    """The checked-out branch, or ``None`` when HEAD is detached."""
    result = git("symbolic-ref", "--quiet", "--short", "HEAD", cwd=directory, check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def head(directory: Path) -> str:
    return out("rev-parse", "HEAD", cwd=directory)


def branch_exists(repo: Path, branch: str) -> bool:
    return succeeds("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=repo)


def local_branches(repo: Path) -> list[str]:
    text = out("for-each-ref", "--format=%(refname:short)", "refs/heads/", cwd=repo)
    return [line for line in text.splitlines() if line]


def branches_and_head(repo: Path) -> tuple[list[str], str | None]:
    """``local_branches`` and ``current_branch`` from one git process (``%(HEAD)`` marks the checked-out one).

    Only a repository without commits, where HEAD names a branch that does not exist yet, asks again.
    """
    # Not ``out``: stripping the output would take the first line's marker (a space) with it.
    text = git("for-each-ref", "--format=%(HEAD)%(refname:short)", "refs/heads/", cwd=repo).stdout
    branches, head = [], None
    for line in text.splitlines():
        if line[1:]:
            branches.append(line[1:])
            head = line[1:] if line[0] == "*" else head
    return branches, head if branches else current_branch(repo)


def is_dirty(directory: Path) -> bool:
    """Whether the working tree has staged, unstaged or untracked (non-ignored) changes."""
    return bool(out("status", "--porcelain", "--untracked-files=normal", cwd=directory))


def has_tracked_changes(directory: Path) -> bool:
    """Whether tracked files have staged or unstaged edits (untracked files do not count)."""
    return not succeeds("diff", "--quiet", "HEAD", cwd=directory)


def identity_args(repo: Path, *args: str) -> tuple[str, ...]:
    """Extra ``-c`` options giving commits an author when the user has none configured."""
    email = git(*args, "config", "user.email", cwd=repo, check=False).stdout.strip()
    return () if email else FALLBACK_IDENTITY


@dataclass
class StatusEntry:
    """One line of ``git status --porcelain=v1``: index code, worktree code, path, and the source of a rename."""

    index: str
    worktree: str
    path: str
    original: str | None = None


def status_entries(directory: Path, untracked: str = "all") -> list[StatusEntry]:
    """Parse ``git status --porcelain=v1 -z`` (robust to spaces and non-ASCII names).

    Args:
        untracked: ``"all"`` lists every untracked file; ``"normal"`` lists an
            untracked folder once (path ending in ``/``), which is much faster
            when, say, an unignored virtualenv sits in the tree.
    """
    raw = git("status", "--porcelain=v1", "-z", f"--untracked-files={untracked}", cwd=directory).stdout
    fields = raw.split("\0")
    entries: list[StatusEntry] = []
    i = 0
    while i < len(fields) and fields[i]:
        record = fields[i]
        entry = StatusEntry(record[0], record[1], record[3:])
        if entry.index in "RC":
            entry.original = fields[i + 1]
            i += 1
        entries.append(entry)
        i += 1
    return entries


def worktree_checkouts(repo: Path) -> dict[str, Path]:
    """Map each checked-out branch to the worktree directory that has it."""
    text = out("worktree", "list", "--porcelain", cwd=repo)
    checkouts: dict[str, Path] = {}
    path: Path | None = None
    for line in text.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):]).resolve()
        elif line.startswith("branch refs/heads/") and path is not None:
            checkouts[line[len("branch refs/heads/"):]] = path
    return checkouts
