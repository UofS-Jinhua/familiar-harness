"""Layer 5: each chat works on its own branch in its own git worktree.

Adapted from KISS Sorcar's ``WorktreeSorcarAgent`` / ``GitWorktreeOps`` with
one deliberate change. KISS gives every task a fresh branch and auto-merges a
finished task into the user's branch when the next task starts. Here the unit
is a chat: its tasks accumulate on ``la/<chat id>`` (one commit per task), a
follow-up task sees the earlier ones' changes, and nothing reaches the user's
branch until they choose to merge. Kept from KISS:

* the user's uncommitted changes are copied in as a baseline commit, so the
  agent sees what the user sees;
* merging squashes only the commits after that baseline, via
  ``cherry-pick --no-commit``, with ``-X theirs`` only when the base has not
  moved (it resolves conflicts that the baseline itself would create);
* all state lives in git (branch names and ``branch.<name>.la-*`` config), so
  it survives crashes and any process can list it;
* the worktree directory sits in ``<repo>/.la-worktrees/`` and is hidden via
  ``.git/info/exclude``, not ``.gitignore``.
"""

import os
import re
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from familiar.attachments import ATTACHMENT_DIR
from familiar.fsutil import remove_tree
from familiar.tools.workspace import is_venv_dir
from familiar.worktree import git
from familiar.worktree.lock import file_lock

WORKTREE_DIR = ".la-worktrees"
BRANCH_PREFIX = "la/"
BASELINE_MESSAGE = "la: baseline with the user's uncommitted changes"
MAX_DIFF_CHARS = 8000
# In a review's stat, not in its patch: a lock file or a built bundle would fill the reviewer's diff before the
# source. Measured on a voxel-island run: 4,904 of a step's 5,801 diff lines were dist/ and package-lock.json.
GENERATED_PATHSPECS = (
    *(f":(exclude,glob)**/{name}" for name in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
                                               "uv.lock", "Cargo.lock")),
    ":(exclude,glob)**/dist/**", ":(exclude,glob)**/build/**", ":(exclude,glob)**/*.min.*", ":(exclude,glob)**/*.map",
)
# Never copied into or committed from a worktree, even when the project does not ignore them:
# caches and dependency folders at any depth, and top-level environments and the agent's scratch dir.
JUNK_DIRS = ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules")
JUNK_TOP_DIRS = (".venv", "venv", "tmp", WORKTREE_DIR, ATTACHMENT_DIR)
JUNK_SUFFIXES = (".pyc",)
# A command's "2>nul" leaves a file of this name in Git Bash. git for Windows cannot read it (the name opens
# the null device: "short read while indexing nul"), so staging it would fail the whole commit.
JUNK_NAMES = ("nul",)
# Git can reject an ignored directory even in an exclusion with a literal prefix.
# A character class keeps the same exact name without treating it as an explicit ignored path.
JUNK_PATHSPECS = (
    *(f":(exclude,glob)**/{d}/**" for d in JUNK_DIRS),
    *(f":(exclude,glob)[{d[0]}]{d[1:]}/**" for d in JUNK_TOP_DIRS),
    *(f":(exclude,glob)**/*{s}" for s in JUNK_SUFFIXES),
    *(f":(exclude,glob,icase)**/{n}" for n in JUNK_NAMES),
)


def _top_exclude_spec(name: str) -> str:
    """Git exclude pathspec for top-level *name*, using a leading character class when safe."""
    escaped = "".join(f"\\{c}" if c in "*?[]\\" else c for c in name)
    if name and name[0] not in "*?[]\\":
        rest = "".join(f"\\{c}" if c in "*?[]\\" else c for c in name[1:])
        return f":(exclude,glob)[{name[0]}]{rest}/**"
    return f":(exclude,glob){escaped}/**"


def junk_pathspecs(directory: Path) -> tuple[str, ...]:
    """``JUNK_PATHSPECS`` plus any custom-named top-level Python environments in *directory*."""
    extra: list[str] = []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        entries = []
    for entry in entries:
        if entry.name in JUNK_TOP_DIRS:
            continue
        try:
            if entry.is_dir(follow_symlinks=False) and is_venv_dir(Path(entry.path)):
                extra.append(_top_exclude_spec(entry.name))
        except OSError:
            continue
    return (*JUNK_PATHSPECS, *sorted(extra)) if extra else JUNK_PATHSPECS


