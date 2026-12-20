"""The agent's working directory and its read-before-edit bookkeeping."""

import hashlib
import locale
import os
import re
import sys
from pathlib import Path

from familiar.config import env as config_env
from familiar.procutil import Background
from familiar.tools.base import ToolError

_MSYS_DRIVE = re.compile(r"^/([a-zA-Z])(/.*)?$")
VENV_ENV = "FAMILIAR_VENV"
_SKIP_VENV_SCAN = frozenset({".git", ".hg", ".svn", "node_modules", "__pycache__", ".la-worktrees", ".la-attachments", "tmp"})


def _resolved(path: Path) -> Path:
    """Resolve links with one spelling for Windows' ordinary and extended-length paths."""
    text = str(path.resolve())
    if os.name == "nt":
        if text.startswith("\\\\?\\UNC\\"):
            text = "\\\\" + text[8:]
        elif text.startswith("\\\\?\\"):
            text = text[4:]
    return Path(text)


def is_binary(data: bytes) -> bool:
    """Heuristic: a NUL byte in the first 8 KiB means binary."""
    return b"\x00" in data[:8192]


def decode(data: bytes) -> tuple[str, str]:
    """Decode file bytes, returning ``(text, encoding)``.

    Tries UTF-8 (with or without BOM), then the system code page (e.g. GBK on
    Chinese Windows), then Latin-1, which never fails.
    """
    for encoding in ("utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8",
                     locale.getpreferredencoding(False)):
        try:
            return data.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("latin-1"), "latin-1"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_conda_env(path: Path) -> bool:
    """Whether *path* is an in-project conda prefix environment (contains ``conda-meta/``)."""
    try:
        return path.is_dir() and (path / "conda-meta").is_dir()
    except OSError:
        return False


def is_venv_dir(path: Path) -> bool:
    """Whether *path* is a local Python environment directory (``pyvenv.cfg`` or ``conda-meta/``)."""
    try:
        return path.is_dir() and ((path / "pyvenv.cfg").is_file() or (path / "conda-meta").is_dir())
    except OSError:
        return False


def venv_bin_dirs(venv: Path, *, platform: str | None = None) -> list[Path]:
    """Executable/DLL directories to prepend to PATH for *venv*, in order.

    Windows conda prefix environments place ``python.exe`` at the environment root, shared DLLs in
    ``Library/bin``, and entry-point scripts (``pip``, ``pytest``) in ``Scripts``. Standard virtualenvs
    use ``Scripts`` on Windows and ``bin`` on POSIX; POSIX conda environments use ``bin`` as well.
    """
    win = (sys.platform == "win32") if platform is None else (platform == "win32")
    if is_conda_env(venv) and win:
        return [venv, venv / "Library" / "bin", venv / "Scripts"]
    return [venv / ("Scripts" if win else "bin")]


def venv_program_in(venv: Path, name: str, *, platform: str | None = None) -> Path | None:
    """Locate *name* inside *venv*, accounting for Windows conda root python and Scripts/bin layouts."""
    win = (sys.platform == "win32") if platform is None else (platform == "win32")
    conda = is_conda_env(venv)
    if win:
        candidates = (
            [venv / f"{name}.exe", venv / "Scripts" / f"{name}.exe", venv / "Scripts" / name, venv / "bin" / name]
            if conda else [venv / "Scripts" / f"{name}.exe", venv / "Scripts" / name, venv / "bin" / name]
        )
    else:
        candidates = (
            [venv / "bin" / name, venv / f"{name}.exe", venv / "Scripts" / f"{name}.exe"]
            if conda else [venv / "bin" / name, venv / "Scripts" / f"{name}.exe"]
        )
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def is_usable_venv(path: Path, *, platform: str | None = None) -> bool:
    """Whether *path* is a Python environment directory with a usable Python interpreter."""
    if not is_venv_dir(path):
        return False
    return (venv_program_in(path, "python", platform=platform) is not None
            or venv_program_in(path, "python3", platform=platform) is not None)


def _custom_venvs(directory: Path, *, platform: str | None = None) -> list[Path]:
    """Immediate subdirectories of *directory* that are usable Python environments, sorted by name."""
    found: list[Path] = []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return found
    for entry in entries:
        if entry.name in _SKIP_VENV_SCAN:
            continue
        child = Path(entry.path)
        try:
            if not entry.is_dir(follow_symlinks=True):
                continue
        except OSError:
            continue
        if is_usable_venv(child, platform=platform):
            found.append(child)
    found.sort(key=lambda p: p.name.lower())
    return found


