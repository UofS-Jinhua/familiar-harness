"""The Bash tool.

On Windows commands run in Git for Windows' bash. ``shutil.which("bash")``
is deliberately not used: it usually finds the WSL launcher in System32,
which would run the command in a different operating system.
"""

import errno
import fnmatch
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urlsplit

from familiar.procutil import Running, kill_tree, new_group
from familiar.tools.base import Tool, ToolError
from familiar.tools.shell_syntax import Word, command_name, path_words, shell_commands, shell_words
from familiar.tools.workspace import Workspace

# (what, reason, kind="command") -> allowed. Another kind ("paid_web") is a question the server asks once
# per task: the first answer stands for the task and its sub-agents.
Approver = Callable[..., bool | None]  # None only for an unanswered step-extension request
EXTEND_TIMEOUT = 60
OutputCallback = Callable[[str], None]

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 1800
MAX_OUTPUT_CHARS = 8000

_MSYS_DRIVE = re.compile(r"^/([a-zA-Z])(/.*)?$")
_RISKY = [
    (re.compile(r"\bgit\s+push\b"), "pushes to a remote"),
    (re.compile(r"\bgit\s+(switch|rebase|merge)(?![-\w])"), "switches, rebases or merges branches"),
    (re.compile(r"\bgit\s+reset\s+--hard\b"), "discards commits or changes (git reset --hard)"),
    (re.compile(r"\bgit\s+clean\s+-\w*f"), "deletes untracked files (git clean)"),
    (re.compile(r"\bgit\s+branch\s+-D\b"), "force-deletes a branch"),
    (re.compile(r"\bgit\s+(checkout|restore)\s+(--\s|\.)"), "discards working-tree changes"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(ba|z)?sh\b"), "pipes a download into a shell"),
    (re.compile(r"\b(shutdown|reboot|mkfs|diskpart)\b"), "is a system command"),
    # Measured: to stop the http.server it had started, a model ran `taskkill //F //IM python.exe` and then
    # killed every pid `ps | grep python` listed. That ended every Python program on the machine, two other
    # runs of Familiar among them. A pid, or `pkill -f` with the command's own text, stops just the one.
    (re.compile(r"\btaskkill\b[^;&|]*[/-]+im\b", re.IGNORECASE), "ends every process of a program (taskkill /IM)"),
    (re.compile(r"\bkillall\b"), "ends every process of a program (killall)"),
]
# Looked for in the command as written: the pieces sit in a substitution or across a pipe, which the
# per-command words above do not keep together.
_RISKY_AS_WRITTEN = [
    (re.compile(r"\$\(\s*ps\b[^)]*\)[^\n]*\bkill\b|\bps\b[^;&\n]*\|[^;&\n]*\bxargs\b[^;&|\n]*\bkill\b"),
     "ends the processes a ps listing matches"),
]
# CMD's null device, which models write out of habit ("2>nul", ">NUL 2>&1"). In bash it is an ordinary file
# name: the command leaves a file called nul in the project, which Windows programs cannot open or delete
# (the name means the device to them) and which makes git for Windows fail "add -A" outright.
_NUL_REDIRECT = re.compile(r"(&|\d*)(>>?)[ \t]*nul(?![\w.:/\\-])", re.IGNORECASE)
NUL_NOTE = "[note: in bash `nul` is a file name, not the null device; this ran with /dev/null instead]"
# H34: a command that leaves something running is numbered, and this form, alone in a Bash call, stops it.
# Measured: to stop the uvicorn it had started, a model looked for its pid with netstat, ps and taskkill /IM,
# and ended Familiar itself.
STOP_BACKGROUND = re.compile(r"\s*stop-background(?:\s+#?(\d+))?\s*")
LEFT_RUNNING = ("[left running in the background as #{number} ({pids}): stop it and everything it started "
                "with the Bash command `stop-background {number}`; the task stops it when it ends]")


def find_bash() -> str:
    """Return the bash executable to use; raise ``ToolError`` if none is found."""
    if sys.platform != "win32":
        return shutil.which("bash") or "/bin/sh"
    candidates = []
    git = shutil.which("git")
    if git:
        for parent in Path(git).resolve().parents:
            if (parent / "usr" / "bin").is_dir():
                candidates.append(parent / "bin" / "bash.exe")
                break
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
        if base:
            candidates.append(Path(base) / "Git" / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise ToolError("Git Bash was not found. Install Git for Windows (https://git-scm.com/download/win).")


def _is_link(path: Path) -> bool:
    """Whether *path* is a symlink or a junction. A name longer than the system allows is neither: no such
    entry can exist, and lstat raises ENAMETOOLONG instead of answering (Linux; Windows answers False). A
    quoted ``python -c`` script or a long ``pytest -k`` expression reaches the guard as one such word."""
    try:
        return path.is_symlink() or getattr(path, "is_junction", lambda: False)()
    except OSError as error:
        if error.errno == errno.ENAMETOOLONG:
            return False
        raise


def _cd_target(target: str, cwd: Path) -> Path | None:
    """Resolve a ``cd`` argument the way bash would, or ``None`` if it depends on variables."""
    home = Path.home()
    if target in ("~", "$HOME", "${HOME}"):
        return home
    for prefix in ("~/", "$HOME/", "${HOME}/"):
        if target.startswith(prefix):
            return (home / target[len(prefix):]).resolve()
    if "$" in target or "`" in target:
        return None
    if sys.platform == "win32":
        match = _MSYS_DRIVE.match(target)
        if match:
            return Path(f"{match.group(1)}:{match.group(2) or '/'}").resolve()
        if target.startswith("/"):
            return Path("/msys-root") / target.lstrip("/")  # e.g. /tmp: outside any Windows project
    path = Path(target)
    return (path if path.is_absolute() else cwd / path).resolve()


def leaves_workspace(command: str, root: Path) -> str | None:
    """Return the first ``cd``/``pushd`` target in *command* that leaves *root*, if any."""
    cwd = root
    for group in shell_commands(command):
        tokens = [word.value for word in group]
        if not tokens or tokens[0] not in ("cd", "pushd"):
            continue
        target = tokens[1] if len(tokens) > 1 else "~"
        if target == "-":
            continue
        dest = _cd_target(target, cwd)
        if dest is None:
            continue
        if dest != root and root not in dest.parents:
            return target
        cwd = dest
    return None


def _rm_is_risky(command: str) -> bool:
    for group in shell_commands(command):
        tokens = [word.value for word in group]
        if not tokens or tokens[0] != "rm":
            continue
        flags = "".join(t[1:] for t in tokens[1:] if t.startswith("-") and not t.startswith("--"))
        recursive = "r" in flags.lower() or "--recursive" in tokens
        forced = "f" in flags or "--force" in tokens
        targets = [t for t in tokens[1:] if not t.startswith("-")]
        scratch_only = targets and all(t.removeprefix("./").startswith("tmp/") or t in ("tmp", "./tmp") for t in targets)
        if recursive and forced and not scratch_only:
            return True
    return False


def risk_of(command: str) -> str | None:
    """Return why *command* needs user approval, or ``None`` if it may run directly."""
    executable_text = " ".join(" ".join(w.value for w in path_words(group)) + " " + group[-1].separator
                               for group in shell_commands(command))
    for pattern, reason in _RISKY:
        if pattern.search(executable_text):
            return reason
    for pattern, reason in _RISKY_AS_WRITTEN:
        if pattern.search(command):
            return reason
    if _rm_is_risky(command):
        return "recursively force-deletes files"
    return None


def egress_reason(command: str) -> str | None:
    """A literal data-sending or credential-reading command (H11), not a sandbox."""
    written = command.replace("\\", "/").lower()
    for path in (".ssh/", ".aws/", ".netrc", "_netrc", ".git-credentials", ".config/gh/",
                 ".docker/config.json", ".npmrc", ".pypirc", ".kube/config"):
        if path in written:
            return f"reads credentials ({path})"
    for group in shell_commands(command):
        name = command_name(group)
        program = next(i for i, word in enumerate(group) if command_name([word]) == name)
        args = [w.value for w in group[program + 1:] if not w.operator]
        if name in ("scp", "sftp", "ssh", "nc", "ncat", "netcat", "socat", "telnet"):
            return f"sends data ({name})"
        if name == "rsync" and any(re.match(r"^[^/:]+:", arg) and not re.match(r"^[A-Za-z]:", arg)
                                   for arg in args if not arg.startswith("-")):
            return "sends data (rsync remote operand)"
        if name == "git" and args[:1] in (["push"], ["send-email"]):
            return f"sends data (git {args[0]})"
        if name == "git" and args[:2] == ["credential", "fill"]:
            return "reads credentials (git credential fill)"
        if name == "gh" and args[:2] == ["auth", "token"]:
            return "reads credentials (gh auth token)"
        if name in ("printenv", "env") and not args:
            return f"reads credentials ({name})"
        for index, arg in enumerate(args):
            option, _, value = arg.partition("=")
            following = value or (args[index + 1] if index + 1 < len(args) else "")
            if name == "curl":
                if (option.startswith(("--data", "--form")) or option in ("--json", "--upload-file")
                        or (not arg.startswith("--") and arg.startswith(("-d", "-F", "-T")))):
                    return f"sends data (curl {option})"
                method = arg[2:] if arg.startswith("-X") and len(arg) > 2 else following
                if (option in ("-X", "--request") or arg.startswith("-X")) and method.upper() in ("POST", "PUT", "PATCH"):
                    return f"sends data (curl {method.upper()})"
            elif name == "wget":
                if option in ("--post-data", "--post-file", "--body-data", "--body-file"):
                    return f"sends data (wget {option})"
                if option == "--method" and following.upper() in ("POST", "PUT", "PATCH"):
                    return f"sends data (wget {following.upper()})"
            elif name in ("invoke-webrequest", "invoke-restmethod", "iwr", "irm"):
                option = option.lower()
                if option in ("-body", "-infile") or (option == "-method" and following.lower() in ("post", "put", "patch")):
                    return f"sends data ({name} {option})"
    return None


def null_redirects(command: str) -> str:
    """Rewrite actual unquoted ``nul`` redirects, preserving comments and here-documents."""
    words = shell_words(command)
    ends = {word.start + len(word.source) for previous, word in zip(words, words[1:])
            if previous.operator and previous.value in (">", ">>", "&>", "&>>")
            and word.source.lower() == "nul"}
    return _NUL_REDIRECT.sub(
        lambda m: f"{m.group(1)}{m.group(2)}/dev/null" if m.end() in ends else m.group(0), command)


def command_env(ws: Workspace) -> dict[str, str]:
    """Environment for commands: the project's venv first, never Familiar's own venv or model keys."""
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    for name in ws.hidden_env:  # model API keys: the agent must not be able to read them out
        env.pop(name, None)
    own_prefix = Path(sys.prefix).resolve() if sys.prefix != sys.base_prefix else None
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    if own_prefix is not None:
        parts = [p for p in parts if own_prefix not in Path(p).resolve().parents]
    venv = ws.venv()
    if venv is not None:
        parts.insert(0, str(venv / ("Scripts" if sys.platform == "win32" else "bin")))
        env["VIRTUAL_ENV"] = str(venv)
    env["PATH"] = os.pathsep.join(parts)
    env.update(
        LC_ALL="C.UTF-8",
        LANG="C.UTF-8",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        GIT_PAGER="cat",
        PAGER="cat",
        GIT_TERMINAL_PROMPT="0",
        FAMILIAR_WORKDIR=str(ws.root),
    )
    env.update(ws.background.labels)  # which task started it: processes.py lists and stops by these
    return env


def _path_forms(path: Path) -> list[str]:
    """Spellings of *path* a command may use, normalized to lower case with forward slashes."""
    text = str(path).replace("\\", "/").rstrip("/").lower()
    forms = [text]
    if len(text) > 2 and text[1] == ":":
        forms.append(f"/{text[0]}{text[2:]}")  # Git Bash: C:/x -> /c/x
    return forms


def names_protected_path(command: str, ws: Workspace) -> Path | None:
    """Return a protected directory that *command* names outside the workspace, if any.

    In a worktree, the main checkout contains the worktree itself, so a
    mention is allowed when it continues into the workspace root.
    """
    text = command.replace("\\", "/").lower()
    allowed = _path_forms(ws.root)
    for protected in ws.protected_roots:
        for form in _path_forms(protected):
            start = text.find(form)
            while start != -1:
                if not any(text.startswith(ok, start) for ok in allowed):
                    return protected
                start = text.find(form, start + 1)
    return None


def truncate_middle(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Keep the head and tail of long output; the middle is rarely what matters."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[... {len(text) - 2 * half} characters omitted ...]\n{text[-half:]}"


def run_command(
    command: str,
    ws: Workspace,
    timeout: float,
    on_output: OutputCallback | None = None,
    stop_event: threading.Event | None = None,
    number: bool = False,
) -> tuple[str, int | None, str]:
    """Run *command* in bash inside the workspace root.

    With *number*, what the command leaves running is numbered and the output says how to stop it (H34).

    Returns:
        ``(output, exit_code, status)`` where status is ``"ok"``, ``"timeout"`` or ``"stopped"``.
    """
    # Its own process group, so a timeout or Stop kills the whole tree -- and so that whatever the
    # command leaves running in the background can be stopped when the task ends.
    process = subprocess.Popen(
        [find_bash(), "-c", null_redirects(command)],
        cwd=ws.root,
        env=command_env(ws),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **new_group(),
    )
    handle = ws.background.adopt(process)
    chunks: list[str] = []

    def pump() -> None:
        assert process.stdout is not None
        for raw in iter(process.stdout.readline, b""):
            text = raw.decode("utf-8", "replace").replace("\r\n", "\n")
            chunks.append(text)
            if on_output is not None:
                on_output(text)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    status = "ok"
    while True:
        try:
            process.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if stop_event is not None and stop_event.is_set():
                status = "stopped"
            elif time.monotonic() > deadline:
                status = "timeout"
            else:
                continue
            kill_tree(process)
            break
    # A background child may keep the pipe open; do not wait for it forever.
    reader.join(timeout=5)
    output = "".join(chunks)
    left = ws.background.settle(handle, command, number=number and status == "ok")
    if left is not None:
        output = output.rstrip("\n") + "\n" + LEFT_RUNNING.format(number=left.number, pids=_pids(left))
    return output, process.returncode, status


def _pids(running: Running) -> str:
    if sys.platform != "win32":
        return f"process group {running.handle}"
    known = [str(pid) for pid in running.pids if pid]
    return ("pid " if len(known) == 1 else "pids ") + ", ".join(known) if known else f"{len(running.pids)} process(es)"


def stop_background(command: str, ws: Workspace) -> str | None:
    """``stop-background N`` (alone in the call): stop what command #N left running. None for any other command."""
    match = STOP_BACKGROUND.fullmatch(command)
    if match is None:
        return None
    running = ws.background.running()
    listed = "; ".join(f"#{r.number} `{r.command[:80]}` ({_pids(r)})" for r in running) or "none"
    if match.group(1) is None:
        return f"Running in the background: {listed}.\n[exit code 0]"
    stopped = ws.background.stop_one(int(match.group(1)))
    if stopped is None:
        raise ToolError(f"no command #{match.group(1)} is running in the background. Running: {listed}.")
    return (f"stopped #{stopped.number} `{stopped.command[:80]}` and everything it started "
            f"({_pids(stopped)}).\n[exit code 0]")


def _own_process() -> tuple[set[str], str, str]:
    """Familiar's own program names (``python``, ``python3.13``), its command line and its pid, as text."""
    exe = Path(sys.executable)
    names = {p.name.lower().removesuffix(".exe") for p in (exe, exe.resolve())}
    return names, " ".join(getattr(sys, "orig_argv", [sys.executable, *sys.argv])), str(os.getpid())


def _matches(pattern: str, text: str) -> bool:
    try:
        return re.search(pattern, text) is not None
    except re.error:
        return pattern in text


def ends_familiar(command: str) -> str | None:
    """The part of *command* that would end Familiar's own process, read from the text alone (no command runs).

    Measured twice: to stop a server it had started, a model ran ``taskkill //F //IM python.exe``. The first
    time that ended two other runs of Familiar; the second time the run had ``-y`` (every risky command
    approved) and ended itself, so the task stayed "running" and its fix was never reviewed. Approval does not
    help here: the user approving a command does not mean they want the app they approve it in to end.
    """
    names, cmdline, pid = _own_process()
    for group in shell_commands(null_redirects(command)):
        tokens = [word.value for word in group]
        name = command_name(group)
        start = next((i for i, word in enumerate(group) if word.value.replace("\\", "/").rsplit("/", 1)[-1]
                      .lower().removesuffix(".exe") == name), 0)
        args = tokens[start + 1:]
        flags = [a.lstrip("/-").lower() for a in args]
        if name == "taskkill":
            for i, flag in enumerate(flags[:-1]):
                value = args[i + 1].strip("\"'").lower()
                if flag == "im" and any(fnmatch.fnmatch(n, value.removesuffix(".exe")) for n in names):
                    return " ".join(tokens[start:])
                if flag == "pid" and value == pid:
                    return " ".join(tokens[start:])
                if flag == "fi" and re.match(r"imagename\s+eq\s+", value) and any(
                        fnmatch.fnmatch(n, value.split()[-1].removesuffix(".exe")) for n in names):
                    return " ".join(tokens[start:])
        elif name == "killall":
            if any(a.lower().removesuffix(".exe") in names for a in args if not a.startswith("-")):
                return " ".join(tokens[start:])
        elif name == "pkill":
            patterns = [a for a in args if not a.startswith("-")]
            target = cmdline if any(f in ("f", "full") or a.startswith("-") and "f" in a[1:] and not a.startswith("--")
                                    for f, a in zip(flags, args)) else " ".join(names)
            if patterns and _matches(patterns[-1], target):
                return " ".join(tokens[start:])
        elif name == "kill":
            # `kill -9 -1` signals every process the user may; `kill <pid>` this one.
            targets = [a for a in args[1:] if a == "-1"] + [a for a in args if a == pid]
            if targets:
                return " ".join(tokens[start:])
        elif name in ("stop-process", "spps"):
            for i, flag in enumerate(flags[:-1]):
                value = args[i + 1].strip("\"'").lower()
                if flag in ("name", "processname") and any(fnmatch.fnmatch(n, value) for n in names):
                    return " ".join(tokens[start:])
                if flag == "id" and value == pid:
                    return " ".join(tokens[start:])
    return None


def _running_note(ws: Workspace) -> str:
    running = ws.background.running()
    if not running:
        return ""
    return (" This task's commands left these running; stop one with `stop-background N`: "
            + "; ".join(f"#{r.number} `{r.command[:80]}` ({_pids(r)})" for r in running) + ".")


def guard_command(command: str, ws: Workspace, approver: Approver | None, extra_reason: str = "") -> None:
    """Application-level approval heuristics, never an OS sandbox for arbitrary shell code."""
    ending = ends_familiar(command)
    if ending is not None:  # refused whatever the approver says, -y included
        raise ToolError(
            f"not run: `{ending}` would also end Familiar itself (it runs as {'/'.join(sorted(_own_process()[0]))}), "
            "and with it this task. Stop a program you started by its own pid (`kill <pid>`, or "
            "`taskkill //PID <pid> //F` on Windows; `netstat -ano` or `ps` shows the pid), or with "
            "`pkill -f` and text only its own command line has (for example the port)."
            + _running_note(ws)
        )
    protected = names_protected_path(command, ws)
    if protected is not None:
        raise ToolError(
            f"the command refers to {protected}, the user's own checkout. You work in an isolated copy at "
            f"{ws.root}; use relative paths instead."
        )
    escaped = outside_path(command, ws)
    reason = (f"leaves the working directory {ws.root} or accesses an outside path; "
              f"triggering command fragment: {escaped!r}; "
              "Bash is not an OS sandbox and this command can read or change files outside it"
              if escaped is not None else risk_of(command))
    if extra_reason:
        reason = f"{reason}; {extra_reason}" if reason else extra_reason
    if reason is not None and (approver is None or not approver(command, reason)):
        raise ToolError(f"the user did not approve this command because it {reason}.")


_PLAIN_PATH = re.compile(r"[A-Za-z0-9._/-]+")


def _lone_venv_python(groups: list[list[Word]], ws: Workspace) -> bool:
    """Whether a command is nothing but one simple command run by the Python of a venv inside the workspace.

    On POSIX a venv's ``bin/python`` is a link to the interpreter it was made from, which lies outside the
    project, so resolving it looked like leaving the folder, and the program, which has nobody to ask, never
    ran a check that named it (measured on Linux: every program run of ``.venv/bin/python check.py`` was
    skipped). Only this one shape is let through: a single simple command with no operator (no pipe,
    redirection, list, group or here-document) whose first word, written without quotes, is that Python.
    Finding the program in any other shape means reading shell grammar the way bash does, and four rounds of
    review each found another place where these words and bash disagreed. The caller has already refused
    any operator word, ``$``, backquotes, backslashes, carriage returns and ``[[``. The first word may hold
    only letters, digits and ``._/-``: bash expands braces and globs before it picks the program, so
    ``.venv/bin/python{,3}`` or ``pytho[n]`` would be checked as one file and run as another.
    """
    if len(groups) != 1 or not groups[0]:
        return False
    first = groups[0][0]
    if first.source != first.value or not _PLAIN_PATH.fullmatch(first.value) or ".." in first.value.split("/"):
        return False
    written = Path(first.value) if Path(first.value).is_absolute() else ws.root / first.value
    if not (ws.root in written.parents and written.name.lower().startswith("python")):
        return False
    folder = written.parent.resolve()  # the bin folder as the system finds it, links followed
    venv = folder.parent
    config = venv / "pyvenv.cfg"
    interpreter = folder / written.name
    if folder.name != "bin" or not config.is_file() or not interpreter.is_file():
        return False
    if not all(ws.contains(p) for p in (folder, venv, config)):
        return False
    return interpreter.resolve().name.lower().startswith("python")


def outside_path(command: str, ws: Workspace) -> str | None:
    """Spot literal path operands and redirects, including links and explicit nested shells.

    Variables, generated paths and programs' own I/O cannot be decided by a command-text guard.
    Here-document bodies, comments and code/text operands are not path operands.
    Never execute a command to discover a path.
    """
    cwd = ws.root
    groups = shell_commands(null_redirects(command))
    lone = (not any(c in command for c in "$`\\\r") and "[[" not in command
            and not any(word.operator for word in shell_words(command)) and _lone_venv_python(groups, ws))
    for group in groups:
        tokens = [word.value for word in group]
        for word in path_words(group):
            if lone and word is group[0]:
                continue
            token = word.value.replace("\\", "/")
            candidate = token.split("=", 1)[-1] if "=" in token else token
            if sys.platform == "win32" and command_name(group) == "taskkill" and candidate.upper() in (
                "//F", "//T", "//PID", "//IM", "//FI", "//S", "//U", "//P", "//?"
            ):
                continue  # Git Bash spells native Windows switches this way to prevent MSYS path conversion.
            drive_path = sys.platform == "win32" and re.match(r"^[A-Za-z]:/", candidate)
            if not drive_path and re.match(r"^[A-Za-z][\w+.-]*://", candidate):
                if not candidate.lower().startswith("file://"):
                    continue
                url = urlsplit(candidate)
                candidate = unquote(f"//{url.netloc}{url.path}" if url.netloc else url.path)
                if sys.platform == "win32" and re.match(r"^/[A-Za-z]:/", candidate):
                    candidate = candidate[1:]
            if candidate in ("/dev/null", "//") or candidate.startswith("-"):
                continue
            if "/" not in candidate and candidate not in ("..", "~") and not _is_link(cwd / candidate):
                continue
            dest = _cd_target(candidate, cwd)
            if dest is not None and not ws.contains(dest):
                return word.source
        if tokens and tokens[0] in ("cd", "pushd"):
            target = next((t for t in tokens[1:] if not t.startswith("-")), "~")
            dest = _cd_target(target, cwd)
            if dest is not None:
                if not ws.contains(dest):
                    return next((w.source for w in group if w.value == target), target)
                cwd = dest
    return None


def make_bash_tool(
    ws: Workspace,
    approver: Approver | None = None,
    on_output: OutputCallback | None = None,
    stop_event: threading.Event | None = None,
    *,
    preapproved: Callable[[], bool] = lambda: False,
) -> Tool:
    """Return the Bash tool bound to *ws*."""

    def bash(command: str, timeout: int = DEFAULT_TIMEOUT) -> str:
        stopped = stop_background(command, ws)
        if stopped is not None:
            return stopped
        if not preapproved():  # the before_tool rule already asked for both reasons in one approval
            guard_command(command, ws, approver)
        timeout = min(max(1, timeout), MAX_TIMEOUT)
        output, code, status = run_command(command, ws, timeout, on_output, stop_event, number=True)
        output = truncate_middle(output.rstrip("\n")) or "(no output)"
        if null_redirects(command) != command:  # say so, or the model keeps writing it
            output += f"\n{NUL_NOTE}"
        if status == "timeout":
            return f"{output}\n[timed out after {timeout}s and was killed; use a larger timeout or run it in the background]"
        if status == "stopped":
            return f"{output}\n[stopped by the user]"
        return f"{output}\n[exit code {code}]"

    return Tool(
        "Bash",
        "Run a shell command with bash (Git Bash on Windows) in the working directory. Use it for tests, "
        "git, builds and package managers, not for reading or editing files. Output is truncated to "
        f"{MAX_OUTPUT_CHARS} characters (head and tail) already, so do not pipe through head or tail: that "
        "hides the command's exit code. A command that leaves something running in the background (a server "
        "started with `&`) is given a number; `stop-background N` stops it and what it started. This is not an OS sandbox: obvious outside paths "
        "require user approval, but variables, scripts and child programs can escape those heuristics.",
        {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer", "description": f"Seconds before the command is killed (default {DEFAULT_TIMEOUT})."},
            },
            "required": ["command"],
        },
        bash,
    )
