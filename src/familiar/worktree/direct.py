"""Working directly in a folder: what a task changed there, and the commits Familiar makes in it.

A chat on its own branch shows the reviewer ``working_diff``. A task that works directly in a
folder -- one that is not a repository, or a repository with isolation off -- has no such diff, so
the review used to be skipped, and a new project started in an empty folder is exactly where it is
needed most. Here a private git directory under ``<home>/snapshots/`` records the folder's files
when the task starts, and the diff against that record is what the task changed.

The folder itself is not touched: no ``.git``, no ``.gitignore``. The project's own ``.gitignore`` is
honoured, and what a project often forgets to ignore (dependency folders, environments, caches) is
left out by the snapshot's own rules, whatever the project ignores or not. So are large files.

A repository Familiar initialized for the user (``init_repository``) is marked in its git config:
there, a task that works directly in the folder ends with a commit of the files it changed, the same
way a task on a chat branch does. In the user's own repositories Familiar commits on their branch only
once the user has chosen "current branch, one commit per task" for that repository (``set_location``,
H30), which writes the same mark; otherwise it never commits there.
"""

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from familiar.config import home_dir
from familiar.fsutil import remove_tree, tree_size
from familiar.worktree import git
from familiar.worktree.lock import file_lock
from familiar.worktree.manager import (
    GENERATED_PATHSPECS,
    JUNK_PATHSPECS,
    MAX_DIFF_CHARS,
    junk_pathspecs,
)

SNAPSHOT_DIR = "snapshots"
LARGE_FILES = "familiar-large-files"  # in the snapshot's git directory: what it leaves out for its size
FOLDER_FILE = "familiar-folder"  # ...and the folder it records (the directory's name is only a hash of it)
# Where each task's review starts, so a compaction keeps it: ``refs/familiar/base/<task id>`` (H28).
BASE_REFS = "refs/familiar/base/"
LOOSE_LIMIT = 2000  # loose objects past which ``take`` compacts the directory (``gc.auto`` is off)
MAX_FILE_BYTES = 1_000_000  # larger files are left out of the snapshot (a reviewer cannot read them anyway)
MAX_FILES = 5000  # a folder with more is not a project the snapshot is for (a home folder, a dataset)
DIRECT_KEY = "familiar.direct-commits"
# Where a new session in the repository works, as the user last chose (H30): "branch" (its own branch and
# worktree), "commit" (the checked-out branch, a commit per task: DIRECT_KEY is what says so) or "folder"
# (the checked-out branch, nothing committed). Only "branch" and "folder" are stored here.
LOCATION_KEY = "familiar.location"
LOCATIONS = ("branch", "commit", "folder")
INIT_MESSAGE = "Initial commit"
DEFAULT_GITIGNORE = """\
# Dependencies and build output
node_modules/
dist/
build/

# Python
.venv/
venv/
__pycache__/
*.pyc

# Scratch files
tmp/
*.log

# Operating system files
.DS_Store
Thumbs.db
"""

MessageFor = Callable[[str], str]


class SnapshotError(Exception):
    """The folder cannot be recorded; the message says why (shown as the reason the task was not reviewed)."""


def _escape(path: str) -> str:
    """*path* as an anchored gitignore pattern that matches only itself."""
    escaped = "".join("\\" + c if c in "*?[\\" else c for c in path)
    if escaped.endswith(" "):
        escaped = escaped[:-1] + "\\ "
    return "/" + escaped