def is_junk(relative: str, root: Path | None = None) -> bool:
    """Whether a repository-relative path (``/``-separated) is junk that must not travel."""
    parts = relative.rstrip("/").split("/")
    return (
        any(part in JUNK_DIRS for part in parts)
        or parts[0] in JUNK_TOP_DIRS
        or (root is not None and bool(parts[0]) and is_venv_dir(root / parts[0]))
        or relative.endswith(JUNK_SUFFIXES)
        or parts[-1].lower() in JUNK_NAMES
    )


# What a worktree may hold outside its branch and still lose nothing when the folder goes (H29): what an
# install, a build or a test run puts back. ``keep`` commits everything else that git does not ignore.
REBUILDABLE_DIRS = (*JUNK_DIRS, *JUNK_TOP_DIRS, "env", "dist", "build", "out", "target", "coverage", "htmlcov",
                    ".tox", ".nox", ".cache", ".parcel-cache", ".turbo", ".next", ".nuxt", ".svelte-kit",
                    ".angular", ".gradle", ".eggs", ".hypothesis", ".ipynb_checkpoints")
REBUILDABLE_SUFFIXES = (*JUNK_SUFFIXES, ".pyo", ".log", ".egg-info", ".egg-info/", ".tsbuildinfo")
REBUILDABLE_NAMES = (*JUNK_NAMES, ".ds_store", "thumbs.db", ".coverage")


def rebuildable(relative: str, root: Path | None = None) -> bool:
    """Whether a path git leaves out of the branch is something the project can make again."""
    parts = relative.rstrip("/").split("/")
    return (any(part in REBUILDABLE_DIRS for part in parts)
            or (root is not None and bool(parts[0]) and is_venv_dir(root / parts[0]))
            or relative.endswith(REBUILDABLE_SUFFIXES)
            or parts[-1].lower() in REBUILDABLE_NAMES)


MessageFor = Callable[[str], str]


@dataclass
class ChatWorktree:
    """A chat's branch and worktree."""

    repo: Path
    chat_id: str
    branch: str
    base: str
    start: str
    baseline: str
    subdir: str = ""

    @property
    def path(self) -> Path:
        return self.repo / WORKTREE_DIR / self.chat_id

    @property
    def work_dir(self) -> Path:
        """Where the agent works: the same subdirectory the user started from."""
        return self.path / self.subdir if self.subdir else self.path

    @property
    def carries_user_changes(self) -> bool:
        return self.baseline != self.start


@dataclass
class Prepared:
    """Result of ``prepare``: a worktree, or the reason the task runs directly in the user's directory."""

    worktree: ChatWorktree | None
    created: bool = False
    restored: bool = False
    reason: str = ""


@dataclass
class MergeResult:
    """``status`` is ``merged``, ``nothing``, ``conflict`` or ``failed``."""

    status: str
    message: str
    commit: str | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class BranchSummary:
    """A pending chat branch, for status displays."""

    chat_id: str
    branch: str
    base: str
    commits: int
    files: int
    checked_out: bool


@dataclass
class RepoStatus:
    """What a status bar shows: the user's branch, uncommitted files, and pending chat branches."""

    repo: Path | None
    branch: str | None
    dirty_files: int
    pending: list[BranchSummary]
    branches: list[str] = field(default_factory=list)  # every local branch, for the branch picker


def _lock(repo: Path):
    return file_lock(git.common_dir(repo) / "familiar.lock")


def branch_name(chat_id: str) -> str:
    return BRANCH_PREFIX + chat_id


def _exclude_worktree_dir(repo: Path) -> None:
    exclude = git.common_dir(repo) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    if f"/{WORKTREE_DIR}/" not in lines:
        with open(exclude, "a", encoding="utf-8") as f:
            f.write(("\n" if lines and lines[-1] else "") + f"/{WORKTREE_DIR}/\n")


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        remove_tree(path)
    elif path.exists() or path.is_symlink():
        if path.exists():
            os.chmod(path, stat.S_IWRITE)
        path.unlink()


