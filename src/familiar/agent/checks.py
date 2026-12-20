"""The checks a task ran, with their real outcome: what finish and the reviewer are held to.

A model's own verdict on its checks is where a run goes wrong. Measured: a 27B model's verification
script failed (0 of 3 aimed clicks hit the right tree), the model turned the failing assertion into a
printed note, ran it again to "ALL PASSED", and finished with every requirement done. Its command was
``node tmp/verify.js 2>&1 | tail -30; echo "exit: ${PIPESTATUS[0]}"``, so the tool's own exit code was
the echo's 0 even while the script failed.

So the agent keeps a log of the commands that check something -- RunTests, test runners, builds, type
checkers, and scripts run with an interpreter -- keyed by the check itself (``cd web && node verify.js``,
without the pipes and echoes around it), with the outcome of its latest run:

* a ``[exit code N]`` the tool reported, or the ``exit: N`` the command itself printed when it echoes
  ``$?`` or ``PIPESTATUS`` (the tool's code is then the echo's); a check piped into ``tail`` without
  either has no known outcome -- measured: ``node --test test/ 2>&1 | tail -n 20`` failed while the tool
  said exit code 0 -- and the model is told to run it on its own;
* finish(success=true) is refused once while a check's latest run failed (``unresolved``), and the
  result names the checks still failing however the task ends;
* the reviewer is given the checks, run again by the program (``rerun``), not the author's word on them;
* a result is evidence about the files as they were: the log counts the task's file writes, and a check
  that ran before the latest one is *stale*. finish(success=true) has the program run the stale ones again
  (``refresh``), so "changed it and did not test again" costs the model no step and cannot pass as tested;
* ``verdict`` is what the program can vouch for when the task ends: ``verified``, ``unverified`` or
  ``failing``. The model's own ``success`` is kept beside it, never replaced by it (invariant 67).

* a project that configures a linter or type checker is held to it: ``lint_for`` names the command for the
  code a task changed (from the configuration files, and only the tools that are installed), and
  ``linted`` says whether one ran after the latest change to code (the lint gate, docs/harness-plan.md H6).

Which commands count is a heuristic over the command's words (and, for a script in ``./tmp``, over its text:
``web_probe``); it never runs anything to decide.
"""

import json
import os
import re
import shlex
import shutil
import socket
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

from familiar.agent.baseline import Baseline, Unavailable
from familiar.config import env
from familiar.tools.base import ToolError
from familiar.tools.browser import PAGE_CHECK, step_kind
from familiar.tools.shell import (
    egress_reason,
    guard_command,
    run_command,
    truncate_middle,
)
from familiar.tools.shell_syntax import (
    Word,
    check_strength,
    command_name,
    shell_commands,
    shell_words,
)
from familiar.tools.testing import TEST_COMMAND_ENV, detect_test_command
from familiar.tools.workspace import Workspace, is_venv_dir

INTERPRETERS = {"python", "python3", "py", "node", "deno", "bun", "tsx", "ts-node"}
SCRIPT_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".mts")
RUNNERS = {"pytest", "vitest", "jest", "mocha", "tsc", "eslint", "ruff", "mypy", "pyright", "playwright", "unittest"}
PACKAGE_MANAGERS = {"npm", "pnpm", "yarn", "bun"}
QUIET_FLAGS = {"--silent", "-s", "--quiet", "-q", "--no-color"}
# `smoke`: measured on a palace run (H49), `npm run smoke 2>&1 | tail -20` was no check, so neither the stall rule
# nor the rerun of a hidden outcome saw it fail 16 times; the model read tail's exit code 0 every time.
PACKAGE_SCRIPTS = re.compile(r"^(test|build|lint|check|typecheck|type-check|verify|e2e|smoke)([:-].*)?$")
TOOLCHAINS = {"cargo": {"test", "build", "check", "clippy"}, "go": {"test", "build", "vet"},
              "make": {"test", "check"}, "dotnet": {"test", "build"}}
ECHOED_STATUS = re.compile(r"\$\{?(PIPESTATUS|\?)")
PRINTED_EXIT = re.compile(r"\bexit(?:[ _]?code|[ _]?status)?\s*[:=]\s*(-?\d+)", re.IGNORECASE)
TOOL_EXIT = re.compile(r"\[(?:tests \w+(?: \w+)? · )?exit code (-?\d+)\]")
CHECKS_ENV = "FAMILIAR_CHECKS"
LINTERS = {"ruff", "mypy", "pyright", "eslint", "tsc", "flake8", "pylint", "biome"}
LINT_SCRIPTS = ("lint", "typecheck", "type-check", "check")
PYTHON_CODE = (".py", ".pyi")
WEB_CODE = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".tsx", ".vue", ".svelte")
CODE_SUFFIXES = (*PYTHON_CODE, *WEB_CODE, ".rs", ".go", ".java", ".kt", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs",
                 ".rb", ".php", ".swift")
NOT_FOUND = 127  # the shell's exit code for a command that does not exist: nothing was checked
MISSING = "the command does not exist here"  # why run_now did not run a check (H25)
MAX_RERUNS = 5
MAX_FAILED_RERUNS = 10  # at finish, of the shell checks whose latest run failed, before the MAX_RERUNS others
RERUN_TIMEOUT = 180  # seconds per check when the program runs it again for the reviewer
RERUN_OUTPUT_CHARS = 2500
REFRESH_SECONDS = 300  # all of finish's reruns together; what does not fit stays stale
REFUSAL_OUTPUT_CHARS = 1500  # of each failed rerun, in the refusal the model reads
VERIFIED, UNVERIFIED, FAILING, NOT_APPLICABLE = "verified", "unverified", "failing", "n/a"
PAGE_EXPRESSION_CHARS = 80  # of each expression in a page check's name
PAGE_PASSED, PAGE_FAILED = (PAGE_CHECK.format(outcome=said) for said in ("PASSED", "FAILED"))
# What the model is told of a command that stopped before it tested anything (``did_not_run``).
NOT_RUN_NOTE = ("\n[note: `{check}` ran no test: {reason}. It is not logged as a check, passing or failing: "
                "correct the command and run it again.]")
# Options that change how a runner reports, not what it tests: two runs that differ only in them are one check
# (``subject``). With the values they take, when the value is a separate word.
REPORTING_FLAGS = {"-v", "-vv", "-vvv", "-q", "-qq", "-s", "-x", "-b", "--verbose", "--quiet", "--exitfirst",
                   "--failfast", "--buffer", "--no-header", "--noinput", "--no-input", "--color", "--tb",
                   "--verbosity", "--parallel", "-n", "--durations", "--timing", "-ra", "-rA", "-rf", "-rfE",
                   "--no-cov", "--capture", "--showlocals", "-p"}
FLAG_VALUES = {"-p": r"no:\w+",  # pytest without one of its plugins (`-p no:cacheprovider`)
               "-v": r"\d+", "--verbosity": r"\d+", "--parallel": r"\d+|auto", "-n": r"\d+|auto|logical",
               "--tb": r"auto|long|short|line|native|no", "--durations": r"\d+", "--color": r"yes|no|auto",
               "--capture": r"no|fd|sys|tee-sys"}
# The tests a run reports as failing: unittest and Django (``FAIL: test_x (app.tests.T)``), pytest's short
# summary (``FAILED tests/a.py::test_x - ...``, ``ERROR tests/a.py``), go and cargo.
FAILED_TEST = re.compile(r"^(?:FAIL|ERROR): (\S+ \([\w.]+\))|^(?:FAILED|ERROR) ([^\s(]\S*)|^--- FAIL: (\S+)"
                         r"|^test (\S+) \.\.\. FAILED|^_{3,} (\S+\.py:\w+) _{3,}$", re.MULTILINE)
# Where a failure's report starts: pytest's ``____ test_x[1] ____`` (sympy's ``____ file.py:test_x ____``) and
# unittest's ``FAIL: test_x (app.tests.T)`` under a line of ``=``; it ends at the next one, or at a line of ``=``.
FAILURE_HEADER = re.compile(r"^_{3,} (.+?) _{3,}$|^(?:FAIL|ERROR): (\S+ \([\w.]+\))$", re.MULTILINE)
# The lines of a report that say why it failed: pytest's ``E   ...``, an exception line, an internal error.
REASON_LINE = re.compile(r"^E\s+(.+)$|^\s*((?:[\w.]+\.)?\w*(?:Error|Exception|Exit|Failure|Failed|Warning)\b(?::.*)?)$"
                         r"|^(INTERNALERROR>.*\b\w*(?:Error|Exception)\b.*)$", re.MULTILINE)
FAILED_LABEL = re.compile(r"^(?:ERROR|FAIL): (\S+) \(unittest\.loader\._FailedTest", re.MULTILINE)
TESTS_RAN = re.compile(r"^Ran (\d+) tests?\b|\b(\d+) (?:passed|failed)\b", re.MULTILINE)
# Folders whose files the program's reruns may change freely: installed packages, caches, version control.
UNKEPT_DIRS = frozenset({".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
                         ".mypy_cache", ".ruff_cache", ".tox", ".la-worktrees", ".cache"})
KEEP_BYTES = 64 * 1024 * 1024  # copied before the reruns, newest files first; larger trees are kept in part