@dataclass
class Snapshot:
    """The files of *work_tree* as a task found them (a git tree in a private git directory)."""

    git_dir: Path
    work_tree: Path
    tree: str
    large: tuple[str, ...] = ()  # left out because of their size
    lost: tuple[str, ...] = ()  # tasks whose review baseline was already gone when ``take`` compacted
    compacted: tuple[int, int] | None = None  # the directory's bytes before and after that compaction

    def _git(self, *args: str, input: str | None = None):
        return git.git(f"--git-dir={self.git_dir}", f"--work-tree={self.work_tree}", *args,
                       cwd=self.work_tree, input=input)

    def _record(self) -> str:
        """Stage the folder as it is now in the snapshot's own index; return the tree."""
        specs = junk_pathspecs(self.work_tree)
        listed = self._git("ls-files", "-z", "--others", "--exclude-standard", "--", ".", *specs).stdout
        new = [p for p in listed.split("\0") if p]
        large = []
        for relative in new:
            try:
                if (self.work_tree / relative).stat().st_size > MAX_FILE_BYTES:
                    large.append(relative)
            except OSError:
                continue  # gone since it was listed
        tracked = self._git("ls-files", "-z").stdout.count("\0")
        if tracked + len(new) - len(large) > MAX_FILES:
            raise SnapshotError(f"the folder has more than {MAX_FILES} files to compare")
        if large:
            self.large = tuple(sorted({*self.large, *large}))
            _write_excludes(self.git_dir, self.work_tree, self.large)
        self._git("add", "-A", "--", ".", *specs)
        return self._git("write-tree").stdout.strip()

    def _now(self) -> str:
        with file_lock(_lock_path(self.git_dir)):
            return self._record()

    def checkpoint(self, task_id: str, steps: list[int], parent: str) -> tuple[str, list[str]]:
        """Save a step in this folder's private git directory, apart from the snapshot's index."""
        with file_lock(_lock_path(self.git_dir)):
            return git.checkpoint(f"--git-dir={self.git_dir}", f"--work-tree={self.work_tree}",
                                  cwd=self.work_tree, task_id=task_id, steps=steps, parent=parent,
                                  pathspecs=junk_pathspecs(self.work_tree))

    def changed_paths(self) -> list[str]:
        """Paths (relative to the folder) the task added, edited or deleted; a rename is both of its paths."""
        out = self._git("diff", "--name-only", "--no-renames", "-z", self.tree, self._now()).stdout
        return [p for p in out.split("\0") if p]

    def checkpoint_diff(self, before: str, after: str) -> str:
        with file_lock(_lock_path(self.git_dir)):
            return git.checkpoint_diff(f"--git-dir={self.git_dir}", f"--work-tree={self.work_tree}",
                                       cwd=self.work_tree, before=before or self.tree, after=after,
                                       pathspecs=junk_pathspecs(self.work_tree), generated=GENERATED_PATHSPECS,
                                       limit=MAX_DIFF_CHARS)

    def diff(self, limit: int = MAX_DIFF_CHARS, base: str = "") -> str:
        """Every changed file (a stat), then the patch of all but generated ones, cut at *limit* characters.

        A new project's whole source is new: the stat says what is there even when the patch is cut.
        *base* is an earlier tree of this snapshot to compare with instead of this task's start (a continued
        task's review covers the task it continues).
        """
        base = base or self.tree
        now = self._now()
        stat = self._git("diff", "--stat=120", base, now).stdout.rstrip()
        if not stat:
            return ""
        patch = self._git("diff", base, now, "--", ".", *GENERATED_PATHSPECS).stdout
        text = stat + "\n\n" + patch
        if self.large:
            text = f"(left out, over {MAX_FILE_BYTES // 1000} KB: {', '.join(self.large[:20])})\n" + text
        return text[:limit] + ("\n[... diff truncated; read the files themselves]" if len(text) > limit else "")


def _lock_path(git_dir: Path) -> Path:
    return git_dir.parent / f"{git_dir.name}.lock"


def _write_excludes(git_dir: Path, work_tree: Path, large: tuple[str, ...]) -> None:
    rules = ["# Written by Familiar: what its snapshot of this folder leaves out."]
    try:  # the snapshot's own folder, when the work tree contains it (Familiar's checkout, say)
        rules.append(_escape(git_dir.resolve().relative_to(work_tree).as_posix()) + "/")
    except ValueError:
        pass
    rules += [_escape(path) for path in large]
    (git_dir / LARGE_FILES).write_text("".join(p + "\0" for p in large), encoding="utf-8")
    exclude = git_dir / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("\n".join(rules) + "\n", encoding="utf-8")


def snapshot_dir(work_tree: Path) -> Path:
    """The private git directory that records *work_tree* (one per folder, shared by its chats)."""
    key = hashlib.sha256(os.path.normcase(str(work_tree)).encode("utf-8")).hexdigest()[:16]
    return home_dir() / SNAPSHOT_DIR / key


def changed_since(work_tree: Path, ref: str) -> list[str]:
    git_dir = snapshot_dir(work_tree)
    if not git_dir.is_dir():
        return []
    with file_lock(_lock_path(git_dir)):
        return git.changed_since(f"--git-dir={git_dir}", f"--work-tree={work_tree}", cwd=work_tree,
                                 ref=ref, pathspecs=JUNK_PATHSPECS)