def _ignore_junk(directory: str, names: list[str]) -> set[str]:
    return {n for n in names if n in JUNK_DIRS or n.endswith(JUNK_SUFFIXES) or n.lower() in JUNK_NAMES}


def copy_uncommitted(repo: Path, destination: Path) -> None:
    """Reproduce the working-tree changes of *repo* (edits, new files and folders, deletions, renames)
    in *destination*, skipping junk such as an unignored ``.venv``."""
    for entry in git.status_entries(repo, untracked="normal"):
        if is_junk(entry.path, repo):
            continue
        if entry.original:
            _remove(destination / entry.original)
        source = repo / entry.path
        target = destination / entry.path
        if not source.exists():
            _remove(target)
        elif source.is_dir():  # an untracked folder (``git status`` lists it once, with a trailing /)
            shutil.copytree(source, target, ignore=_ignore_junk, dirs_exist_ok=True)
        elif source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def _records(repo: Path, pattern: str) -> dict[str, dict[str, str]]:
    """Branch → its ``la-`` keys in git config (base, start, baseline, subdir), for the branches *pattern* matches."""
    result = git.git("config", "--get-regexp", rf"^branch\.{pattern}\.la-", cwd=repo, check=False)
    records: dict[str, dict[str, str]] = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        branch, _, name = key.removeprefix("branch.").rpartition(".la-")
        records.setdefault(branch, {})[name] = value
    return records


def _worktree(repo: Path, branch: str, values: dict[str, str]) -> ChatWorktree | None:
    if not {"base", "start", "baseline"} <= values.keys():
        return None
    return ChatWorktree(repo, branch[len(BRANCH_PREFIX):], branch, values["base"], values["start"],
                        values["baseline"], values.get("subdir", ""))


def load(repo: Path, chat_id: str) -> ChatWorktree | None:
    """The chat's worktree record, read back from git config, or ``None``."""
    branch = branch_name(chat_id)
    if not git.branch_exists(repo, branch):
        return None
    return _worktree(repo, branch, _records(repo, re.escape(branch)).get(branch, {}))


def pending(repo: Path, branches: list[str] | None = None) -> list[ChatWorktree]:
    """Every chat branch in *repo* that has not been merged or discarded.

    *branches*: the repository's local branches when the caller has them already. The chat branches' records
    come from one ``git config`` for all of them (it was two git processes per branch: measured on Windows, a
    status refresh with three chat branches started 21 git processes).
    """
    if branches is None:
        branches = git.out("for-each-ref", "--format=%(refname:short)", f"refs/heads/{BRANCH_PREFIX}",
                           cwd=repo).splitlines()
    names = [name for name in branches if name.startswith(BRANCH_PREFIX)]
    records = _records(repo, re.escape(BRANCH_PREFIX) + ".*") if names else {}
    found = [_worktree(repo, name, records.get(name, {})) for name in names]
    return [wt for wt in found if wt is not None]


def _create(repo: Path, chat_id: str, base: str, subdir: str, copy_changes: bool) -> ChatWorktree:
    branch = branch_name(chat_id)
    _exclude_worktree_dir(repo)
    start = git.out("rev-parse", f"refs/heads/{base}^{{commit}}", cwd=repo)
    worktree = ChatWorktree(repo, chat_id, branch, base, start, start, subdir)
    git.git("worktree", "add", "--quiet", "-b", branch, str(worktree.path), start, cwd=repo)
    if copy_changes and git.is_dirty(repo):
        copy_uncommitted(repo, worktree.path)
        if _stage(worktree.path):
            git.git(*git.identity_args(repo), "commit", "--quiet", "--no-verify", "-m", BASELINE_MESSAGE,
                    cwd=worktree.path)
            worktree.baseline = git.head(worktree.path)
    for key, value in (("base", base), ("start", start), ("baseline", worktree.baseline),
                       ("subdir", subdir), ("chat", chat_id)):
        git.git("config", f"branch.{branch}.la-{key}", value, cwd=repo)
    return worktree