class KeptFiles:
    """The task's files as the model left them, put back after the program ran checks again.

    A rerun is evidence, not a change: measured on a voxel-palace run, finish ran a stale ``npm run build``
    again, Vite emptied ``dist/``, and the deliverable ``dist/云阙宫.html`` that a later ``npm run build:single``
    had made was gone -- from the folder and from the diff the reviewer read. So the files outside
    ``UNKEPT_DIRS`` are copied first (newest first, up to ``KEEP_BYTES``); afterwards a file the reruns
    deleted or changed is copied back and a file they created is removed. ``restored`` names the files put
    back, ``lost`` those changed that were not copied (beyond the limit).

        with KeptFiles(root) as kept:
            ...run checks...
    """

    def __init__(self, root: str | Path, limit: int = KEEP_BYTES) -> None:
        self.root = Path(root)
        self.limit = limit
        self.restored: list[str] = []
        self.lost: list[str] = []
        self._before: dict[str, tuple[int, int]] = {}
        self._dirs: set[str] = set()
        self._copy: Path | None = None

    def _files(self) -> dict[str, tuple[int, int]]:
        found: dict[str, tuple[int, int]] = {}
        self._seen_dirs: set[str] = set()
        for folder, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if d not in UNKEPT_DIRS and not is_venv_dir(Path(folder) / d)]
            self._seen_dirs.add(Path(folder).relative_to(self.root).as_posix())
            for name in files:
                path = Path(folder) / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if not path.is_symlink():
                    found[path.relative_to(self.root).as_posix()] = (info.st_size, info.st_mtime_ns)
        return found

    def __enter__(self) -> Self:
        try:
            self._before = self._files()
            self._dirs = self._seen_dirs
            self._copy = Path(tempfile.mkdtemp(prefix="familiar-kept-"))
        except OSError:
            self._before, self._copy = {}, None
            return self
        left = self.limit
        for rel, (size, _) in sorted(self._before.items(), key=lambda item: -item[1][1]):
            if size > left:
                continue
            target = self._copy / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.root / rel, target)
                left -= size
            except OSError:
                continue
        return self

    def __exit__(self, *exc: object) -> None:
        if self._copy is None:
            return
        try:
            after = self._files()
            for rel, stamp in self._before.items():
                if after.get(rel) == stamp:
                    continue
                saved = self._copy / rel
                if not saved.is_file():
                    self.lost.append(rel)
                    continue
                try:
                    (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(saved, self.root / rel)
                    self.restored.append(rel)
                except OSError:
                    self.lost.append(rel)
            for rel in sorted(set(after) - set(self._before), reverse=True):
                path = self.root / rel
                try:
                    path.unlink()
                except OSError:
                    continue
                # Folders the reruns made and left empty go as well.
                parent = path.parent
                while parent != self.root and parent.relative_to(self.root).as_posix() not in self._dirs:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
        finally:
            shutil.rmtree(self._copy, ignore_errors=True)

    def note(self) -> str:
        """One line on what was put back, or ``""``."""
        if not self.restored and not self.lost:
            return ""
        shown = ", ".join(self.restored[:4]) + (f" and {len(self.restored) - 4} more" if len(self.restored) > 4 else "")
        text = f"put back {len(self.restored)} file(s) the program's reruns of the checks changed or deleted"
        text += f": {shown}" if self.restored else ""
        if self.lost:
            text += f"; {len(self.lost)} changed file(s) could not be put back: {', '.join(self.lost[:4])}"
        return text


@dataclass
class Check:
    """One check's latest run: the command that runs just the check, and whether it passed."""

    command: str
    passed: bool | None  # None: the run's exit code was not the check's own (piped, and no status echoed)
    exit_code: int | None
    runs: int = 1
    target: str = ""  # RunTests without a command: the target it ran (the command is the detected one)
    writes: int = 0  # the task's count of file writes when it ran: a later write makes the result stale
    by: str = "author"  # "program" when the harness ran it again (``refresh``, ``rerun``)
    replaced_by: str = ""  # a failed page check: the author's later pass on its page and files (``superseded``)
    output: str = ""  # that rerun's output, as the reviewer is shown it
    # A check that is a tool call, not a shell command (ViewPage with an ``expect``): the arguments to call
    # the tool with again. ``command`` is then a name for it, not something to run.
    args: dict | None = None
    # Premise records captured when the check ran, used only to recognise when a temporary premise later
    # disappeared (a one-shot probe script was deleted, or a temporary background preview server was explicitly
    # stopped). Downgrades failing -> unverified, never verified.
    premise_existed: bool = False
    bg_ports: frozenset[int] = frozenset()
    unrepeatable_reason: str = ""
    subject: str = ""  # what it tests (``subject``): a later run of the same subject replaces this one
    # The tests the run reported failing, each with why (``failures``): what the original code is compared on.
    failures: dict[str, str] = field(default_factory=dict)
    # Run once more on the code before the task's changes (``CheckLog.compare_with_original``): "passed", or
    # "failed" when the same tests failed there too -- then the failure is not the change's (``preexisting``).
    original: str = ""
    preexisting: bool = False
    original_output: str = ""  # that run's output


@dataclass
class _BgServer:
    """A background command this task left running, with the local ports it served."""

    number: int
    command: str
    pids: frozenset[int]
    ports: frozenset[int]
    stopped: bool = False


# `shell.LEFT_RUNNING`: "(pid 12)" / "(pids 12, 13)" on Windows, "(process group 12)" elsewhere. Measured on Linux:
# only the Windows form was read, so no server started there was tracked and a preview the author stopped
# counted as a real failure.
_BG_STARTED = re.compile(r"\[left running in the background as #(\d+) \((?:pids? |process group )?([0-9, ]+)")
_BG_STOPPED = re.compile(r"^stopped #(\d+)\b", re.MULTILINE)
_LOCAL_PORT_URL = re.compile(
    r"(?:https?://)?(?:localhost|127\.0\.0\.1|\[::1\]|::1|0\.0\.0\.0):(\d{2,5})\b", re.IGNORECASE
)
_LOCAL_PORT_TEXT = re.compile(
    r"(?:localhost|127\.0\.0\.1|\[::1\]|::1)[\s'\",)]+(?:port[=\s:]*)(\d{2,5})\b"
    r"|port\s+(\d{2,5})\s*(?:\)|\b).*(?:connection refused|failed to connect)",
    re.IGNORECASE,
)
_SERVER_PORT_FLAG = re.compile(r"(?:--port(?:=|\s+)|-p\s+|http\.server\s+)(\d{2,5})\b", re.IGNORECASE)
_CONNECTION_REFUSED = re.compile(
    r"failed to connect to (?:localhost|127\.0\.0\.1|\[::1\]|::1)"
    r"|connection refused|econnrefused|connectionrefusederror|winerror 10061"
    r"|couldn't connect to server|unable to connect",
    re.IGNORECASE,
)
_MISSING_SCRIPT_OUTPUT = re.compile(
    r"can't open file .*(?:no such file|errno 2)"
    r"|cannot find module"
    r"|err_module_not_found"
    r"|file or directory not found"
    r"|no such file or directory",
    re.IGNORECASE,
)
_TEST_SCRIPT_SUFFIXES = (*SCRIPT_SUFFIXES, ".sh", ".tsx", ".jsx")
_NODE_VALUE_FLAGS = {"-r", "--require", "--import", "--loader", "-C", "--conditions", "--input-type"}
_PYTHON_VALUE_FLAGS = {"-W", "-X"}
_RUNNER_VALUE_FLAGS = {"-k", "-m", "-p", "-c", "-o", "--rootdir", "--deselect", "--ignore", "--tb", "-t",
                       "--config", "--reporter", "--grep", "-g", "--project"}


def _valid_port(raw: str) -> int | None:
    try:
        port = int(raw)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def _extract_local_ports(command: str, output: str = "", *, include_defaults: bool = False) -> set[int]:
    """Localhost/server port numbers mentioned in *command* or *output*."""
    ports: set[int] = set()
    for text in (command, output):
        for match in _LOCAL_PORT_URL.finditer(text):
            if (port := _valid_port(match.group(1))) is not None:
                ports.add(port)
        for match in _LOCAL_PORT_TEXT.finditer(text):
            raw = match.group(1) or match.group(2)
            if raw and (port := _valid_port(raw)) is not None:
                ports.add(port)
    for match in _SERVER_PORT_FLAG.finditer(command):
        if (port := _valid_port(match.group(1))) is not None:
            ports.add(port)
    if not ports and include_defaults:
        lower = command.lower()
        if re.search(r"\b(npm|pnpm|yarn|bun)\s+(run\s+)?preview\b|\bvite\s+preview\b", lower):
            ports.add(4173)
        elif re.search(r"\bvite\b|\b(npm|pnpm|yarn|bun)\s+(run\s+)?dev\b", lower):
            ports.add(5173)
        elif re.search(r"\bhttp\.server\b|\buvicorn\b|\bmanage\.py\s+runserver\b", lower):
            ports.add(8000)
        elif re.search(r"\bflask\s+run\b", lower):
            ports.add(5000)
        elif re.search(r"\bnext\s+(dev|start)\b", lower):
            ports.add(3000)
    return ports


def _killed_pids(command: str) -> set[int]:
    """Literal PIDs targeted by ``kill`` or ``taskkill /PID`` in *command*."""
    pids: set[int] = set()
    for group in shell_commands(command):
        words = _words(group)
        if not words:
            continue
        name = command_name([Word(words[0], words[0])])
        if name == "kill":
            for arg in words[1:]:
                if arg.isdigit():
                    pids.add(int(arg))
        elif name == "taskkill":
            for i, arg in enumerate(words[1:-1], 1):
                if arg.lstrip("/-").lower() == "pid" and words[i + 1].isdigit():
                    pids.add(int(words[i + 1]))
    return pids


def _looks_like_file_path(arg: str) -> bool:
    if not arg or any(ch in arg for ch in "*?[]"):
        return False
    return "/" in arg or "\\" in arg or arg.lower().endswith(_TEST_SCRIPT_SUFFIXES)


def _missing_script(command: str, ws: Workspace) -> str | None:
    """First script or test-file path referenced by *command* that no longer exists on disk, or ``None``.

    Covers any path inside *ws* (not only ``./tmp/``): one-shot reproduction probes created at the repo root
    and removed before finish are a common source of false ``failing`` verdicts. A missing ``cd`` target is
    not a removed script and returns ``None``.
    """
    cwd = ws.root
    for group in shell_commands(command):
        words = _words(group)
        if not words:
            continue
        name = command_name([Word(words[0], words[0])])
        rest = words[1:]
        if name in ("cd", "pushd"):
            if rest and not rest[0].startswith("-"):
                candidate = (cwd / rest[0]).resolve() if not Path(rest[0]).is_absolute() else Path(rest[0]).resolve()
                if not candidate.is_dir() or not ws.contains(candidate):
                    return None
                cwd = candidate
            continue
        targets: list[str] = []
        if name in ("python", "python3", "py"):
            skip, module_runner = False, False
            for idx, arg in enumerate(rest):
                if skip:
                    skip = False
                elif arg in ("-c",):
                    break
                elif arg == "-m":
                    if idx + 1 < len(rest) and rest[idx + 1] in ("pytest", "unittest"):
                        module_runner = True
                        rest = rest[idx + 2:]
                    break
                elif arg.startswith("-"):
                    skip = "=" not in arg and arg in _PYTHON_VALUE_FLAGS
                else:
                    if _looks_like_file_path(arg):
                        targets.append(arg)
                    break
            if module_runner:
                targets.extend(_runner_file_targets(rest))
        elif name == "node":
            skip, test_mode = False, False
            for idx, arg in enumerate(rest):
                if skip:
                    skip = False
                elif arg in ("-e", "--eval", "-p", "--print"):
                    break
                elif arg == "--test":
                    test_mode = True
                elif arg.startswith("-"):
                    skip = "=" not in arg and arg in _NODE_VALUE_FLAGS
                else:
                    if test_mode:
                        targets.extend(_runner_file_targets(rest[idx:]))
                    elif _looks_like_file_path(arg):
                        targets.append(arg)
                    break
        elif name in ("deno", "bun", "tsx", "ts-node"):
            args = rest[1:] if name in ("deno", "bun") and rest[:1] in (["run"], ["test"]) else rest
            for arg in args:
                if arg.startswith("-"):
                    continue
                if _looks_like_file_path(arg):
                    targets.append(arg)
                break
        elif name in ("bash", "sh"):
            skip = False
            for arg in rest:
                if skip:
                    skip = False
                elif arg == "-c":
                    break
                elif arg.startswith("-"):
                    skip = arg in ("-o", "-O")
                else:
                    if _looks_like_file_path(arg):
                        targets.append(arg)
                    break
        elif name in ("pytest", "unittest", "vitest", "jest", "mocha", "playwright"):
            args = rest[1:] if (name == "vitest" and rest[:1] == ["run"]) or (
                name == "playwright" and rest[:1] == ["test"]) else rest
            targets.extend(_runner_file_targets(args))
        for raw in targets:
            target = raw.split("::", 1)[0]
            if not target:
                continue
            path = Path(target)
            resolved = path if path.is_absolute() else (cwd / path)
            try:
                resolved_real = resolved.resolve()
            except OSError:
                continue
            if ws.contains(resolved_real) and not resolved_real.exists():
                return raw
    return None


def _runner_file_targets(args: list[str]) -> list[str]:
    targets, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg == "--":
            continue
        elif arg.startswith("-"):
            skip = "=" not in arg and arg in _RUNNER_VALUE_FLAGS
        else:
            head = arg.split("::", 1)[0]
            if _looks_like_file_path(head):
                targets.append(arg)
    return targets


def _port_closed(port: int) -> bool:
    """Whether nothing is listening on localhost:*port* (IPv4 and IPv6 loopback)."""
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return False
        except OSError:
            continue
    return True


def _connection_refused(command: str, output: str, code: int | None) -> bool:
    """Whether a failed command's exit code/output indicates a refused local connection."""
    if _CONNECTION_REFUSED.search(output):
        return True
    groups = shell_commands(command)
    uses_curl = any(command_name(g) == "curl" for g in groups if g)
    return uses_curl and code == 7


def page_of(args: dict) -> str:
    """The page a ViewPage call opened, as two spellings of it compare, lower case.

    A file is its file name: ``report.html``, ``./report.html`` and ``file:///.../report.html`` are one page,
    and ``http://127.0.0.1:8021/report.html`` too, since ViewPage serves a project file from its folder. A served
    page is its path, with a hash route (``#/menu``) as part of it: ``/login``, ``/admin/orders`` and ``/#/menu``
    are pages of their own, and only the root (``http://localhost:5173/``) is ``index.html``.
    """
    url = str(args.get("url") or "").strip()
    if re.match(r"(?i)https?://", url):
        parts = urlsplit(url)
        path = parts.path.lstrip("/")
        path = path + "index.html" if not path or path.endswith("/") else path
        route = parts.fragment if parts.fragment.startswith("/") else ""
        return (path + ("#" + route if route else "")).lower()
    path = re.sub(r"(?i)^file:/*", "", url.split("#", 1)[0].split("?", 1)[0]).replace("\\", "/").rstrip("/")
    return (path.rsplit("/", 1)[-1] or "index.html").lower()


def page_check(args: dict) -> str | None:
    """The name of the check a ViewPage call makes, or ``None`` when it only looks (docs/harness-plan.md H14b).

    The page and the expressions whose values the call says it expects -- not the clicks before them or
    the values themselves, so a call that corrects its script or its expectation is the same check run
    again and replaces the earlier outcome, as a test run again does.
    """
    steps = args.get("steps")
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except ValueError:
            return None
    checked = [str(value).strip()[:PAGE_EXPRESSION_CHARS]
               for kind, value, expects in map(step_kind, steps if isinstance(steps, list) else [])
               if kind == "eval" and expects]
    return f"ViewPage {str(args.get('url') or '').strip()} expect {'; '.join(checked)}" if checked else None


def _fd_of(previous: Word, operator: Word) -> bool:
    """Whether *previous* is the file descriptor of the redirect *operator* (the 2 of ``2>&1``).

    Only when nothing lies between them: in ``-v 2 > f`` bash passes ``2`` to the command as an argument.
    Measured: ``runtests.py X -v 2 > log 2>&1`` was keyed as ``runtests.py X -v``, a command the agent never ran.
    """
    return (operator.value[:1] in "<>" and not previous.operator and previous.value.isdigit()
            and previous.source == previous.value and previous.start + len(previous.source) == operator.start)


def _words(group: list[Word]) -> list[str]:
    """The group's words up to its first operator (a redirect), without leading VAR=value assignments."""
    words: list[str] = []
    for index, word in enumerate(group):
        if word.operator:
            if words and _fd_of(group[index - 1], word):
                words.pop()  # the 2 of 2>&1
            break
        words.append(word.value)
    while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
        words.pop(0)
    return words


PROBES = {"--version", "-V", "--help"}  # `pytest --version` asks what is installed; it checks nothing
SHELLS = {"sh", "bash", "zsh", "dash", "env", "cmd", "powershell", "pwsh"}


def configured_runner() -> str:
    """The program of the test command whoever started Familiar named (``FAMILIAR_TEST_COMMAND``), or ``""``.

    Measured on the freeze-3 replay: the paper's runner names a wrapper (``swebench-tests``) that no rule here
    knew, so a run of it in Bash was no check, and no test run to compare with the original code. Not when the
    command starts with an interpreter or a shell: those are read by the rules for them.
    """
    words = env(TEST_COMMAND_ENV).split()
    name = command_name([Word(words[0], words[0])]) if words else ""
    return "" if name in INTERPRETERS | SHELLS or re.fullmatch(r"python[\d.]*", name) else name


def _is_check(words: list[str]) -> bool:
    if not words or PROBES & set(words[1:]):
        return False
    name = command_name([Word(w, w) for w in words])
    rest = words[1:]
    if name in RUNNERS or (name and name == configured_runner()):
        return True
    if name in INTERPRETERS:
        # `python -m ruff check .` is how a model runs a tool the virtualenv has: measured, 5 of 6 lint runs.
        if (rest[:1] == ["-m"] and len(rest) > 1 and rest[1] in RUNNERS | LINTERS) or (
                rest and rest[0] in ("test", "--test")):
            return True
        script = next((w for w in rest if not w.startswith("-")), "")
        return bool(rest) and rest[0] not in ("-c", "-e", "--eval") and script.endswith(SCRIPT_SUFFIXES)
    if name in ("npx", "pnpx") or (name in PACKAGE_MANAGERS and rest[:1] == ["exec"]):
        tool = next((w for w in rest if w not in ("exec", "--yes", "-y") and not w.startswith("-")), "")
        return tool in RUNNERS
    if name in PACKAGE_MANAGERS:
        script = rest[1] if rest[:1] == ["run"] and len(rest) > 1 else (rest[0] if rest else "")
        return script in ("t",) or bool(PACKAGE_SCRIPTS.match(script))
    return bool(rest) and rest[0] in TOOLCHAINS.get(name, ())


NETWORK_CALL = re.compile(r"\b(?:urllib|requests|httpx|aiohttp|yfinance|axios|undici)\b|\bhttp\.client\b|\bfetch\(|"
                          r"""['"](?:node:)?https?['"]""")
WEB_ADDRESS = re.compile(r"https?://(?!localhost\b|127\.|0\.0\.0\.0|(?:www\.)?w3\.org\b)[\w-]+(?:\.[\w-]+)+")
MAX_PROBE_BYTES = 200_000


def web_probe(check: str, root: Path) -> bool:
    """Whether *check* runs a script in ``./tmp`` that fetches from the web: it looks something up, as a ``curl`` of
    the same page does, and how that turns out says nothing about the files.

    Measured on a stock-analysis run (2026-12-10): 12 of the 18 ``tmp`` scripts logged as checks tried one site
    after another; one that failed and was left behind made a finished task ``failing``. Not a script that opens a local
    page, nor one outside ``./tmp``: the project's own program that downloads its data is the work itself.
    """
    for group in shell_commands(check):
        words = _words(group)
        if not words or command_name([Word(words[0], words[0])]) not in INTERPRETERS:
            continue
        script = next((w for w in words[1:] if not w.startswith("-")), "")
        path = (root / script).resolve()
        if not script.endswith(SCRIPT_SUFFIXES) or not path.is_relative_to((root / "tmp").resolve()):
            continue
        try:
            with path.open("rb") as source:
                text = source.read(MAX_PROBE_BYTES).decode("utf-8", "replace")
        except OSError:
            continue
        if NETWORK_CALL.search(text) and WEB_ADDRESS.search(text):
            return True
    return False


def check_of(command: str) -> str | None:
    """The check *command* runs, as a command of its own (the ``cd`` before it kept), or ``None``."""
    found = _find_check(command)
    return found[0] if found else None


KEPT_FLAGS = {"--test"}  # `node --test` is a test run; without the flag it would be `node`


def canonical(command: str, root: str | Path | None = None) -> str:
    """A check reduced to what it runs, so that one check written two ways compares equal (H2a).

    A plan's step names its check in the model's words (``pytest``, ``RunTests``) and the model then runs it
    in other words (``.venv/bin/python -m pytest -q``). Kept: the tool and its targets, and a ``cd`` before
    it. Dropped: the interpreter of ``python -m tool`` and ``npx tool``, options, environment assignments,
    redirects and pipes. ``RunTests`` becomes the test command detected in *root*; a page check is
    ``viewpage`` and its page.
    """
    text = command.strip().strip("`").strip()
    if text.split()[:1] == ["RunTests"]:
        target = text[len("RunTests"):].strip()
        detected = detect_test_command(Path(root)) if root is not None else None
        if detected is None:
            return f"runtests {target}".strip()
        text = f"{detected} {target}".strip()
    if text.lower().startswith("viewpage"):
        return " ".join(text.split()[:2]).lower()
    parts = []
    for group in shell_commands(check_of(text) or text):
        words = _words(group)
        if not words:
            continue
        name, rest = command_name([Word(words[0], words[0])]), words[1:]
        if name in INTERPRETERS and rest[:1] == ["-m"] and len(rest) > 1:
            name, rest = rest[1], rest[2:]
        elif name in ("npx", "pnpx"):
            rest = [w for w in rest if w not in ("--yes", "-y")]
            name, rest = (rest[0], rest[1:]) if rest else (name, rest)
        name = "python" if name in ("python3", "py") else name
        parts.append(" ".join([name, *(w for w in rest if not w.startswith("-") or w in KEPT_FLAGS)]))
    return " && ".join(parts)


def covers(ran: str, wanted: str, root: str | Path | None = None) -> bool:
    """Whether the check *ran* is the check *wanted* (a plan step's), or a wider run of the same tool.

    ``pytest`` covers ``pytest tests/test_a.py``: the whole suite includes the file. Not the other way
    round, and never across tools. Any page check covers a bare ``ViewPage``.
    """
    have, want = canonical(ran, root).split(), canonical(wanted, root).split()
    if not have or not want:
        return False
    if want == ["viewpage"]:
        return have[0] == "viewpage"
    return have == want or (want[:len(have)] == have and "&&" not in want[len(have):])


def not_a_page(check: str, root: str | Path) -> str:
    """Why a plan step's ``ViewPage ...`` check names no page, or ``""`` (H48).

    A page check is matched by its page: a passing ViewPage call with ``expect`` on that URL or file covers it
    (``canonical``), and bare ``ViewPage`` is covered by any. Measured on the H48 runs and earlier ones: most page
    checks were sentences (`ViewPage 截图全貌，中轴对称、间距合理`, `ViewPage eval fps >= 30`, `ViewPage on
    http://localhost:5173/ with an fps eval ...`): no call could ever cover them, and the program said a page
    check that clicks is the model's to run.
    """
    words = check.split()
    if words[0] != "ViewPage":
        return f"`{words[0]}` is not `ViewPage`"
    if len(words) == 1:
        return ""
    page = words[1]
    if "://" in page or page.split(":")[0].split("/")[0] in ("localhost", "127.0.0.1"):
        return ""
    if re.fullmatch(r"[\w.\\/-]+\.html?", page) or (Path(root) / page).is_file():
        return ""
    return (f"`{page}` is no page. A page check is `ViewPage <url or file>` (`ViewPage http://localhost:5173/`), "
            "and a ViewPage call on that page with `expect` that passes proves it")


def shared_checks(steps: list, root: str | Path | None = None) -> dict[int, list[int]]:
    """The steps whose check another step names too (``canonical``), each with all the steps naming it (H48).

    One passing run of such a check cannot tell the steps apart, so it completes none of them. Measured on
    the H48 runs: five of seven steps named `npm run build`; it ticked each step as soon as it became current,
    one step after the one before, and at finish four open steps at once. Bare ``ViewPage`` is no check of its
    own (any page check covers it) and is not counted.
    """
    groups: dict[str, list[int]] = {}
    for step in steps:
        key = canonical(step.check, root) if step.check and step.check.strip() else ""
        if key and key != "viewpage":
            groups.setdefault(key, []).append(step.id)
    return {sid: ids for ids in groups.values() if len(ids) > 1 for sid in ids}


@dataclass
class _Found:
    """A check inside a command: its key, whether the command's exit code is its own, and the line the
    command prints with its exit status (``_status_line``) with which of that line's prints is its own,
    counted from the last one (1), or ``None`` when no printed status is its own."""

    key: str
    own: bool
    status: tuple[str, int] | None = None
    quiet: bool = False  # its error output goes to /dev/null (``_discards_errors``)


def _discards_errors(group: list[Word]) -> bool:
    """Whether *group* sends its error output to /dev/null: ``2>/dev/null``, ``&>/dev/null``, or
    ``>/dev/null 2>&1``."""
    to_null = False  # where standard output goes so far
    for index, word in enumerate(group[:-1]):
        if not word.operator:
            continue
        target = group[index + 1].value
        fd = group[index - 1].value if index and _fd_of(group[index - 1], word) else "1"
        if word.value in (">", ">>") and target == "/dev/null":
            if fd == "2":
                return True
            to_null = to_null or fd == "1"
        elif (word.value in ("&>", "&>>") and target == "/dev/null") or (
                word.value == ">&" and fd == "2" and target == "1" and to_null):
            return True
    return False


STATUS_VARIABLE = re.compile(r"^([A-Za-z_]\w*)=\"?\$\{?(?:PIPESTATUS(?:\[\d+\])?|\?)\}?\"?$")
VARIABLE = re.compile(r"\$\{?(PIPESTATUS(?:\[\d+\])?|\?|[A-Za-z_]\w*)\}?")


def _status_line(words: list[Word], names: set[str]) -> str:
    """A pattern for the line ``echo ... $?`` prints, its status captured: ``a exit=<N>``. A ``printf``
    format is not read: any ``exit: N`` is its line."""
    if command_name(words) != "echo":
        return PRINTED_EXIT.pattern
    args = [w.value for w in words[1:]]
    while args and re.fullmatch(r"-[neE]+", args[0]):
        args = args[1:]
    text, parts, last, captured = " ".join(args), [], 0, False
    for match in VARIABLE.finditer(text):
        parts.append(re.escape(text[last:match.start()]))
        name = match.group(1)
        status = name == "?" or name.startswith("PIPESTATUS") or name in names
        parts.append(r"(-?\d+)" if status and not captured else ".*?")
        captured = captured or status
        last = match.end()
    parts.append(re.escape(text[last:]))
    return r"^[ \t]*" + "".join(parts) + r"[ \t\r]*$"


def _status_echoes(groups: list[list[Word]]) -> tuple[dict[int, str], dict[int, int]]:
    """The groups that print an exit status (``echo "exit=$?"``) with the pattern of the line each prints,
    and for an assignment ``rc=$?`` the group that prints it later (``echo "exit=$rc"``)."""
    names: dict[str, int] = {}
    printed: dict[int, int] = {}
    echoes = {}
    for index, group in enumerate(groups):
        words = [w for w in group if not w.operator]
        if len(words) == 1 and (assigned := STATUS_VARIABLE.match(words[0].source)):
            names[assigned.group(1)] = index
            continue
        if not words or command_name(group) not in ("echo", "printf"):
            continue
        text = " ".join(w.source for w in words)
        used = [name for name in names if re.search(rf"\$\{{?{name}\b", text)]
        if ECHOED_STATUS.search(text) or used:
            echoes[index] = _status_line(words, set(names))
            for name in used:
                printed.setdefault(names[name], index)
    return echoes, printed


def _find_checks(command: str) -> list[_Found]:
    """The checks *command* runs, in order, each with how its outcome can be read (``_Found``).

    The exit code is a check's own when it is the last command, or followed by ``&&`` (a failure still
    shows); not when it is piped (``| tail``: the code is tail's) or followed by ``;`` or ``||`` and more
    commands. Its printed status is the ``echo ... $?`` that follows its pipeline after ``;`` (directly, or
    through ``rc=$?``). Measured: ``a; echo "a exit=$?"; b; echo "b exit=$?"`` gave a's key b's status,
    because the last printed status was taken for the first check.
    """
    prefix: list[str] = []
    groups = shell_commands(command)
    echoes, assigned = _status_echoes(groups)
    found = []
    for index, group in enumerate(groups):
        words = _words(group)
        separator = group[-1].separator if group else ""
        if separator == "&":  # started in the background: a server, not a check
            continue
        if words[:1] in (["cd"], ["pushd"]):
            prefix.append(" ".join(_quote(w) for w in words))
            continue
        if _is_check(words):
            if words and command_name([Word(words[0], words[0])]) in PACKAGE_MANAGERS:
                words = [w for w in words if w not in QUIET_FLAGS]  # `npm run build --silent` is `npm run build`
            own = index == len(groups) - 1 or separator == "&&"
            last = index  # the pipeline's last command
            while last < len(groups) - 1 and groups[last] and groups[last][-1].separator == "|":
                last += 1
            after = last + 1
            status = None
            if after < len(groups) and groups[last][-1].separator in (";", "\n"):
                echo = assigned.get(after, after)
                if echo in echoes:  # its line, and how many echoes after it print a line just like it
                    status = (echoes[echo], 1 + sum(echoes[i] == echoes[echo] for i in echoes if i > echo))
            found.append(_Found(" && ".join([*prefix, " ".join(_quote(w) for w in words)]), own, status,
                                _discards_errors(group)))
    return found


def _find_check(command: str) -> tuple[str, bool] | None:
    """The first check *command* runs, and whether the command's exit code is its own (``_find_checks``)."""
    found = _find_checks(command)
    return (found[0].key, found[0].own) if found else None


def _printed_status(found: _Found, output: str) -> int | None:
    """The status *found*'s own echo printed: the lines its echo prints, matched from the last one back, so
    a test's own output that looks like a status (``exit: 0`` in a log line) does not count."""
    if found.status is None:
        return None
    pattern, from_end = found.status
    printed = re.findall(pattern, output, re.MULTILINE | re.IGNORECASE)
    return int(printed[-from_end]) if len(printed) >= from_end else None


def _label_words(check: str) -> tuple[str, list[str]]:
    """The program a check runs (``pytest`` for ``python -m pytest``, the script for ``python x.py``) and the
    words after it that are not options."""
    groups = [g for g in shell_commands(check) if _words(g)]
    if not groups:
        return "", []
    words = _words(groups[-1])
    name, rest = command_name([Word(words[0], words[0])]), words[1:]
    if name in INTERPRETERS and rest[:1] == ["-m"] and len(rest) > 1:
        name, rest = rest[1], rest[2:]
    elif name in INTERPRETERS and rest and not rest[0].startswith("-"):
        name, rest = rest[0], rest[1:]
    return name, [w for w in rest if not w.startswith("-")]


def _tests_ran(output: str) -> int | None:
    """How many tests the output says ran (unittest's ``Ran N tests``, pytest's counts); ``None``: it does not say."""
    counts = [int(a or b) for a, b in TESTS_RAN.findall(output)]
    return sum(counts) if counts else None


def did_not_run(check: str, output: str, code: int | None) -> str | None:
    """Why *check* tested nothing, or ``None``: it stopped before running a test (design 2a).

    Measured on SWE-bench Verified (eval-freeze-3): 12 of 28 refusals of code that already passed the hidden
    tests named a check that could not test anything -- an unknown Django test label or module, a wrong pytest
    path, unset ``DJANGO_SETTINGS_MODULE``. Like the shell's 127 (``NOT_FOUND``) and a ``python -m tool`` with
    no such module (``tool_missing``), such a run says nothing about the code. Read from the output only:

    * pytest's exit 4 (usage error, file or test not found) and 5 (no tests collected);
    * ``can't open file`` / ``Cannot find module`` naming the script the check runs;
    * an argparse usage error (exit 2 and a ``usage:`` line);
    * unittest / Django test labels that are not modules or tests (``unittest.loader._FailedTest`` whose error
      is ``No module named '<label>'`` or ``has no attribute '<name>'``), when nothing else failed;
    * Django settings that are not configured, with no test run.

    A label whose module exists but fails to import (a syntax error the change made) is not among them.
    """
    if code is None or code == 0:
        return None
    program, args = _label_words(check)
    if program in ("pytest", "py.test") and code in (4, 5):
        if code == 5:
            return "pytest collected no tests"
        said = re.search(r"^ERROR: (.+)$", output, re.MULTILINE)
        return f"pytest stopped before running a test ({said.group(1).strip()[:200] if said else 'exit code 4'})"
    for pattern in (r"can't open file '([^']+)'", r"Cannot find module '([^']+)'"):
        for named in re.findall(pattern, output):
            base = named.replace("\\", "/").rsplit("/", 1)[-1]
            if base and base == program.replace("\\", "/").rsplit("/", 1)[-1]:
                return f"there is no file `{named}`"
    if code == 2 and re.search(r"^usage: ", output, re.MULTILINE):
        said = re.search(r"^\S+: error: (.+)$", output, re.MULTILINE)
        if said:
            return f"it stopped at its usage message ({said.group(1).strip()[:200]})"
    labels = [w for w in args if re.fullmatch(r"[A-Za-z_]\w*(?:\.\w+)*", w)]
    missing = re.findall(r"No module named '([\w.]+)'", output)
    attributes = re.findall(r"has no attribute '(\w+)'", output)
    unknown = [label for label in labels
               if any(label == m or label.startswith(m + ".") for m in missing)
               or any(label.rsplit(".", 1)[-1] == a for a in attributes)]
    ran = _tests_ran(output)
    failed_labels = set(FAILED_LABEL.findall(output))
    # A module the labels do not name failed to import, or a test module does not compile: the code is broken.
    broken = any(not any(label == m or label.startswith(m + ".") for label in labels) for m in missing) or (
        re.search(r"^\s*(?:SyntaxError|IndentationError)\b", output, re.MULTILINE) is not None)
    if unknown and failed_labels and not broken:
        summary = re.search(r"^FAILED \(([^)]*)\)", output, re.MULTILINE)
        # `FAILED (errors=2, skipped=9, expected failures=2)`: "expected failures" are not failures.
        counts = dict(re.findall(r"(?:^|,\s*)(\w+)=(\d+)", summary.group(1))) if summary else {}
        named = all(any(f == label or label.rsplit(".", 1)[-1] == f for label in unknown) for f in failed_labels)
        others = [t for t in failed_tests(output) if "unittest.loader._FailedTest" not in t]
        if named and not others and int(counts.get("failures", 0)) == 0 and (
                not summary or int(counts.get("errors", 0)) == len(failed_labels)):
            return f"no test is named {', '.join(f'`{label}`' for label in unknown)}"
    elif unknown and not ran and not broken:
        return f"no test is named {', '.join(f'`{label}`' for label in unknown)}"
    if "settings are not configured" in output and "DJANGO_SETTINGS_MODULE" in output and not ran:
        return "Django's settings are not configured (DJANGO_SETTINGS_MODULE is not set)"
    return None


TEST_PROGRAMS = {"pytest", "py.test", "unittest", "nose2", "tox"}
TEST_SUBCOMMANDS = {"npm", "pnpm", "yarn", "bun", "deno", "cargo", "go", "dotnet", "manage.py", "django"}


def is_test_run(check: str) -> bool:
    """Whether *check* runs a project's tests (RunTests, pytest, unittest, Django's ``runtests.py``, sympy's
    ``bin/test``, ``manage.py test``, ``npm test`` ...), not a script of the author's own."""
    if check.split()[:1] == ["RunTests"]:
        return True
    program, args = _label_words(check)
    base = program.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return (base in TEST_PROGRAMS or (base and base == configured_runner()) or re.fullmatch(r"(?:run_?)?tests?(?:\.py)?", base) is not None
            or (base in TEST_SUBCOMMANDS and args[:1] == ["test"]))


def failed_tests(output: str) -> frozenset[str]:
    """The tests *output* reports as failing (``FAILED_TEST``); empty when it names none.

    With pytest's ``short test summary info``, only the names after the last one: a test of pytest runs pytest
    inside (``pytester``), and that inner run's summary is printed in the outer failure's report. Measured on the
    freeze-3 replay: ``test_color_yes.py::test_this`` and the like counted as failing tests of the outer run.
    """
    summaries = list(re.finditer(r"^=+ short test summary info =+$", output, re.MULTILINE))
    if summaries:
        output = output[summaries[-1].end():]
    return frozenset(next(g for g in match if g) for match in FAILED_TEST.findall(output))


# Lines that say what a run failed over, whatever wrote them, and lines of a stack or a runtime that do not.
FAILURE_LINE = re.compile(r"\b(?:fail(?:s|ed|ure)?|err(?:or)?|problem|broken|mismatch|not ok)\b|(?:Error|Exception)\b"
                          r"|!==?|[\u2717\u2718\u2716\u274c]|\u5931\u8d25|\u9519\u8bef|\u5f02\u5e38|\u4e0d\u901a\u8fc7", re.IGNORECASE)
# A run that stopped before it checked anything: a syntax, import or load error, a test file pytest could not collect.
CRASH_LINE = re.compile(r"\b(?:SyntaxError|IndentationError|TabError|ImportError|ModuleNotFoundError|ReferenceError"
                        r"|ERR_MODULE_NOT_FOUND|Cannot find module|ERROR collecting|errors? during collection)\b")
# ...unless it also reports a check that failed: a failed test, a FAIL line of a script, a failed assertion.
CHECKED_LINE = re.compile(r"^\s*(?:FAILED|FAIL|not ok)\b|AssertionError|\bassert(?:ion)? ", re.MULTILINE)


def crashed(output: str) -> bool:
    """Whether a failed run stopped before it checked anything (``CRASH_LINE``, and no ``CHECKED_LINE``)."""
    return bool(CRASH_LINE.search(output)) and not CHECKED_LINE.search(output)


# Case matters: a stack frame is "at foo (...)", a message may begin "At least 5 bars expected".
STACK_LINE = re.compile(r"at |File \"|During handling|The above exception|Node\.js v|node:internal|raise |triggerUncaught")
# A line that reports a pass, unless it also says what failed ("Passed 3/10, failed 7").
PASS_LINE = re.compile(r"[\u2713\u2714\u221a\u2705]|(?:ok|pass(?:ed)?)\b", re.IGNORECASE)


def failed_over(output: str) -> frozenset[str]:
    """What a failed run failed over, to tell it from the run before: the failing tests it names (``failed_tests``),
    else the lines that say what is wrong (``FAILURE_LINE``), else its last lines -- without numbers, which jitter
    from run to run of one failure.
    """
    tests = failed_tests(output)
    if tests:
        return tests
    text = re.sub(r"\x1b\[[0-9;]*m", "", TOOL_EXIT.sub("", output))
    lines = [line.strip() for line in text.splitlines() if line.strip() and not STACK_LINE.match(line.strip())
             and not (PASS_LINE.match(line.strip()) and not FAILURE_LINE.search(line))]
    said = [line for line in lines if FAILURE_LINE.search(line)] or lines[-5:]
    return frozenset(re.sub(r"\b[0-9a-f]{7,}\b|-?\d+(?:\.\d+)?", "#", line)[:200] for line in said)


# A reason that says the machine, not the code, is at fault: a warning turned into an error (a deprecation on a
# newer Python, a stale data file), no network, no permission, a module that is not installed.
ENVIRONMENTAL = re.compile(r"\w*Warning\b|gaierror|ConnectionError|ConnectionRefused|NewConnectionError|"
                           r"MaxRetryError|URLError|name resolution|Network is unreachable|PermissionError|"
                           r"Permission denied|ModuleNotFoundError|No module named")
# Words of a path that say nothing about what it is: test folders, source roots, catch-all modules.
GENERIC_NAMES = {"", "test", "tests", "testing", "src", "lib", "core", "utils", "util", "common", "base", "tmp",
                 "__init__", "conftest", "main"}


def _names(path: str) -> set[str]:
    """The specific words of a file path or test id: ``testing/test_mark.py::test_x`` -> {"mark"}."""
    path = re.split(r"::|:(?=test)|\s", path.replace("\\", "/"), maxsplit=1)[0]
    words = set()
    for part in re.split(r"[/.]", path):
        part = re.sub(r"^test_|_tests?$|^tests?_", "", part.lower())
        if part not in GENERIC_NAMES and part not in ("py", "pyi", "js", "ts") and not part.startswith("test"):
            words.add(part)
    return words


def about(test: str, changed: list[str]) -> bool:
    """Whether *test* is about the code *changed*: its file or module shares a specific name with a changed code
    file (``testing/test_mark.py`` and ``src/_pytest/mark/expression.py``). The package a changed file is in is
    not specific (``sympy/core/tests/test_arit.py`` is not about ``sympy/core/evalf.py``, nor
    ``lib/matplotlib/tests/test_pyplot.py`` about ``lib/matplotlib/axes/_base.py``), and changed tests are not code."""
    if "(" in test:  # unittest: ``test_x (app.tests.T.test_x)`` names its module in the parentheses
        test = test.split("(", 1)[1].rstrip(")").replace(".", "/")
    names = _names(test)
    for path in changed:
        if not path.lower().endswith(CODE_SUFFIXES) or re.search(r"(^|/)tests?(/|$)|(^|/)test_", path):
            continue
        top = re.sub(r"^(?:src|lib)/", "", path.replace("\\", "/")).split("/", 1)[0].lower()  # the package
        if names & (_names(path) - {top}):
            return True
    return False


def same_failures(now: dict[str, str], before: dict[str, str], changed: list[str] = ()) -> bool:
    """Whether every test failing *now* failed *before* too, for the same reason, and not because the change
    left its own bug unfixed (design 2b).

    The names alone are not enough. Measured on the freeze-3 replay: all 4 failures the change itself caused were
    forgiven by names alone. Two of them failed the same way on both codes, too: a change that does not fix the
    bug leaves the bug's own test failing exactly as before (``assert [] == ['test_func[None]']``). So a test that
    fails the same way is forgiven only when the reason is the machine's (``ENVIRONMENTAL``) or the test is not
    ``about`` the *changed* files. A test whose reason cannot be read on either side is not forgiven.
    """
    return bool(now) and all(
        reason and before.get(test) == reason and (ENVIRONMENTAL.search(reason) or not about(test, changed))
        for test, reason in now.items())


def _reason(text: str) -> str:
    """The lines of a failure report that say why, written one way: no addresses, temporary folders, timings."""
    lines = []
    for match in REASON_LINE.finditer(text):
        line = next(g for g in match.groups() if g)
        line = re.sub(r"0x[0-9a-fA-F]+", "0x", line)
        line = re.sub(r"pytest-of-[^/\\\s]+[/\\]pytest-\d+", "pytest-N", line)
        line = re.sub(r"\b\d+(?:\.\d+)?(?:s| seconds?)\b", "Ns", line)
        line = re.sub(r"(?:/tmp|/var/folders|[A-Za-z]:\\[^'\"\s]*\\Temp)[/\\][^'\"\s:]*", "<tmp>", line)
        lines.append(" ".join(line.split()))
    return "\n".join(lines)


def _report_names(test: str) -> set[str]:
    """How a failure report names *test*: pytest's ``a.py::T::test_x[1]`` is ``T.test_x[1]`` or ``test_x[1]``
    there, a collection error ``ERROR collecting a.py``; unittest's and sympy's ids are their own names."""
    if "::" not in test:
        return {test, f"ERROR collecting {test}"}
    parts = test.split("::")
    return {".".join(parts[1:]), parts[-1]}


def failures(output: str) -> dict[str, str]:
    """The tests *output* reports as failing (``failed_tests``), each with the reason its report gives
    (``_reason``); ``""`` for one whose report is not in the output (cut, filtered, or never printed)."""
    reports: dict[str, str] = {}
    headers = list(FAILURE_HEADER.finditer(output))
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(output)
        fence = re.search(r"^={5,}", output[header.end():end], re.MULTILINE)
        body = output[header.end():header.end() + fence.start()] if fence else output[header.end():end]
        name = re.sub(r"^ERROR at (?:setup|teardown) of ", "", header.group(1) or header.group(2))  # a fixture's error
        reports[name] = "\n".join(filter(None, (reports.get(name, ""), _reason(body))))
    return {test: next((reports[n] for n in _report_names(test) if reports.get(n)), "")
            for test in failed_tests(output)}


def _place(word: str, root: Path | None) -> str:
    """A path as a check names it, written one way: forward slashes, no ``./``, relative to *root*."""
    path = word.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if root is not None:
        top = root.as_posix().rstrip("/")
        if path.rstrip("/") == top:
            return ""
        if path.startswith(top + "/"):
            path = path[len(top) + 1:]
    return "" if path == "." else path


def subject(check: str, root: str | Path | None = None) -> str:
    """What *check* tests, so that runs of it written differently are one check (design 2c).

    The runner (``pytest`` for ``python -m pytest``, ``python`` and the script for a script), the options that
    choose what runs, and its targets in any order; not options that only change the report (``-v 2``, ``-q``,
    ``--parallel 4``, ``REPORTING_FLAGS``), nor a ``cd`` into the project folder itself. ``RunTests target``
    is the detected test command with that target. A misspelled run that failed and the corrected one that
    passed are then the same check, and the pass replaces the failure. Measured: ``runtests.py X -v 2`` and
    ``cd /testbed && runtests.py X --parallel 1`` were two checks, the first one failing for good.
    """
    root = Path(root) if root is not None else None
    text = check.strip()
    if text.split()[:1] == ["RunTests"]:
        target = text[len("RunTests"):].strip()
        detected = detect_test_command(root) if root is not None else None
        if detected is None:
            return " ".join(["runtests", "|", *sorted(_place(t, root) for t in target.split())])
        text = f"{detected} {target}".strip()
    parts = []
    for group in shell_commands(text):
        words = _words(group)
        if not words:
            continue
        name, rest = command_name([Word(words[0], words[0])]), words[1:]
        if name in ("cd", "pushd"):
            where = _place(rest[0], root) if rest else ""
            if where:
                parts.append(f"cd {where}")
            continue
        if re.fullmatch(r"python[\d.]*|py", name):
            name = "python"
        if name in INTERPRETERS and rest[:1] == ["-m"] and len(rest) > 1:
            name, rest = rest[1], rest[2:]
        elif name in INTERPRETERS and rest and not rest[0].startswith("-"):
            name, rest = f"{name} {_place(rest[0], root)}", rest[1:]
        options, targets, value_of = [], [], ""
        for word in rest:
            if value_of:
                flag, value_of = value_of, ""
                if re.fullmatch(FLAG_VALUES[flag], word):
                    continue
            flag = word.split("=", 1)[0]
            if word.startswith("-") and len(word) > 1:
                if flag in REPORTING_FLAGS:
                    value_of = flag if "=" not in word and flag in FLAG_VALUES else ""
                    continue
                options.append(word)
            else:
                targets.append(_place(word, root))
        parts.append(" ".join([name, *sorted(options), "|", *sorted(t for t in targets if t)]))
    return " && ".join(parts)


def is_lint(command: str) -> bool:
    """Whether a check (as ``check_of`` keys it) runs a linter or type checker."""
    groups = shell_commands(command)
    for group in groups:
        words = _words(group)
        if not words:
            continue
        name = command_name([Word(w, w) for w in words])
        rest = [w for w in words[1:] if not w.startswith("-")]
        if name in LINTERS:
            return True
        if name in INTERPRETERS and words[1:2] == ["-m"] and len(words) > 2 and words[2] in LINTERS:
            return True
        if name in ("npx", "pnpx") and rest[:1] and rest[0] in LINTERS:
            return True
        if name in PACKAGE_MANAGERS:
            script = rest[1] if rest[:1] == ["run"] and len(rest) > 1 else (rest[0] if rest else "")
            if script in LINT_SCRIPTS or script.startswith(tuple(s + ":" for s in LINT_SCRIPTS)):
                return True
        if name == "cargo" and rest[:1] == ["clippy"] or name == "go" and rest[:1] == ["vet"]:
            return True
    return False


def lint_command(root: str | Path) -> str | None:
    """The project's linter or type checker as its configuration files name it, or ``None``.

    Reads configuration only (never runs anything): ``[tool.ruff]`` / ``[tool.mypy]`` in pyproject.toml,
    ruff.toml, mypy.ini, pyrightconfig.json, a ``lint`` / ``typecheck`` / ``check`` script in package.json,
    tsconfig.json.
    """
    root = Path(root)
    found = []
    pyproject = root / "pyproject.toml"
    try:
        tool = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("tool", {}) if pyproject.is_file() else {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        tool = {}
    if "ruff" in tool or (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file():
        found.append("ruff check .")
    if "mypy" in tool or (root / "mypy.ini").is_file():
        found.append("mypy .")
    if (root / "pyrightconfig.json").is_file() or "pyright" in tool:
        found.append("pyright")
    package = root / "package.json"
    try:
        scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts", {}) if package.is_file() else {}
    except (OSError, UnicodeDecodeError, ValueError, AttributeError):
        scripts = {}
    if isinstance(scripts, dict):
        found += [f"npm run {name}" for name in LINT_SCRIPTS if name in scripts]
    if (root / "tsconfig.json").is_file() and not any(c.startswith("npm run") for c in found):
        found.append("npx tsc --noEmit")
    return " && ".join(found) if found else None


def lint_for(ws: Workspace, files: list[str]) -> str | None:
    """The project's lint command for the code in *files*, as far as it can run here; ``None`` when none applies.

    ``lint_command`` narrowed twice, still without running anything: to the language of what was changed
    (a Python linter says nothing about a change to the web front end, and the other way round), and to
    tools that are installed -- in the project's virtualenv or on PATH for the Python ones, in
    ``node_modules`` for the scripts of package.json and for tsc. Telling a model to run a linter that is
    not there costs a step and ends in an install nobody asked for.
    """
    command = lint_command(ws.root)
    if command is None:
        return None
    lowered = [f.lower() for f in files]
    python = any(f.endswith(PYTHON_CODE) for f in lowered)
    web = any(f.endswith(WEB_CODE) for f in lowered)
    modules = ws.root / "node_modules"
    kept = []
    for part in command.split(" && "):
        tool = part.split()[0]
        if tool == "npm":
            usable = web and modules.is_dir() and shutil.which("npm") is not None
        elif tool == "npx":
            usable = web and (modules / "typescript").is_dir()
        else:
            usable = python and (ws.venv_program(tool) is not None or shutil.which(tool) is not None)
        if usable:
            kept.append(part)
    return " && ".join(kept) or None


def tool_missing(check: str, output: str) -> bool:
    """Whether *check* is ``python -m tool ...`` and *output* says there is no such module.

    Measured: ``python -m ruff check .`` in a virtualenv without ruff printed "No module named ruff", exit
    code 1, and was logged as a failing check; finish was refused and the verdict was ``failing`` over a
    tool that is not installed. Like the shell's 127, it checked nothing.
    """
    words = check.split()
    module = next((words[i + 1] for i, word in enumerate(words[:-1]) if word == "-m"), "")
    return bool(module) and re.search(rf"No module named '?{re.escape(module)}\b", output) is not None


def _quote(word: str) -> str:
    return word if re.fullmatch(r"[\w@%+=:,./-]+", word) else "'" + word.replace("'", "'\\''") + "'"


def outcome(command: str, output: str) -> int | None:
    """The exit code of the check in *output*: the code the command printed when it echoes one, else the tool's."""
    if ECHOED_STATUS.search(command):
        printed = PRINTED_EXIT.findall(output)
        if printed:
            return int(printed[-1])
    found = TOOL_EXIT.findall(output)
    return int(found[-1]) if found else None


SERVERS = re.compile(r"^(\S*|\S*python[\w.]*\s+-m\s+)(uvicorn|gunicorn|hypercorn|flask\s+run|http-server|vite"
                     r"|next\s+(dev|start)|nodemon)\b"
                     r"|\b(npm|pnpm|yarn|bun)\s+(run\s+)?(dev|start|serve|preview)\b|-m\s+http\.server\b"
                     r"|\bmanage\.py\s+runserver\b|^\s*(nohup|setsid|start)\b", re.IGNORECASE)


def starts_background(command: str) -> bool:
    """Whether *command* leaves something running: a ``&`` that puts a command in the background, or a server."""
    if any(w.operator and w.value == "&" for w in shell_words(command)):
        return True
    return any(SERVERS.search(" ".join(w.value for w in group)) for group in shell_commands(command) if group)


def hidden_note(check: Check) -> str:
    """What the model is told when a check's exit code was not its own, so it runs the check plainly."""
    return (f"\n[note: that exit code is not the exit code of `{check.command}`: the check was piped or "
            "followed by other commands. Bash output is already cut to its head and tail, so run the check on "
            "its own to see whether it passed.]")


class CheckLog:
    """The checks an agent ran (``observe`` each Bash and RunTests result), latest outcome per check."""

    def __init__(self) -> None:
        self._checks: dict[str, Check] = {}
        self.last_recovery_step = 0  # latest step where a failed check became passing (H18c)
        self.writes = 0  # successful Write / Edit calls of the task so far (``wrote``)
        self.code_writes = 0  # ``writes`` as it was after the latest change to a code file
        # For controlled comparisons only: FAMILIAR_CHECKS=off records nothing, so finish is never held and the
        # reviewer gets no reruns -- the harness as it was before the log.
        self.enabled = env(CHECKS_ENV).strip().lower() not in ("off", "0", "false", "none")
        # Calls ViewPage with the arguments of a page check and returns its text, so that such a check can be
        # tried again without the model; None on an agent that has no browser.
        self.page: Callable[[dict], str] | None = None
        # The commands the plan's steps name as their checks, as written (whitespace aside), kept current by
        # the agent: running one of them is a check even when its words alone would not say so (H2a).
        self.declared: set[str] = set()
        # Commands the program ran and found do not exist on this machine (exit 127): a step whose check is one
        # of them cannot be verified until the check is corrected (H25; measured: `.venv/bin/python` on Windows).
        self.missing: set[str] = set()
        # Commands the program would not run for a step: they need the user's approval (one leaving the folder, a
        # risky one) or keep running (a server). Like a missing one, such a check does not count a step as stuck:
        # measured on a restaurant run, `pip list | findstr` (findstr lies outside the folder) was not run 9 times
        # and the stall rule stopped the task after 34 minutes of real work.
        self.blocked: dict[str, str] = {}
        # Temporary background servers started during this task and explicitly stopped by the author (H47):
        # only a port with an explicit stop record (and no subsequent restart) may downgrade a port-unreachable
        # rerun from failing to unverified.
        self._bg_servers: dict[int, _BgServer] = {}
        self._stopped_ports: dict[int, str] = {}
        # Commands that stopped before they tested anything (``did_not_run``), with why: not logged as checks.
        self.not_run: dict[str, str] = {}
        self.note = ""  # what the latest ``observe`` has to tell the model (``NOT_RUN_NOTE``); the agent takes it
        # The files as they were before the agent changed them (agent/baseline.py), for
        # ``compare_with_original``; the agent records them (``begin``, ``keep``).
        self.baseline = Baseline()
        self._compared: set[tuple[str, int]] = set()  # (check, writes) already run on the original code

    def observe(self, tool: str, args: dict, output: str, is_error: bool, step: int = 0,
                ws: Workspace | None = None) -> Check | None:
        """Record a tool's check, including recoveries whose count another failure could hide."""
        failing = {c.command for c in self.unresolved()}
        self.note = ""
        check = self._observe(tool, args, output, is_error, ws=ws)
        self._record_recovery(failing, step)
        return check

    def _record_recovery(self, failing: set[str], step: int) -> None:
        if any(c.passed and c.command in failing for c in self.latest()):
            self.last_recovery_step = step

    def _active_bg_ports(self) -> frozenset[int]:
        return frozenset(port for srv in self._bg_servers.values() if not srv.stopped for port in srv.ports)

    def _observe_background(self, command: str, output: str, ws: Workspace | None = None) -> None:
        """Track temporary background servers started and explicitly stopped during this task."""
        started = _BG_STARTED.search(output)
        if started is not None:
            number = int(started.group(1))
            pids = frozenset(int(p) for p in re.findall(r"\d+", started.group(2)))
            ports = frozenset(_extract_local_ports(command, output, include_defaults=starts_background(command)))
            self._bg_servers[number] = _BgServer(number, command.strip(), pids, ports, stopped=False)
            for port in ports:
                self._stopped_ports.pop(port, None)
            return
        # An attempt to start a server that exited/crashed on its own clears any prior intentional stop on its
        # port: a deliverable service that failed to restart must remain a real failure.
        if starts_background(command):
            restarted = _extract_local_ports(command, output, include_defaults=True)
            cmd_tokens = {w.value for w in shell_words(command) if not w.operator}
            for port in list(self._stopped_ports):
                if port in restarted or str(port) in cmd_tokens or self._same_server_restarted(port, command):
                    self._stopped_ports.pop(port, None)
            return
        stopped = _BG_STOPPED.search(output)
        if stopped is not None:
            srv = self._bg_servers.get(int(stopped.group(1)))
            if srv is not None and not srv.stopped:
                self._mark_server_stopped(srv)
            return
        killed = _killed_pids(command)
        if killed:
            alive_numbers = {r.number for r in ws.background.running()} if ws is not None else set()
            for srv in self._bg_servers.values():
                if not srv.stopped and (srv.pids & killed) and srv.number not in alive_numbers:
                    self._mark_server_stopped(srv)

    def _same_server_restarted(self, port: int, command: str) -> bool:
        """Whether *command* invokes the same server entry script as a previously stopped server on *port*."""
        new_scripts = {w.value for w in shell_words(command)
                       if not w.operator and w.value.lower().endswith(_TEST_SCRIPT_SUFFIXES)}
        if not new_scripts:
            return False
        for srv in self._bg_servers.values():
            if srv.stopped and port in srv.ports:
                old_scripts = {w.value for w in shell_words(srv.command)
                               if not w.operator and w.value.lower().endswith(_TEST_SCRIPT_SUFFIXES)}
                if new_scripts & old_scripts:
                    return True
        return False

    def _mark_server_stopped(self, srv: _BgServer) -> None:
        srv.stopped = True
        active = self._active_bg_ports()
        label = f"#{srv.number} `{srv.command.splitlines()[0][:80]}`"
        for port in srv.ports:
            if port not in active:
                self._stopped_ports[port] = label

    def _observe(self, tool: str, args: dict, output: str, is_error: bool,
                 ws: Workspace | None = None) -> Check | None:
        """Record a tool result if it is a check; return the check."""
        if not self.enabled:
            return None
        if tool == "Bash" and not is_error:
            self._observe_background(str(args.get("command") or ""), output, ws=ws)
        target = ""
        if tool == "RunTests":  # it never pipes: its exit code is the tests'
            command = str(args.get("command") or "")
            target = "" if command else str(args.get("target") or "")
            found = [_Found(command or ("RunTests " + target).strip(), True)]
        elif tool == "Bash":
            command = str(args.get("command") or "")
            found = [f for f in _find_checks(command) if ws is None or f.key in self.declared
                     or not web_probe(f.key, ws.root)]
            # A command the plan names as a step's check is one by that, whatever it runs (`python -c ...`).
            if not found and " ".join(command.split()) in self.declared:
                found = [_Found(" ".join(command.split()), True)]
            self._observe_declared(command, found[0].key if found else "", output, ws=ws)
        elif tool == "ViewPage":
            return self._observe_page(args, output)
        else:
            return None
        if not found:
            return None
        if "[stopped by the user]" in output or (is_error and tool == "RunTests" and "could not detect" in output):
            return None
        timed_out = "[timed out after" in output or "TIMED OUT" in output
        tool_code = outcome("", output)
        first = None
        for index, each in enumerate(found):
            # An echoed status that is not the check's own (`pytest > log; tail log; echo "exit=$?"` prints
            # tail's) leaves its outcome unknown, for the program to settle by running it plainly.
            printed = _printed_status(each, output)
            code = printed if printed is not None else tool_code
            if index and printed is None and not each.own:
                continue  # a later check's outcome is logged only when it is known
            check = self._record(each.key, code, own=each.own or printed is not None, timed_out=timed_out,
                                 output=output, target=target, ws=ws, alone=len(found) == 1, quiet=each.quiet)
            first = first or check
        return first

    def _record(self, key: str, code: int | None, own: bool, timed_out: bool, output: str, target: str,
                ws: Workspace | None, alone: bool, quiet: bool = False) -> Check | None:
        """Log one run of the check *key*: *code* is its exit code when *own*, else the tool's.

        A ``python -m tool`` that failed without a word, its errors sent to /dev/null, may be a tool that is
        not installed (``tool_missing`` cannot tell): its outcome is left unknown, so the program runs it
        plainly (``refresh``, H25c) and drops it if so."""
        if (code is None and not timed_out) or code == NOT_FOUND or tool_missing(key, output):
            return None  # refused, no verdict to record, or the command does not exist here
        reason = did_not_run(key, output, code) if own and not timed_out else None
        if reason is not None:
            self.not_run[key] = reason
            self.note += NOT_RUN_NOTE.format(check=key, reason=reason)
            return None
        root = ws.root if ws is not None else None
        about = subject(key, root)
        earlier = self._earlier(key, about)
        passed = (code == 0 and not timed_out) if own or timed_out else None
        if passed is False and quiet and " -m " in f" {key} " and not TOOL_EXIT.sub("", output).strip():
            passed = None
        script_missing = (ws is not None and _missing_script(key, ws) is not None) or (
            passed is False and _MISSING_SCRIPT_OUTPUT.search(output) is not None)
        premise_existed = bool(passed is True or (earlier and earlier.premise_existed) or not script_missing)
        bg_ports = self._active_bg_ports() | (earlier.bg_ports if earlier else frozenset())
        check = Check(key, passed=passed, exit_code=code if passed is not None else None,
                      runs=earlier.runs + 1 if earlier else 1, target=target, writes=self.writes,
                      premise_existed=premise_existed, bg_ports=bg_ports, subject=about,
                      failures=failures(output) if alone and passed is False else {})
        self._checks[key] = check
        return check

    def _earlier(self, key: str, about: str) -> Check | None:
        """The logged run this one replaces: the same command, or another that tests the same (``subject``).
        Popped: the log keeps the most recently run last."""
        earlier = self._checks.pop(key, None)
        if earlier is None and about:
            same = next((k for k, c in self._checks.items() if c.args is None and c.subject == about), None)
            if same is not None:
                earlier = self._checks.pop(same)
        return earlier

    def _observe_declared(self, command: str, main: str, output: str, ws: Workspace | None = None) -> None:
        """Record the plan's step checks that ran as one part of a longer command (H2a).

        Measured: a step's check ``git status --short`` ran as ``pytest -q; echo ...; git status --short``,
        which logs ``pytest -q`` and nothing else, so the step stayed unproven and the task unverified. Each
        part that is a declared check gets its own entry. Its outcome is the tool's exit code when it is the
        last part; otherwise unknown, which finish's ``refresh`` settles by running it on its own -- the
        author did run it, so it has been through the command guard.
        """
        groups = [g for g in shell_commands(command) if g]
        if not self.declared or len(groups) < 2 or "[stopped by the user]" in output:
            return
        code = outcome("", output)
        spans: list[tuple[int, int] | None] = []  # where each part's own words start and end in the command
        for group in groups:
            words: list[Word] = []  # up to a redirect
            for word in group:
                if word.operator:
                    if words and _fd_of(words[-1], word):
                        words.pop()  # the 2 of 2>&1
                    break
                words.append(word)
            spans.append((words[0].start, words[-1].start + len(words[-1].source)) if words else None)
        # A chain of && that exits 0 ran every part of it successfully.
        all_passed = code == 0 and all(g[-1].separator == "&&" for g in groups[:-1])
        active_ports = self._active_bg_ports()
        for first, start in enumerate(spans):
            # A declared check may itself be several commands (`cli add ... && cli report`): try every run of
            # parts that begins here.
            for last in range(first, len(groups)):
                end = spans[last]
                if start is None or end is None or groups[last][-1].separator in ("&", "|"):
                    break
                text = " ".join(command[start[0]:end[1]].split())
                if text not in self.declared or text == main:
                    continue
                known = code is not None and (all_passed or last == len(groups) - 1)
                passed = (code == 0) if known else None
                earlier = self._checks.pop(text, None)
                script_missing = (ws is not None and _missing_script(text, ws) is not None) or (
                    passed is False and _MISSING_SCRIPT_OUTPUT.search(output) is not None)
                premise_existed = bool(passed is True or (earlier and earlier.premise_existed) or not script_missing)
                self._checks[text] = Check(text, passed=passed, exit_code=code if known else None,
                                           runs=earlier.runs + 1 if earlier else 1, writes=self.writes,
                                           premise_existed=premise_existed,
                                           bg_ports=active_ports | (earlier.bg_ports if earlier else frozenset()))

    def _observe_page(self, args: dict, output: str) -> Check | None:
        """A ViewPage call whose steps expected values: passed or failed as its first line says (H14b).

        A call without ``expect`` is a look and is not recorded either way; nor is one that never got to the
        page (an error has no such line). Console errors and warnings do not count: a third-party script's
        noise is shown to the model, and is not what the call set out to check.
        """
        key = page_check(args)
        first = output.lstrip().split("\n", 1)[0].strip()
        if key is None or first not in (PAGE_PASSED, PAGE_FAILED):
            return None
        earlier = self._checks.pop(key, None)
        check = Check(key, passed=first == PAGE_PASSED, exit_code=0 if first == PAGE_PASSED else 1,
                      runs=earlier.runs + 1 if earlier else 1, writes=self.writes, args=dict(args))
        self._checks[key] = check
        if check.passed:  # the author's pass on these files replaces its failures on the page (``superseded``)
            page = page_of(check.args)
            for old in self._checks.values():
                if (old.args is not None and old.passed is False and old.writes == check.writes
                        and page_of(old.args) == page):
                    old.replaced_by = key
        return check

    def unresolved(self) -> list[Check]:
        """Checks whose latest run failed (one whose outcome was hidden by a pipe is not counted either way)."""
        return [c for c in self._checks.values() if c.passed is False]

    def latest(self) -> list[Check]:
        """Every check, most recently run last."""
        return list(self._checks.values())

    def unrepeatable(self, check: Check) -> bool:
        """A failed check that says nothing about the files as they are (H35, H47).

        For a ViewPage check: either it failed on older files and the page could not be opened again (the
        server the author started is gone), or it failed only when the program replayed it on a page a server
        serves. For a shell check: only when the program has an explicit record that a temporary premise
        disappeared after the check ran on older files (the one-shot probe script was deleted, or a temporary
        background preview server it relied on was explicitly stopped by the author). Never turns a failing
        check into ``verified`` -- ``verdict()`` still sees it in ``unresolved()`` and returns ``unverified``.
        Nor does a failure that the code before the task's changes shares (``preexisting``): it says nothing
        about the change either.
        """
        if check.passed is not False:
            return False
        if check.preexisting or self.superseded(check):
            return True
        if check.args is not None:
            served = str((check.args or {}).get("url") or "").lower().startswith(("http://", "https://"))
            return self.stale(check) or (check.by == "program" and served)
        return bool(check.unrepeatable_reason) and (self.stale(check) or check.by == "program")

    def superseded(self, check: Check) -> bool:
        """A failed page check after which another page check on the same page passed, on the same files.

        A page check is named by the expressions it evaluates, so one whose script or expected value the model
        rewrote is a check of its own, and the first one keeps its failure: measured on a data-analysis run,
        three such checks, each followed by a passing one on the same chart (an expected value guessed wrong,
        then a script with the value seen), made a task whose answers were all right ``failing``. Only the
        author's pass, made after the failure and with no file written in between (the model saw the failure
        and rewrote the check, not the page), and marked when it happens (``Check.replaced_by``): the pass may be
        run again on later files, and the failure stays replaced. The program's own runs at finish never replace
        a failure, and a failure run again keeps its new result. A failure the later check does not cover is let
        go as well: the verdict is ``unverified`` then, never ``verified``.
        """
        return check.args is not None and check.passed is False and bool(check.replaced_by)

    def unrepeatable_reason(self, check: Check) -> str:
        """Why *check* could not be repeated on the current files, or ``""``."""
        if check.unrepeatable_reason:
            return check.unrepeatable_reason
        if check.args is not None and self.superseded(check):
            return "a later check on the same page passed"
        if check.args is not None and self.unrepeatable(check):
            return ("page could not be reopened after later file changes" if self.stale(check)
                    else "served page replay may hit state from an earlier run")
        return ""

    def _stopped_server_port(self, check: Check, command: str, output: str, code: int | None) -> int | None:
        """A local port that *check* relied on while an author-started background server served it, which the
        author later explicitly stopped (and never restarted), and whose rerun failed because the port is closed."""
        candidates = check.bg_ports & set(self._stopped_ports)
        if not candidates:
            return None
        targeted = _extract_local_ports(command, output)
        matched = sorted(candidates & targeted)
        if not matched:
            return None
        refused = _connection_refused(command, output, code)
        for port in matched:
            if refused or _port_closed(port):
                return port
        return None

    def failing(self) -> list[Check]:
        """The failures the program lays on the files as they are: ``unresolved`` but the unrepeatable."""
        return [c for c in self.unresolved() if not self.unrepeatable(c)]

    @staticmethod
    def gone(check: Check, ws: Workspace) -> str | None:
        """The script a shell check ran that existed then and has been deleted since, or ``None`` (design 2c).

        Finish is not refused over it: the check cannot be run again, by the model or the program. Whether
        the verdict forgives it is ``unrepeatable``'s: only when it failed on older files (H47).
        """
        if check.args is not None or not check.premise_existed:
            return None
        return _missing_script(check.command, ws)

    def compare_with_original(self, ws: Workspace, stop_event: threading.Event | None = None,
                              deadline: float | None = None) -> list[Check]:
        """Run each failing test check once more on the code before the task's changes (design 2b).

        For a test run (``is_test_run``) that failed on the files as they are (not by timing out): first, when
        the author ran it, run it plainly on the same files (``_inspect``): measured on SWE-bench, its runs were mostly
        filtered (``| grep ^ERROR``, ``| tail -3``), so its output may not show which tests failed or that the
        run tested nothing (``did_not_run``: it is then dropped). Then, with the failing tests named, run it on
        the original code (``Baseline``): when the same tests fail there too, the failure is ``preexisting`` --
        not the change's, so finish is not refused over it and the verdict is ``unverified`` at worst, never
        ``verified``. When it passes there, ``original`` says so, and the refusal tells the model that its
        change broke it.

        A script check never qualifies: a reproduction script fails on the original code by design, so a run
        that still fails would look pre-existing exactly when the fix did not work. A test the task added or
        changed is reverted with the rest, so it does not fail the same way there.

        Within ``RERUN_TIMEOUT`` each and *deadline* in all (finish passes what ``REFRESH_SECONDS`` leaves after
        ``refresh``); once per check and count of writes. Not while something the task started keeps running
        (a server that reloads would serve the original code), nor where ``Baseline`` cannot rebuild it.
        Returns the checks it ran on the original code.
        """
        if not self.enabled:
            return []
        # Not one that ran out of time: running it twice more would take the whole budget and still not finish.
        due = [c for c in self.failing() if c.args is None and c.exit_code is not None and is_test_run(c.command)
               and "TIMED OUT" not in c.output and not self.stale(c) and (c.command, c.writes) not in self._compared
               and self.gone(c, ws) is None]
        if not due or ws.background.running():
            return []
        deadline = deadline if deadline is not None else time.monotonic() + REFRESH_SECONDS
        compared = []
        for check in due[-MAX_RERUNS:]:
            command = self._runnable(check, ws)
            if command is None:
                continue
            self._compared.add((check.command, check.writes))
            left = deadline - time.monotonic()
            if left <= 1 or (stop_event is not None and stop_event.is_set()):
                break
            if check.by == "author" and not self._inspect(check, command, ws, min(RERUN_TIMEOUT, left), stop_event):
                continue
            left = deadline - time.monotonic()
            if not check.failures or self.baseline.why_not or left <= 1 or (
                    stop_event is not None and stop_event.is_set()):
                continue
            try:
                with self.baseline.swapped() as reverted:
                    output, code, status = run_command(command, ws, min(RERUN_TIMEOUT, left), stop_event=stop_event)
            except Unavailable:
                continue  # nothing was changed
            if status != "ok" or not reverted:
                continue
            before = failures(output) if code != 0 else {}
            if code == 0:
                check.original = "passed"
            elif same_failures(check.failures, before, reverted) and did_not_run(command, output, code) is None:
                check.original, check.preexisting = "failed", True
                check.unrepeatable_reason = (f"the same {len(check.failures)} failing test(s) fail the same way on "
                                             "the code before this task's changes")
            else:
                check.original = "differs"
            check.original_output = (
                f"$ {command}   # on the code before this task's changes ({len(reverted)} file(s) put back)\n"
                f"[{'PASSED' if code == 0 else 'FAILED'} · exit code {code}]\n"
                f"{truncate_middle(output.rstrip(), RERUN_OUTPUT_CHARS) or '(no output)'}")
            compared.append(check)
        return compared

    def _inspect(self, check: Check, command: str, ws: Workspace, timeout: float,
                 stop_event: threading.Event | None) -> bool:
        """Run the author's failed *check* plainly on the same files, for its whole output; ``True`` when it
        failed again, now with the tests it names (``failed_tests``). One that turns out to test nothing is
        dropped from the log, as at ``observe``; one that passes is the program's pass."""
        output, code, status = run_command(command, ws, timeout, stop_event=stop_event)
        if status != "ok":
            return False
        if code == NOT_FOUND or tool_missing(command, output):
            self._checks.pop(check.command, None)
            self.missing.add(" ".join(command.split()))
            return False
        reason = did_not_run(command, output, code)
        if reason is not None:
            self._checks.pop(check.command, None)
            self.not_run[check.command] = reason
            return False
        check.runs += 1
        check.output = (f"$ {command}\n[{'PASSED' if code == 0 else 'FAILED'} · exit code {code}]\n"
                        f"{truncate_middle(output.rstrip(), RERUN_OUTPUT_CHARS) or '(no output)'}")
        if code == 0:
            check.passed, check.exit_code, check.by, check.failures = True, 0, "program", {}
            return False
        check.exit_code, check.failures = code, failures(output)
        return True

    def wrote(self, path: str = "") -> None:
        """A file was written: every result so far is about files that have since changed."""
        self.writes += 1
        if path.lower().endswith(CODE_SUFFIXES):
            self.code_writes = self.writes

    def linted(self) -> bool:
        """Whether a linter or type checker ran after the latest change to a code file (whatever it found)."""
        return any(c.args is None and is_lint(c.command) and c.writes >= self.code_writes
                   for c in self._checks.values())

    def stale(self, check: Check) -> bool:
        """Whether a file was written after *check* last ran."""
        return check.writes < self.writes

    def unconfirmed(self) -> list[Check]:
        """Checks that did not fail but prove nothing about the files as they are: stale, or outcome unknown."""
        return [c for c in self._checks.values() if c.passed is None or (c.passed and self.stale(c))]

    def proven(self, wanted: str, root: str | Path | None = None) -> Check | None:
        """The check that proves a step's check *wanted* about the files as they are: one that covers it,
        passed, and ran after the latest write. ``None`` when there is none."""
        for check in reversed(list(self._checks.values())):
            if check.passed and not self.stale(check) and covers(self.spelled(check), wanted, root):
                return check
        return None

    @staticmethod
    def spelled(check: Check) -> str:
        """The check as ``canonical`` reads it: RunTests with its target, whatever command it was keyed by."""
        return f"RunTests {check.target}".strip() if check.command.startswith("RunTests") else check.command

    def verdict(self) -> str:
        """What the log can vouch for: ``failing``, ``unverified`` (nothing, or not all of it, was checked
        after the last write, or only weak checks were: files exist, the code imports) or ``verified``.
        A page check that failed but cannot be repeated on the files as they are leaves it unverified (H35)."""
        if self.failing():
            return FAILING
        if not self._checks or self.unconfirmed() or self.unresolved():
            return UNVERIFIED
        # A weak check passing is a run, not a proof (H25): a broken app imports as well as a working one.
        return VERIFIED if any(check_strength(self.spelled(c)) == "strong" for c in self._checks.values()) \
            else UNVERIFIED

    def run_now(self, command: str, ws: Workspace, stop_event: threading.Event | None = None,
                tainted: bool = False) -> tuple[Check | None, str]:
        """Run a plan step's check for the program, the one way it does (H25): ``(the check as logged, "")``,
        or ``(None, why it was not run)``.

        The command is the model's, from its plan, not one it ran itself, so it gets the guard a Bash call
        gets, with nobody to ask: a command that would need the user's approval (a risky one, one that leaves
        the folder, one that may send data after web content was read) is not run, and that is no failure. Nor
        is one that would keep running in the background (a server: it would take the whole timeout). Each
        run is logged as the program's, so a failure is not the author's (``step-rework`` does not count it).
        A page check the model ran goes through ``again`` instead: the program repeats the model's own call.
        """
        if not self.enabled:
            return None, "the check log is off"
        if starts_background(command):
            why = "it starts something that keeps running (a server or a `&` command)"
            self.blocked[" ".join(command.split())] = why
            return None, why
        try:
            guard_command(command, ws, None, (egress_reason(command) or "") if tainted else "")
        except ToolError as e:
            why = f"it needs the user's approval: {str(e).removeprefix('the user did not approve this command because it ').rstrip('.')}"
            self.blocked[" ".join(command.split())] = why
            return None, why
        output, code, status = run_command(command, ws, RERUN_TIMEOUT, stop_event=stop_event)
        if status == "stopped":
            return None, "the task was stopped"
        if code == NOT_FOUND or tool_missing(command, output):
            self.missing.add(" ".join(command.split()))
            return None, MISSING
        key = (_find_check(command) or (" ".join(command.split()), True))[0]
        reason = did_not_run(key, output, code) if status == "ok" else None
        if reason is not None:
            why = f"as written it runs no test: {reason}"
            self.not_run[key] = reason
            self.blocked[" ".join(command.split())] = why
            return None, why
        about = subject(key, ws.root)
        earlier = self._earlier(key, about)
        said = f"TIMED OUT after {RERUN_TIMEOUT}s" if status == "timeout" else "PASSED" if code == 0 else "FAILED"
        script_missing = _missing_script(key, ws) is not None or (
            said != "PASSED" and _MISSING_SCRIPT_OUTPUT.search(output) is not None)
        premise_existed = bool(said == "PASSED" or (earlier and earlier.premise_existed) or not script_missing)
        bg_ports = self._active_bg_ports() | (earlier.bg_ports if earlier else frozenset())
        check = Check(key, passed=said == "PASSED", exit_code=code, runs=earlier.runs + 1 if earlier else 1,
                      writes=self.writes, by="program",
                      output=f"$ {command}\n[{said} · exit code {code}]\n"
                             f"{truncate_middle(output.rstrip(), RERUN_OUTPUT_CHARS) or '(no output)'}",
                      premise_existed=premise_existed, bg_ports=bg_ports, subject=about,
                      failures=failures(output) if said == "FAILED" else {})
        self._checks[key] = check
        return check, ""

    def again(self, check: Check, ws: Workspace, stop_event: threading.Event | None = None) -> bool:
        """Run a logged check again now (within ``RERUN_TIMEOUT``); ``False`` when it could not run."""
        return self._run_again(check, ws, RERUN_TIMEOUT, stop_event)

    def _runnable(self, check: Check, ws: Workspace) -> str | None:
        """The shell command that runs *check* (RunTests' is detected again), or ``None`` when there is none."""
        if check.command.startswith("ViewPage"):
            return None  # a tool check needs its recorded arguments, never a shell command
        if not check.command.startswith("RunTests"):
            return check.command
        detected = detect_test_command(ws.root)
        if detected is None:
            return None
        # As RunTests builds it: one word per target. Found in review: the whole target quoted as one word made
        # the rerun of `RunTests tests/a.py tests/b.py` look for a file named "tests/a.py tests/b.py".
        return shlex.join([*shlex.split(detected), *shlex.split(check.target.replace("\\", "/"))])

    def _run_again(self, check: Check, ws: Workspace, timeout: float,
                   stop_event: threading.Event | None = None) -> bool:
        """Run *check* now and record the outcome as its latest; ``False`` when it could not run or was stopped."""
        if check.args is not None:
            return self._look_again(check)
        command = self._runnable(check, ws)
        if command is None:
            return False
        missing = _missing_script(command, ws)
        if missing is not None and check.premise_existed:
            # A one-shot script that existed when the check previously ran was removed since: preserve the
            # original command, result, and reason, and leave the check stale so verdict is unverified, never verified.
            check.unrepeatable_reason = f"script `{missing}` no longer exists"
            return False
        output, code, status = run_command(command, ws, timeout, stop_event=stop_event)
        if status == "stopped":
            return False
        if code == NOT_FOUND or tool_missing(command, output):
            # Logged with its outcome hidden by a pipe, and run plainly it turns out not to exist here: it
            # never checked anything, so it is dropped rather than counted as failing.
            self._checks.pop(check.command, None)
            self.missing.add(" ".join(command.split()))
            return False
        reason = did_not_run(command, output, code) if status == "ok" else None
        if reason is not None:  # run plainly, it tests nothing (a hidden `pytest x | tail` with no such file)
            self._checks.pop(check.command, None)
            self.not_run[check.command] = reason
            return False
        if status != "timeout" and code != 0:
            stopped_port = self._stopped_server_port(check, command, output, code)
            if stopped_port is not None:
                info = self._stopped_ports[stopped_port]
                check.unrepeatable_reason = f"temporary server on localhost:{stopped_port} ({info}) was stopped"
                return False
        said = f"TIMED OUT after {timeout:.0f}s" if status == "timeout" else "PASSED" if code == 0 else "FAILED"
        check.passed, check.exit_code = said == "PASSED", code
        check.runs, check.writes, check.by = check.runs + 1, self.writes, "program"
        check.unrepeatable_reason, check.original, check.preexisting, check.original_output = "", "", False, ""
        check.failures = failures(output) if said == "FAILED" else {}
        check.output = (f"$ {command}\n[{said} · exit code {code}]\n"
                        f"{truncate_middle(output.rstrip(), RERUN_OUTPUT_CHARS) or '(no output)'}")
        return True

    def _look_again(self, check: Check) -> bool:
        """Call ViewPage again with a page check's arguments; ``False`` when the page gave no answer.

        A page that cannot be opened (the server the author started is gone by now) is not a failure of the
        page: the check stays as it was, out of date, and the verdict says unverified -- also when it had
        failed (``unrepeatable``).
        """
        if self.page is None:
            return False
        try:
            output = self.page(dict(check.args or {}))
        except ToolError:
            return False
        first = output.lstrip().split("\n", 1)[0].strip()
        if first not in (PAGE_PASSED, PAGE_FAILED):
            return False
        check.passed, check.exit_code = first == PAGE_PASSED, 0 if first == PAGE_PASSED else 1
        check.runs, check.writes, check.by = check.runs + 1, self.writes, "program"
        check.replaced_by = ""  # failed again on the files as they are now, or passed: either way its own result
        said = "PASSED" if check.passed else "FAILED"
        body = output.lstrip().split("\n", 1)[-1].strip()
        check.output = f"$ {check.command}\n[{said}]\n{truncate_middle(body, RERUN_OUTPUT_CHARS) or '(no output)'}"
        return True

    def refresh(self, ws: Workspace, stop_event: threading.Event | None = None,
                first: tuple[str, ...] = (), step: int = 0) -> list[Check]:
        """Before finish(success=true): run again the checks whose result predates the latest write.

        *first*: the checks of the plan's steps. When more are due than are run, those are run before others.

        Each is a command the author ran itself, so it has been through the command guard. The shell checks that
        failed (``MAX_FAILED_RERUNS``), since a failure left as it was makes the task ``failing``: measured on a
        restaurant run, two old ones lost their place to 16 later page checks, one long fixed, the other's test
        deleted. Then the latest ``MAX_RERUNS`` of the others. Each within ``RERUN_TIMEOUT`` and all within
        ``REFRESH_SECONDS``; the rest stay as they were. A stale failure is run as well: the author may have
        fixed it since, and asking it to run the check costs a step. So is a check whose outcome a pipe or a
        `|| true` hid, stale or not: measured on a cloud model, 9 of 10 tasks left unverified were left so by
        one of those (`ruff check . || true`, `pytest -q | tail -2; echo ...`), and run plainly it has an
        answer. A check that failed on the files as they are is not run again (nothing changed). Returns the
        checks it ran.
        """
        if not self.enabled:
            return []
        failing = {c.command for c in self.unresolved()}
        due = [c for c in self._checks.values() if (c.passed is None or self.stale(c)) and not self.superseded(c)]
        failed = [c for c in due if c.passed is False and c.args is None]
        due = [c for c in due if c.passed is not False or c.args is not None]
        if len(due) > MAX_RERUNS and first:  # stable: the plan's checks last, so the cut keeps them
            due.sort(key=lambda c: any(covers(self.spelled(c), wanted, ws.root) for wanted in first))
        due = failed[-MAX_FAILED_RERUNS:] + due[-MAX_RERUNS:]
        ran, deadline = [], time.monotonic() + REFRESH_SECONDS
        for check in due:
            left = deadline - time.monotonic()
            if left <= 1 or (stop_event is not None and stop_event.is_set()):
                break
            if self._run_again(check, ws, min(RERUN_TIMEOUT, left), stop_event):
                ran.append(check)
        self._record_recovery(failing, step)
        return ran

    def rerun(self, ws: Workspace, stop_event: threading.Event | None = None,
              checks: list[Check] | None = None) -> tuple[str, int, int]:
        """The latest few checks, run again now: their output for the reviewer, how many there are and failed.

        A check the program already ran after the latest write (finish's ``refresh``) is not run a second
        time: its output is the one from then.
        With *checks*, run a continued task's verified step checks and log them in this run.
        """
        if not self.enabled:
            return "", 0, 0
        due = self.latest() if checks is None else list({c.command: c for c in checks}.values())
        parts, failed = [], 0
        for check in due[-MAX_RERUNS:]:
            fresh = check.by == "program" and check.output and not self.stale(check)
            if not fresh and not self._run_again(check, ws, RERUN_TIMEOUT, stop_event):
                if stop_event is not None and stop_event.is_set():
                    break
                continue
            self._checks[check.command] = check
            parts.append(check.output)
            failed += not check.passed
            if stop_event is not None and stop_event.is_set():
                break
        return "\n\n".join(parts), len(parts), failed


def rerun_report(checks: list[Check], limit: int = RERUN_OUTPUT_CHARS) -> str:
    """The output of checks the program ran again, each cut to *limit* characters."""
    return "\n\n".join(truncate_middle(c.output, limit) for c in checks)
