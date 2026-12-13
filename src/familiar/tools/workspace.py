"""The agent's working directory and its read-before-edit bookkeeping."""

import hashlib
import locale
import os
import re
from pathlib import Path

from familiar.procutil import Background
from familiar.tools.base import ToolError

_MSYS_DRIVE = re.compile(r"^/([a-zA-Z])(/.*)?$")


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


def find_venv(directories: list[Path]) -> Path | None:
    """The first ``.venv`` or ``venv`` directory found in *directories*, in order."""
    for directory in directories:
        for name in (".venv", "venv"):
            if (directory / name).is_dir():
                return directory / name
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
                 background: Background | None = None, read_roots: list[Path] | None = None):
        self.root = _resolved(Path(root))
        # Shared with the sub-agents, which get their own Workspace: one task, one set of leftovers.
        self.background = background if background is not None else Background()
        self.venv_roots = [Path(p).resolve() for p in venv_roots or []]
        self.protected_roots = [Path(p).resolve() for p in protected_roots or []]
        self.hidden_env: set[str] = set(hidden_env or ())
        self.read_roots = [_resolved(Path(p)) for p in read_roots or []]
        self._seen: dict[Path, tuple[str, str]] = {}

    def venv(self) -> Path | None:
        """The virtualenv commands should use, if any."""
        return find_venv([self.root, *self.venv_roots])

    def venv_program(self, name: str) -> Path | None:
        """The program *name* in the project's virtualenv, if it is installed there."""
        venv = self.venv()
        if venv is None:
            return None
        return next((p for p in (venv / "Scripts" / f"{name}.exe", venv / "bin" / name) if p.is_file()), None)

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