def changed_paths(work_tree: Path, base: str) -> list[str]:
    """Paths changed since *base*, the author's code only: built bundles and lock files are not counted."""
    git_dir = snapshot_dir(work_tree)
    with file_lock(_lock_path(git_dir)):
        return git.changed_paths(f"--git-dir={git_dir}", f"--work-tree={work_tree}", cwd=work_tree,
                                 base=base, pathspecs=JUNK_PATHSPECS + GENERATED_PATHSPECS)


def blob(work_tree: Path, rev: str, path: str, limit: int) -> tuple[bytes, bool] | None:
    git_dir = snapshot_dir(work_tree)
    with file_lock(_lock_path(git_dir)):
        return git.blob(f"--git-dir={git_dir}", f"--work-tree={work_tree}",
                        rev=rev, path=path, cwd=work_tree, limit=limit)


def delete_checkpoints(work_tree: Path, task_ids: list[str]) -> None:
    git_dir = snapshot_dir(work_tree)
    if git_dir.is_dir():
        with file_lock(_lock_path(git_dir)):
            git.delete_checkpoints(f"--git-dir={git_dir}", cwd=git_dir, task_ids=task_ids)


def hold_reopen(work_tree: Path, task_id: str, step: int, sha: str) -> None:
    git_dir = snapshot_dir(work_tree)
    with file_lock(_lock_path(git_dir)):
        git.hold_reopen(f"--git-dir={git_dir}", cwd=git_dir, task_id=task_id, step=step, sha=sha)


def release_reopen(work_tree: Path, task_id: str, step: int) -> None:
    git_dir = snapshot_dir(work_tree)
    with file_lock(_lock_path(git_dir)):
        git.release_reopen(f"--git-dir={git_dir}", cwd=git_dir, task_id=task_id, step=step)


def delete_reopens(work_tree: Path, task_ids: list[str]) -> None:
    git_dir = snapshot_dir(work_tree)
    if git_dir.is_dir():
        with file_lock(_lock_path(git_dir)):
            git.delete_reopens(f"--git-dir={git_dir}", cwd=git_dir, task_ids=task_ids)


Keep = Callable[[], "dict[str, str] | None"]


def take(work_tree: str | Path, keep: Keep | None = None, loose_limit: int = LOOSE_LIMIT) -> Snapshot:
    """Record the files of *work_tree* now. Raises ``SnapshotError`` when it cannot.

    With *keep*, a directory past *loose_limit* loose objects is compacted first, in this folder's lock:
    *keep* says which tasks' review baselines must survive (``{task id: tree}``), or ``None`` when a task
    is running in the folder, which leaves the directory as it is.
    """
    work_tree = Path(work_tree).resolve()
    git_dir = snapshot_dir(work_tree)
    try:
        with file_lock(_lock_path(git_dir)):
            if not (git_dir / "HEAD").exists():
                git_dir.mkdir(parents=True, exist_ok=True)
                git.git(f"--git-dir={git_dir}", "init", "--quiet", cwd=git_dir)
                for key, value in (("core.bare", "false"), ("core.autocrlf", "false"), ("core.safecrlf", "false"),
                                   ("core.longpaths", "true"), ("gc.auto", "0")):
                    git.git(f"--git-dir={git_dir}", "config", key, value, cwd=git_dir)
            if recorded_folder(git_dir) != str(work_tree):
                (git_dir / FOLDER_FILE).write_text(str(work_tree), encoding="utf-8")
            lost, compacted = (), None
            if keep is not None and loose_objects(git_dir) > loose_limit:
                bases = keep()
                if bases is not None:
                    before = tree_size(git_dir)
                    lost = tuple(_hold_bases(git_dir, bases))
                    git.git(f"--git-dir={git_dir}", "gc", "--prune=now", "--quiet", cwd=git_dir)
                    compacted = (before, tree_size(git_dir))
            snapshot = Snapshot(git_dir, work_tree, "", _large_files(git_dir), lost, compacted)
            _write_excludes(git_dir, work_tree, snapshot.large)
            snapshot.tree = snapshot._record()
            return snapshot
    except git.GitError as e:
        raise SnapshotError(f"git could not record the folder ({e})") from e
    except (OSError, TimeoutError) as e:
        raise SnapshotError(str(e)) from e