def prepare(work_dir: str | Path, chat_id: str, base: str | None = None) -> Prepared:
    """Get the chat's worktree, creating it (or re-creating a kept one) as needed.

    Args:
        work_dir: The directory the user asked the agent to work in.
        chat_id: The chat; its branch is ``la/<chat_id>``.
        base: Branch to start from and merge back into (default: the checked-out branch).
            Ignored when the chat already has a branch.
    """
    work_dir = Path(work_dir).resolve()
    repo = git.repo_root(work_dir)
    if repo is None:
        return Prepared(None, reason="not a git repository")
    if WORKTREE_DIR in work_dir.relative_to(repo).parts:
        return Prepared(None, reason="the directory is itself inside a Familiar worktree")
    if not git.has_commits(repo):
        return Prepared(None, reason="the repository has no commits yet")
    subdir = work_dir.relative_to(repo).as_posix() if work_dir != repo else ""
    with _lock(repo):
        existing = load(repo, chat_id)
        if existing is not None:
            if (existing.path / ".git").exists():
                return Prepared(existing)
            git.git("worktree", "prune", cwd=repo)
            git.git("worktree", "add", "--quiet", str(existing.path), existing.branch, cwd=repo)
            return Prepared(existing, restored=True)
        current = git.current_branch(repo)
        base = base or current
        if base is None:
            return Prepared(None, reason="HEAD is detached; choose a base branch")
        if not git.branch_exists(repo, base):
            return Prepared(None, reason=f"there is no branch named {base!r}")
        return Prepared(_create(repo, chat_id, base, subdir, copy_changes=base == current), created=True)


def working_diff(worktree: ChatWorktree, limit: int = MAX_DIFF_CHARS, base: str = "") -> str:
    """What this task changed in the worktree and has not committed yet, or everything since commit *base*.

    ``add -N`` records the intent to add untracked files, which is what makes new
    files show up in ``git diff``; the real staging still happens at commit time.
    *base* is the commit a continued task started from: that task committed its work when it ended.
    """
    directory = worktree.path
    if not (directory / ".git").exists():
        return ""
    specs = junk_pathspecs(directory)
    git.git("add", "-N", "--", ".", *specs, cwd=directory, check=False)
    return git.review_diff(revs=(base,) if base else (), cwd=directory, pathspecs=specs,
                           generated=GENERATED_PATHSPECS, limit=limit)


def _stage(directory: Path) -> bool:
    """Stage every change except junk; return whether anything is staged."""
    git.git("add", "-A", "--", ".", *junk_pathspecs(directory), cwd=directory)
    return not git.succeeds("diff", "--cached", "--quiet", cwd=directory)


def commit_changes(worktree: ChatWorktree, message_for: MessageFor) -> tuple[str, str] | None:
    """Commit what the agent changed; return ``(sha, subject)``, or ``None`` if nothing changed.

    *message_for* receives the staged diff (stat plus truncated patch) and returns the message.
    """
    path = worktree.path
    if not _stage(path):
        return None
    diff = git.out("diff", "--cached", "--stat", cwd=path) + "\n\n" + git.git("diff", "--cached", cwd=path).stdout
    message = message_for(diff[:MAX_DIFF_CHARS])
    git.git(*git.identity_args(worktree.repo), "commit", "--quiet", "--no-verify", "-m", message, cwd=path)
    return git.head(path), message.splitlines()[0]


def checkpoint_start(worktree: ChatWorktree) -> str:
    with _lock(worktree.repo):
        return git.head(worktree.path)


def checkpoint(worktree: ChatWorktree, task_id: str, steps: list[int], parent: str) -> tuple[str, list[str]]:
    """Save a step boundary without changing the chat branch, its index or files."""
    with _lock(worktree.repo):
        return git.checkpoint(cwd=worktree.path, task_id=task_id, steps=steps,
                              parent=parent or git.head(worktree.path), pathspecs=junk_pathspecs(worktree.path))


def changed_since(worktree: ChatWorktree, ref: str) -> list[str]:
    with _lock(worktree.repo):
        return git.changed_since(cwd=worktree.path, ref=ref, pathspecs=junk_pathspecs(worktree.path))