def _resolve_venv_override(override: str, directories: list[Path], *, platform: str | None = None) -> Path | None:
    """Resolve ``FAMILIAR_VENV`` against *directories* (relative name/path) or as an explicit path."""
    raw = override.strip().strip('"').strip("'")
    if not raw:
        return None
    candidate = Path(os.path.expanduser(raw))
    if candidate.is_absolute():
        resolved = _resolved(candidate)
        if resolved.is_dir() and (is_venv_dir(resolved) or resolved.name in (".venv", "venv")):
            return resolved
        return None
    for directory in directories:
        target = _resolved(directory / candidate)
        if target.is_dir() and (is_venv_dir(target) or target.name in (".venv", "venv") or is_usable_venv(target, platform=platform)):
            return target
    return None


def list_venvs(directories: list[Path], *, platform: str | None = None) -> list[Path]:
    """All usable top-level Python environments across *directories*, deduplicated and in search order."""
    seen: set[Path] = set()
    found: list[Path] = []
    for directory in directories:
        for child in _custom_venvs(directory, platform=platform):
            key = _resolved(child)
            if key not in seen:
                seen.add(key)
                found.append(child)
    return found


def find_venv(directories: list[Path], *, override: str | None = None, platform: str | None = None) -> Path | None:
    """Select the project Python environment across *directories*, in priority order.

    Priority: ``FAMILIAR_VENV`` override > conventional ``.venv`` / ``venv`` > a single custom-named
    environment (``pyvenv.cfg`` or ``conda-meta/`` with a Python interpreter) in that directory. When a
    directory holds multiple custom-named environments and no conventional or explicit choice applies,
    returns ``None`` rather than guessing.
    """
    chosen = config_env(VENV_ENV) if override is None else override
    if chosen.strip():
        explicit = _resolve_venv_override(chosen, directories, platform=platform)
        if explicit is not None:
            return explicit
    for directory in directories:
        for name in (".venv", "venv"):
            if (directory / name).is_dir():
                return directory / name
        custom = _custom_venvs(directory, platform=platform)
        if len(custom) == 1:
            return custom[0]
        if len(custom) > 1:
            return None
    return None


