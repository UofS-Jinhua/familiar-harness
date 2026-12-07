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

Which commands count is a heuristic over the command's words; it never runs anything to decide.
"""

import json
import re
import shlex
import shutil
import socket
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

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
from familiar.tools.testing import detect_test_command
from familiar.tools.workspace import Workspace

INTERPRETERS = {"python", "python3", "py", "node", "deno", "bun", "tsx", "ts-node"}
SCRIPT_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".mts")
RUNNERS = {"pytest", "vitest", "jest", "mocha", "tsc", "eslint", "ruff", "mypy", "pyright", "playwright", "unittest"}
PACKAGE_MANAGERS = {"npm", "pnpm", "yarn", "bun"}
QUIET_FLAGS = {"--silent", "-s", "--quiet", "-q", "--no-color"}
PACKAGE_SCRIPTS = re.compile(r"^(test|build|lint|check|typecheck|type-check|verify|e2e)([:-].*)?$")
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
RERUN_TIMEOUT = 180  # seconds per check when the program runs it again for the reviewer
RERUN_OUTPUT_CHARS = 2500
REFRESH_SECONDS = 300  # all of finish's reruns together; what does not fit stays stale
REFUSAL_OUTPUT_CHARS = 1500  # of each failed rerun, in the refusal the model reads
VERIFIED, UNVERIFIED, FAILING, NOT_APPLICABLE = "verified", "unverified", "failing", "n/a"
PAGE_EXPRESSION_CHARS = 80  # of each expression in a page check's name
PAGE_PASSED, PAGE_FAILED = (PAGE_CHECK.format(outcome=said) for said in ("PASSED", "FAILED"))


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


def _words(group: list[Word]) -> list[str]:
    """The group's words up to its first operator (a redirect), without leading VAR=value assignments."""
    words = []
    for word in group:
        if word.operator:
            if word.value[:1] in "<>" and words and words[-1].isdigit():
                words.pop()  # the 2 of 2>&1
            break
        words.append(word.value)
    while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
        words.pop(0)
    return words


PROBES = {"--version", "-V", "--help"}  # `pytest --version` asks what is installed; it checks nothing


def _is_check(words: list[str]) -> bool:
    if not words or PROBES & set(words[1:]):
        return False
    name = command_name([Word(w, w) for w in words])
    rest = words[1:]
    if name in RUNNERS:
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