def changed_paths(worktree: ChatWorktree, base: str) -> list[str]:
    """Paths changed since *base*, the author's code only: built bundles and lock files are not counted."""
    with _lock(worktree.repo):
        return git.changed_paths(cwd=worktree.path, base=base,
                                 pathspecs=junk_pathspecs(worktree.path) + GENERATED_PATHSPECS)


def checkpoint_diff(worktree: ChatWorktree, before: str, after: str) -> str:
    with _lock(worktree.repo):
        return git.checkpoint_diff(cwd=worktree.path, before=before or git.head(worktree.path),
                                   after=after, pathspecs=junk_pathspecs(worktree.path),
                                   generated=GENERATED_PATHSPECS, limit=MAX_DIFF_CHARS)


def delete_checkpoints(repo: Path, task_ids: list[str]) -> None:
    with _lock(repo):
        git.delete_checkpoints(cwd=repo, task_ids=task_ids)


def hold_reopen(repo: Path, task_id: str, step: int, sha: str) -> None:
    with _lock(repo):
        git.hold_reopen(cwd=repo, task_id=task_id, step=step, sha=sha)


def release_reopen(repo: Path, task_id: str, step: int) -> None:
    with _lock(repo):
        git.release_reopen(cwd=repo, task_id=task_id, step=step)


def delete_reopens(repo: Path, task_ids: list[str]) -> None:
    with _lock(repo):
        git.delete_reopens(cwd=repo, task_ids=task_ids)


def commits(worktree: ChatWorktree) -> list[tuple[str, str]]:
    """``(short sha, subject)`` of the chat's commits after the baseline, oldest first."""
    text = git.out("log", "--reverse", "--format=%h%x09%s", f"{worktree.baseline}..{worktree.branch}", cwd=worktree.repo)
    return [tuple(line.split("\t", 1)) for line in text.splitlines() if line]  # type: ignore[misc]


def diff(worktree: ChatWorktree, stat: bool = False) -> str:
    """The chat's changes relative to where it started (the baseline), as a patch or a stat."""
    args = ["diff", "--stat"] if stat else ["diff"]
    return git.git(*args, worktree.baseline, worktree.branch, cwd=worktree.repo).stdout


def _cleanup(worktree: ChatWorktree, delete_branch: bool) -> list[str]:
    """Remove the worktree directory (and optionally the branch); return notes about anything left behind."""
    repo = worktree.repo
    notes = []
    git.git("worktree", "remove", "--force", str(worktree.path), cwd=repo, check=False)
    if not remove_tree(worktree.path):
        notes.append(f"The folder {worktree.path} could not be deleted (is a program using it?); "
                     "delete it by hand once it is free.")
    git.git("worktree", "prune", cwd=repo, check=False)
    if delete_branch:
        git.git("branch", "-D", worktree.branch, cwd=repo, check=False)
        git.git("config", "--remove-section", f"branch.{worktree.branch}", cwd=repo, check=False)
    return notes


def discard(worktree: ChatWorktree) -> list[str]:
    """Throw away the chat's branch and worktree; return notes about anything left behind.

    The user's checkout is not touched.
    """
    with _lock(worktree.repo):
        return _cleanup(worktree, delete_branch=True)


def keep(worktree: ChatWorktree, message_for: MessageFor) -> tuple[tuple[str, str] | None, list[str]]:
    """Commit leftovers and remove the worktree directory, keeping the branch for later.

    Returns the leftover commit's ``(sha, subject)`` (or ``None``) and notes about anything left behind.
    """
    with _lock(worktree.repo):
        committed = commit_changes(worktree, message_for) if (worktree.path / ".git").exists() else None
        notes = _cleanup(worktree, delete_branch=False)
    return committed, notes


def local_only(directory: Path) -> list[str]:
    """Files in a worktree that ``keep`` would not carry into the branch and that nothing could rebuild.

    Ignored by the project (a local database, ``.env``) or left out as junk, and not in a dependency,
    cache or build folder. Folders are listed once, with a trailing ``/``.
    """
    listed = git.out("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", cwd=directory)
    found = [p for p in listed.split("\0") if p]
    untracked = git.out("ls-files", "-z", "--others", "--exclude-standard", "--directory", cwd=directory)
    found += [p for p in untracked.split("\0") if p and is_junk(p, directory)]
    return sorted({p for p in found if not rebuildable(p, directory)})