class Workspace:
    """Resolves paths against the working directory and tracks what the agent has read.

    Args:
        root: The directory the agent works in (a git worktree in isolated mode).
        venv_roots: Further directories searched for the project's virtualenv
            after *root*; a worktree has no ``.venv`` of its own, so the main
            checkout's is used.
        protected_roots: Directories that commands must not name, other than
            inside *root* (the main checkout, when working in a worktree under it).
        hidden_env: Environment variables to remove before running a command.
            The agent runs arbitrary commands, so the model API keys it is being
            served with must not be readable from inside them (``Agent`` fills
            this in from the registry).
        background: Where commands' background processes are collected, so the
            task can stop them when it ends; a fresh one by default.
        read_roots: Explicit outside read exceptions (loaded skills and the selected
            project virtualenv), never additional write roots.
    """

    def __init__(self, root: str | Path, venv_roots: list[Path] | None = None,
                 protected_roots: list[Path] | None = None, hidden_env: set[str] | None = None,
                 background: Background | None = None, read_roots: list[Path] | None = None,
                 *, _pinned_venv: Path | None = None, _venv_locked: bool | None = None,
                 _initial_venvs: tuple[Path, ...] | None = None):
        self.root = _resolved(Path(root))
        # Shared with the sub-agents, which get their own Workspace: one task, one set of leftovers.
        self.background = background if background is not None else Background()
        self.venv_roots = [Path(p).resolve() for p in venv_roots or []]
        self.protected_roots = [Path(p).resolve() for p in protected_roots or []]
        self.hidden_env: set[str] = set(hidden_env or ())
        self.read_roots = [_resolved(Path(p)) for p in read_roots or []]
        self._seen: dict[Path, tuple[str, str]] = {}
        search_dirs = [self.root, *self.venv_roots]
        if _venv_locked is not None:
            self._pinned_venv: Path | None = _pinned_venv
            self._venv_locked = _venv_locked
            self._initial_venvs: tuple[Path, ...] = _initial_venvs or ()
        else:
            initial = find_venv(search_dirs)
            candidates = tuple(list_venvs(search_dirs))
            self._initial_venvs = candidates
            if initial is not None:
                self._pinned_venv = initial
                self._venv_locked = True
            elif len(candidates) > 1:
                # Multiple existing environments: pin to None so creating `.venv` later cannot silently win.
                self._pinned_venv = None
                self._venv_locked = True
            else:
                self._pinned_venv = None
                self._venv_locked = False

    def venv(self) -> Path | None:
        """The Python environment commands should use, pinned once found at or after task start."""
        if self._venv_locked:
            if self._pinned_venv is not None and self._pinned_venv.is_dir():
                return self._pinned_venv
            return None
        found = find_venv([self.root, *self.venv_roots])
        if found is not None:
            self._pinned_venv = found
            self._venv_locked = True
            return found
        return None

    def venv_candidates(self) -> tuple[Path, ...]:
        """Known environments for prompts and guards: the pinned one, or multiple ambiguous ones."""
        active = self.venv()
        if active is not None:
            return (active,)
        return self._initial_venvs

    def has_existing_venv(self) -> bool:
        """Whether the workspace already has an active or ambiguous Python environment."""
        return self.venv() is not None or len(self._initial_venvs) > 1

    def venv_bin_dirs(self, *, platform: str | None = None) -> list[Path]:
        """PATH directories for the active project environment, if any."""
        venv = self.venv()
        return venv_bin_dirs(venv, platform=platform) if venv is not None else []

    def venv_program(self, name: str, *, platform: str | None = None) -> Path | None:
        """The program *name* in the project's virtualenv/conda environment, if it is installed there."""
        venv = self.venv()
        if venv is None:
            return None
        return venv_program_in(venv, name, platform=platform)

    def resolve(self, path: str) -> Path:
        """Turn a model-supplied path (relative, absolute, ``~`` or ``/c/...``) into an absolute path."""
        text = path.strip().strip('"').strip("'")
        match = _MSYS_DRIVE.match(text) if os.name == "nt" else None
        if match:
            text = f"{match.group(1)}:{match.group(2) or '/'}"
        candidate = Path(os.path.expanduser(text))
        if not candidate.is_absolute():
            candidate = self.root / candidate
        return _resolved(candidate)

    def contains(self, path: Path) -> bool:
        return self._inside(_resolved(path))

    def _inside(self, resolved: Path) -> bool:
        return resolved == self.root or self.root in resolved.parents

    def can_read(self, path: Path) -> bool:
        path = _resolved(path)  # once: on Windows each resolve asks the file system for the final path
        return self._inside(path) or any(path.is_relative_to(root) for root in self.read_roots)

    def readable(self, path: str) -> Path:
        """Check model-selected reads before probing the filesystem, including links."""
        resolved = self.resolve(path)
        if not self.can_read(resolved):
            raise ToolError(f"{resolved} is outside the working directory {self.root}; reading it is denied. "
                            "Ask the user to attach the file or open its folder as the project; do not bypass "
                            "this boundary with Bash.")
        return resolved

    def writable(self, path: str, dirs: tuple[str, ...] = ()) -> Path:
        """All model-selected outputs share this boundary; read exceptions never grant writes."""
        resolved = self.resolve(path)
        if not self.contains(resolved):
            raise ToolError(f"{resolved} is outside the working directory {self.root}; only files inside it "
                            "may be changed. Choose a relative output path here; do not bypass this with Bash.")
        if dirs:
            parts = resolved.relative_to(self.root).parts
            if len(parts) < 2 or parts[0] not in dirs:
                allowed = " and ".join(f"{d}/" for d in dirs)
                raise ToolError(f"{self.display(resolved)} is not under {allowed}: this agent only writes its "
                                "notes and reports there, and never changes the documents or anything else.")
        return resolved

    def display(self, path: Path) -> str:
        """Path relative to the root with forward slashes, or absolute if outside."""
        if self.contains(path):
            return path.relative_to(self.root).as_posix() or "."
        return str(path)

    def forget_reads(self) -> None:
        """Start a new session: the model no longer remembers what it read."""
        self._seen.clear()

    def record(self, path: Path, data: bytes, encoding: str) -> None:
        """Remember the content the agent has seen (after a Read, Write or Edit)."""
        self._seen[path] = (_digest(data), encoding)

    def encoding_of(self, path: Path) -> str:
        return self._seen.get(path, ("", "utf-8"))[1]

    def staleness(self, path: Path) -> str | None:
        """Return why *path* may not be modified yet, or ``None`` if it is safe."""
        seen = self._seen.get(path)
        if seen is None:
            return "You must Read it before modifying it."
        if _digest(path.read_bytes()) != seen[0]:
            return "It changed on disk since you last read it; Read it again first."
        return None