def _find_check(command: str) -> tuple[str, bool] | None:
    """The check *command* runs, and whether the command's exit code is the check's own.

    It is not when the check is piped (``| tail``: the code is tail's) or followed by ``;`` or ``||`` and
    more commands (the code is theirs). After ``&&`` a failure still shows, so that one is taken as its own.
    """
    prefix: list[str] = []
    groups = shell_commands(command)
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
            return " && ".join([*prefix, " ".join(_quote(w) for w in words)]), own
    return None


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
                     r"|\bmanage\.py\s+runserver\b|^\s*(nohup|setsid|start)\b", re.I)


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

    def observe(self, tool: str, args: dict, output: str, is_error: bool, step: int = 0,
                ws: Workspace | None = None) -> Check | None:
        """Record a tool's check, including recoveries whose count another failure could hide."""
        failing = {c.command for c in self.unresolved()}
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
        target, own = "", True
        if tool == "RunTests":  # it never pipes: its exit code is the tests'
            command = str(args.get("command") or "")
            target = "" if command else str(args.get("target") or "")
            key = command or ("RunTests " + target).strip()
        elif tool == "Bash":
            command = str(args.get("command") or "")
            # A command the plan names as a step's check is one by that, whatever it runs (`python -c ...`).
            declared = (" ".join(command.split()), True) if " ".join(command.split()) in self.declared else None
            key, own = _find_check(command) or declared or ("", True)
            self._observe_declared(command, key, output, ws=ws)
        elif tool == "ViewPage":
            return self._observe_page(args, output)
        else:
            return None
        if not key:
            return None
        if "[stopped by the user]" in output or (is_error and tool == "RunTests" and "could not detect" in output):
            return None
        echoed = bool(ECHOED_STATUS.search(command)) and bool(PRINTED_EXIT.search(output))
        code = outcome(command, output)
        timed_out = "[timed out after" in output or "TIMED OUT" in output
        if (code is None and not timed_out) or code == NOT_FOUND or tool_missing(key, output):
            return None  # refused, no verdict to record, or the command does not exist here
        earlier = self._checks.pop(key, None)  # popped: the dict keeps the most recently run last
        passed = (code == 0 and not timed_out) if own or echoed or timed_out else None
        script_missing = (ws is not None and _missing_script(key, ws) is not None) or (
            passed is False and _MISSING_SCRIPT_OUTPUT.search(output) is not None)
        premise_existed = bool(passed is True or (earlier and earlier.premise_existed) or not script_missing)
        bg_ports = self._active_bg_ports() | (earlier.bg_ports if earlier else frozenset())
        check = Check(key, passed=passed, exit_code=code if passed is not None else None,
                      runs=earlier.runs + 1 if earlier else 1, target=target, writes=self.writes,
                      premise_existed=premise_existed, bg_ports=bg_ports)
        self._checks[key] = check
        return check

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
                    if word.value[:1] in "<>" and words and words[-1].value.isdigit():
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
        """
        if check.passed is not False:
            return False
        if check.args is not None:
            served = str((check.args or {}).get("url") or "").lower().startswith(("http://", "https://"))
            return self.stale(check) or (check.by == "program" and served)
        return bool(check.unrepeatable_reason) and (self.stale(check) or check.by == "program")

    def unrepeatable_reason(self, check: Check) -> str:
        """Why *check* could not be repeated on the current files, or ``""``."""
        if check.unrepeatable_reason:
            return check.unrepeatable_reason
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
        earlier = self._checks.pop(key, None)
        said = f"TIMED OUT after {RERUN_TIMEOUT}s" if status == "timeout" else "PASSED" if code == 0 else "FAILED"
        script_missing = _missing_script(key, ws) is not None or (
            said != "PASSED" and _MISSING_SCRIPT_OUTPUT.search(output) is not None)
        premise_existed = bool(said == "PASSED" or (earlier and earlier.premise_existed) or not script_missing)
        bg_ports = self._active_bg_ports() | (earlier.bg_ports if earlier else frozenset())
        check = Check(key, passed=said == "PASSED", exit_code=code, runs=earlier.runs + 1 if earlier else 1,
                      writes=self.writes, by="program",
                      output=f"$ {command}\n[{said} · exit code {code}]\n"
                             f"{truncate_middle(output.rstrip(), RERUN_OUTPUT_CHARS) or '(no output)'}",
                      premise_existed=premise_existed, bg_ports=bg_ports)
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
        if status != "timeout" and code != 0:
            stopped_port = self._stopped_server_port(check, command, output, code)
            if stopped_port is not None:
                info = self._stopped_ports[stopped_port]
                check.unrepeatable_reason = f"temporary server on localhost:{stopped_port} ({info}) was stopped"
                return False
        said = f"TIMED OUT after {timeout:.0f}s" if status == "timeout" else "PASSED" if code == 0 else "FAILED"
        check.passed, check.exit_code = said == "PASSED", code
        check.runs, check.writes, check.by = check.runs + 1, self.writes, "program"
        check.unrepeatable_reason = ""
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
        said = "PASSED" if check.passed else "FAILED"
        body = output.lstrip().split("\n", 1)[-1].strip()
        check.output = f"$ {check.command}\n[{said}]\n{truncate_middle(body, RERUN_OUTPUT_CHARS) or '(no output)'}"
        return True

    def refresh(self, ws: Workspace, stop_event: threading.Event | None = None,
                first: tuple[str, ...] = (), step: int = 0) -> list[Check]:
        """Before finish(success=true): run again the checks whose result predates the latest write.

        *first*: the checks of the plan's steps. When more are due than are run, those are run before others.

        Each is a command the author ran itself, so it has been through the command guard. The latest
        ``MAX_RERUNS`` of them, each within ``RERUN_TIMEOUT`` and all within ``REFRESH_SECONDS``; the rest
        stay as they were. A stale failure is run as well: the author may have fixed it since, and asking
        it to run the check costs a step. So is a check whose outcome a pipe or a `|| true` hid, stale or
        not: measured on a cloud model, 9 of 10 tasks left unverified were left so by one of those
        (`ruff check . || true`, `pytest -q | tail -2; echo ...`), and run plainly it has an answer. A check
        that failed on the files as they are is not run again (nothing changed). Returns the checks it ran.
        """
        if not self.enabled:
            return []
        failing = {c.command for c in self.unresolved()}
        due = [c for c in self._checks.values() if c.passed is None or self.stale(c)]
        if len(due) > MAX_RERUNS and first:  # stable: the plan's checks last, so the cut keeps them
            due.sort(key=lambda c: any(covers(self.spelled(c), wanted, ws.root) for wanted in first))
        due = due[-MAX_RERUNS:]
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