def keep_if_recoverable(worktree: ChatWorktree, message_for: MessageFor, busy: Callable[[], bool],
                        ) -> tuple[str, list[str], tuple[str, str] | None, list[str]]:
    """``keep``, unless something would be lost or the chat is busy, asked again in the repository's lock.

    Returns ``(status, local files, committed, notes)``; *status* is ``kept``, ``local`` (files only this
    folder has, listed), ``busy`` (a task runs in the chat) or ``gone`` (the folder is not there).
    """
    with _lock(worktree.repo):
        if not (worktree.path / ".git").exists():
            return "gone", [], None, []
        if busy():
            return "busy", [], None, []
        local = local_only(worktree.path)
        if local:
            return "local", local, None, []
        committed = commit_changes(worktree, message_for)
        notes = _cleanup(worktree, delete_branch=False)
    return "kept", [], committed, notes


@dataclass
class StrayWorktree:
    """Something worktree-shaped that no chat owns: a folder under ``.la-worktrees/``, or a stale git entry."""

    repo: Path
    path: Path
    kind: str  # "folder" (no chat of that name, or no branch for it) or "stale" (git lists it; the folder is gone)


def strays(repo: Path, chat_known: Callable[[str], bool]) -> list[StrayWorktree]:
    """Folders under ``.la-worktrees/`` that belong to no chat Familiar knows, and git's stale worktree entries.

    A merge that crashed leaves ``_merge-<chat>``; a chat deleted outside Familiar leaves its folder.
    """
    found = []
    owned = {wt.chat_id for wt in pending(repo) if chat_known(wt.chat_id)} if git.has_commits(repo) else set()
    root = repo / WORKTREE_DIR
    if root.is_dir():
        found += [StrayWorktree(repo, path, "folder") for path in sorted(root.iterdir())
                  if path.is_dir() and path.name not in owned]
    path = None
    for line in git.out("worktree", "list", "--porcelain", cwd=repo).splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
        elif line.startswith("prunable") and path is not None and not path.exists():
            found.append(StrayWorktree(repo, path, "stale"))
    return found


def remove_stray(repo: Path, path: Path, chat_known: Callable[[str], bool]) -> bool:
    """Delete one stray folder (checked again in the lock) and prune git's list; return whether it is gone."""
    with _lock(repo):
        stray = next((s for s in strays(repo, chat_known) if os.path.normcase(str(s.path)) == os.path.normcase(str(path))),
                     None)
        if stray is None:
            return False
        if stray.kind == "folder":
            git.git("worktree", "remove", "--force", str(stray.path), cwd=repo, check=False)
            if not remove_tree(stray.path):
                return False
        git.git("worktree", "prune", cwd=repo, check=False)
    return True


def merge(worktree: ChatWorktree, message_for: MessageFor) -> MergeResult:
    """Squash the chat's work onto its base branch as one commit, then remove the chat branch.

    The merge happens where the base branch is checked out (normally the
    user's checkout, whose uncommitted changes are stashed around it and
    restored), or in a temporary worktree when it is not checked out, so the
    user's checkout is never switched to another branch.
    """
    repo = worktree.repo
    with _lock(repo):
        if (worktree.path / ".git").exists():
            commit_changes(worktree, message_for)
        if not commits(worktree):
            notes = _cleanup(worktree, delete_branch=True)
            return MergeResult("nothing", "The chat made no changes; its branch was removed.", notes=notes)
        temporary = None
        try:
            target = git.worktree_checkouts(repo).get(worktree.base)
            if target is None:
                # The base branch is not checked out anywhere: merge in a scratch worktree
                # rather than switching the user's checkout to it.
                temporary = repo / WORKTREE_DIR / f"_merge-{worktree.chat_id}"
                git.git("worktree", "add", "--quiet", str(temporary), worktree.base, cwd=repo)
                target = temporary
            result = _squash_into(worktree, target, message_for, stash=temporary is None)
        except git.GitError as e:
            # Anything git refuses (a base branch the user deleted, a locked index, a hook):
            # say so and keep the branch, instead of letting a traceback reach the user.
            result = MergeResult("failed", f"git refused the merge: {e}. The branch {worktree.branch} is kept.")
        if temporary is not None:
            git.git("worktree", "remove", "--force", str(temporary), cwd=repo, check=False)
            remove_tree(temporary)
            git.git("worktree", "prune", cwd=repo, check=False)
        if result.status == "merged":
            result.notes += _cleanup(worktree, delete_branch=True)
        return result