def recorded_folder(git_dir: Path) -> str:
    """The folder a snapshot directory records, as ``take`` wrote it; ``""`` for one from before it did."""
    try:
        return (git_dir / FOLDER_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def loose_objects(git_dir: Path) -> int:
    counts = git.out(f"--git-dir={git_dir}", "count-objects", "-v", cwd=git_dir)
    return next((int(line.split(":")[1]) for line in counts.splitlines() if line.startswith("count:")), 0)


def _exists(git_dir: Path, sha: str) -> bool:
    return bool(sha) and git.succeeds(f"--git-dir={git_dir}", "cat-file", "-e", sha, cwd=git_dir)


def _base_refs(git_dir: Path) -> list[str]:
    return git.out(f"--git-dir={git_dir}", "for-each-ref", "--format=%(refname)", BASE_REFS,
                   cwd=git_dir).splitlines()


def _hold_bases(git_dir: Path, bases: dict[str, str]) -> list[str]:
    """Point a base ref at each nonempty tree in *bases* and drop the others; return the tasks whose tree is gone.

    Keep reopen refs for every task in *bases*, even when its tree is empty or gone.
    """
    lost = []
    for task_id, tree in bases.items():
        if not tree:
            continue
        if _exists(git_dir, tree):
            git.git(f"--git-dir={git_dir}", "update-ref", BASE_REFS + task_id, tree, cwd=git_dir)
        else:
            lost.append(task_id)
    for ref in _base_refs(git_dir):
        task_id = ref[len(BASE_REFS):]
        if not bases.get(task_id) or task_id in lost:
            git.git(f"--git-dir={git_dir}", "update-ref", "-d", ref, cwd=git_dir)
    refs = git.out(f"--git-dir={git_dir}", "for-each-ref", "--format=%(refname)", git.REOPEN_REFS, cwd=git_dir)
    for ref in refs.splitlines():
        task_id = ref[len(git.REOPEN_REFS):].split("/", 1)[0]
        if task_id not in bases:
            git.git(f"--git-dir={git_dir}", "update-ref", "-d", ref, cwd=git_dir)
    return lost


def has_tree(work_tree: Path, tree: str) -> bool:
    """Whether the folder's snapshot directory still holds *tree* (an earlier task's review baseline)."""
    git_dir = snapshot_dir(Path(work_tree).resolve())
    if not git_dir.is_dir():
        return False
    with file_lock(_lock_path(git_dir)):
        return _exists(git_dir, tree)


def hold_base(work_tree: Path, task_id: str, tree: str) -> bool:
    """Keep *tree*, where task *task_id*'s review starts, through compactions; ``False`` when it is gone."""
    git_dir = snapshot_dir(Path(work_tree).resolve())
    with file_lock(_lock_path(git_dir)):
        if not _exists(git_dir, tree):
            return False
        git.git(f"--git-dir={git_dir}", "update-ref", BASE_REFS + task_id, tree, cwd=git_dir)
        return True


def release_bases(work_tree: Path, task_ids: list[str]) -> None:
    """Let a compaction drop these tasks' baselines: they ended, or a Continue holds the baseline now."""
    git_dir = snapshot_dir(Path(work_tree).resolve())
    if not git_dir.is_dir() or not task_ids:
        return
    with file_lock(_lock_path(git_dir)):
        held = set(_base_refs(git_dir))
        for task_id in task_ids:
            if BASE_REFS + task_id in held:
                git.git(f"--git-dir={git_dir}", "update-ref", "-d", BASE_REFS + task_id, cwd=git_dir)


def remove_snapshot(git_dir: Path, still_wanted: Callable[[], bool]) -> bool:
    """Delete a snapshot directory unless *still_wanted* says otherwise, asked in its lock; return whether it went.

    The lock file beside it goes too when nothing else has it open.
    """
    lock = _lock_path(git_dir)
    with file_lock(lock):
        if still_wanted():
            return False
        gone = remove_tree(git_dir)
    try:
        lock.unlink()
    except OSError:
        pass  # another process has it open; it is a few bytes
    return gone


def _large_files(git_dir: Path) -> tuple[str, ...]:
    """The large files an earlier snapshot of the folder left out (kept out, so they never become changes)."""
    try:
        return tuple(p for p in (git_dir / LARGE_FILES).read_text(encoding="utf-8").split("\0") if p)
    except OSError:
        return ()


# ----- repositories Familiar initialized ----------------------------------------------------------


def commits_directly(directory: str | Path) -> bool:
    """Whether a task working directly in *directory*'s repository commits its changes there.

    True in a repository Familiar initialized, or one whose user chose a commit per task (``set_location``).
    Read once when a task starts: changing it later does not change a task that is running.
    """
    directory = Path(directory)
    result = git.git("config", "--bool", "--get", DIRECT_KEY, cwd=directory, check=False)
    return result.returncode == 0 and result.stdout.strip() == "true"


def location(directory: str | Path, direct: bool | None = None) -> str:
    """Where a new session in *directory*'s repository works by default: one of ``LOCATIONS``.

    "commit" whenever tasks there commit directly; otherwise what the user last chose, "branch" if nothing.
    *direct*: ``commits_directly(directory)``, when the caller has read it already.
    """
    if commits_directly(directory) if direct is None else direct:
        return "commit"
    stored = git.git("config", "--get", LOCATION_KEY, cwd=Path(directory), check=False).stdout.strip()
    return stored if stored in ("branch", "folder") else "branch"


def set_location(directory: str | Path, where: str) -> None:
    """Remember *where* new sessions in *directory*'s repository work (H30).

    "commit" marks the repository so that tasks working directly in it commit (the mark Initialize Git
    writes); the other two take the mark away. Chats keep where they started (``ChatSession._place``).
    """
    if where not in LOCATIONS:
        raise ValueError(f"unknown location {where!r}; expected one of {', '.join(LOCATIONS)}")
    directory = Path(directory)
    if where == "commit":
        git.git("config", DIRECT_KEY, "true", cwd=directory)
        git.git("config", "--unset-all", LOCATION_KEY, cwd=directory, check=False)
    else:
        git.git("config", "--unset-all", DIRECT_KEY, cwd=directory, check=False)
        git.git("config", LOCATION_KEY, where, cwd=directory)


def init_repository(directory: str | Path, gitignore: str | None = DEFAULT_GITIGNORE) -> str:
    """Make *directory* a repository whose tasks Familiar commits directly; return the first commit.

    *gitignore* is written only when the folder has no ``.gitignore`` of its own. Junk is never
    committed (``JUNK_PATHSPECS``), even when the ignore rules let it through.
    """
    directory = Path(directory).resolve()
    if not directory.is_dir():
        raise ValueError(f"{directory} is not a directory")
    if git.repo_root(directory) is not None:
        raise ValueError(f"{directory} is already in a git repository")
    ignore = directory / ".gitignore"
    git.git("init", "--quiet", cwd=directory)
    if gitignore and gitignore.strip() and not ignore.exists():
        ignore.write_text(gitignore if gitignore.endswith("\n") else gitignore + "\n", encoding="utf-8")
    git.git("config", DIRECT_KEY, "true", cwd=directory)
    git.git("add", "-A", "--", ".", *junk_pathspecs(directory), cwd=directory)
    git.git(*git.identity_args(directory), "commit", "--quiet", "--no-verify", "--allow-empty", "-m", INIT_MESSAGE,
            cwd=directory)
    return git.head(directory)


def commit_direct(directory: Path, paths: list[str], message_for: MessageFor, diff: str) -> tuple[str, str] | None:
    """Commit *paths* (relative to *directory*) on the checked-out branch; return ``(sha, subject)``.

    Only these paths: whatever else the user has staged stays staged and out of the commit. ``None``
    when none of them differs from ``HEAD``.
    """
    def spec(items: list[str]) -> str:
        return "".join(p + "\0" for p in items)

    if not paths:
        return None
    tracked = set(git.git("ls-files", "-z", cwd=directory).stdout.split("\0"))
    present = [p for p in paths if p in tracked or (directory / p).exists()]
    if not present:
        return None
    # Naming an ignored file to ``git add`` is an error; the snapshot may not know the repository's own ignore rules.
    ignored = set(git.git("check-ignore", "-z", "--stdin", cwd=directory, check=False,
                          input=spec(present)).stdout.split("\0"))
    present = [p for p in present if p not in ignored]
    if not present:
        return None
    git.git("add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul", cwd=directory, input=spec(present))
    staged = set(git.git("diff", "--cached", "--name-only", "--relative", "-z", "HEAD", cwd=directory).stdout
                 .split("\0"))
    if not set(present) & staged:
        return None
    message = message_for(diff)
    git.git(*git.identity_args(directory), "commit", "--quiet", "--no-verify", "-m", message,
            "--pathspec-from-file=-", "--pathspec-file-nul", cwd=directory, input=spec(present))
    return git.head(directory), message.splitlines()[0]