def _squash_into(worktree: ChatWorktree, target: Path, message_for: MessageFor, stash: bool) -> MergeResult:
    notes: list[str] = []
    stashed = False
    # Only tracked edits are stashed: untracked files (possibly a whole unignored virtualenv) stay
    # put, and if the merge would overwrite one, cherry-pick refuses and we report a conflict.
    if stash and git.has_tracked_changes(target):
        pushed = git.git("stash", "push", "-m", f"familiar: before merging {worktree.branch}",
                         cwd=target, check=False)
        if pushed.returncode != 0:
            return MergeResult("failed", f"Could not stash your uncommitted changes: {pushed.stderr.strip()}")
        stashed = True
    before = git.head(target)
    args = ["cherry-pick", "--no-commit"]
    if worktree.carries_user_changes and before == worktree.start:
        args += ["-X", "theirs"]
    picked = git.git(*args, f"{worktree.baseline}..{worktree.branch}", cwd=target, check=False)
    if picked.returncode != 0:
        git.git("cherry-pick", "--abort", cwd=target, check=False)
        git.git("reset", "--hard", "--quiet", before, cwd=target, check=False)
        result = MergeResult(
            "conflict",
            f"The chat's changes conflict with {worktree.base}. Nothing was merged and the branch "
            f"{worktree.branch} is kept. To resolve by hand: git checkout {worktree.base} && "
            f"git merge --squash {worktree.branch}",
        )
    elif git.succeeds("diff", "--cached", "--quiet", cwd=target):
        git.git("cherry-pick", "--quit", cwd=target, check=False)
        result = MergeResult("nothing", f"{worktree.base} already contains the chat's changes.")
    else:
        staged = git.out("diff", "--cached", "--stat", cwd=target) + "\n\n" + git.git("diff", "--cached", cwd=target).stdout
        committed = git.git(*git.identity_args(worktree.repo), "commit", "--quiet", "-m",
                            message_for(staged[:MAX_DIFF_CHARS]), cwd=target, check=False)
        git.git("cherry-pick", "--quit", cwd=target, check=False)
        if committed.returncode != 0:
            git.git("reset", "--hard", "--quiet", before, cwd=target, check=False)
            detail = (committed.stderr or committed.stdout).strip()
            result = MergeResult("failed", f"The merge commit was rejected (a pre-commit hook?): {detail}. "
                                           f"The branch {worktree.branch} is kept.")
        else:
            sha = git.head(target)
            result = MergeResult("merged", f"Merged {worktree.branch} into {worktree.base} as {sha[:8]}.", sha)
    if stashed and not git.succeeds("stash", "pop", cwd=target):
        notes.append("Your uncommitted changes could not be restored automatically; they are in `git stash` "
                     "(run `git stash pop` after resolving).")
    result.notes = notes
    return result


def repo_status(work_dir: str | Path) -> RepoStatus:
    """Current branch, uncommitted file count, and pending chat branches of the repository at *work_dir*."""
    repo = git.repo_root(Path(work_dir).resolve())
    if repo is None:
        return RepoStatus(None, None, 0, [])
    dirty = len(git.status_entries(repo, untracked="normal"))
    branches, head = git.branches_and_head(repo)  # no branch yet: no commits, so no chat branch either
    summaries = []
    for wt in pending(repo, branches):
        count = git.out("rev-list", "--count", f"{wt.baseline}..{wt.branch}", cwd=repo)
        files = git.out("diff", "--name-only", wt.baseline, wt.branch, cwd=repo).splitlines()
        summaries.append(BranchSummary(wt.chat_id, wt.branch, wt.base, int(count or 0), len(files),
                                       (wt.path / ".git").exists()))
    return RepoStatus(repo, head, dirty, summaries, branches)
