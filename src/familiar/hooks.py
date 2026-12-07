"""User-configurable hooks (docs/harness-plan.md H12): the user's own rules, added without changing code.

Two files, both optional: ``hooks.yaml`` in Familiar's home (the user's, for every project) and
``.familiar/hooks.yaml`` in a project. Each names commands to run at four moments of a task:

* ``before_tool``: before a tool call; exit code 2 refuses the call and its stderr is the call's result.
* ``after_tool``: after a tool call; exit code 2 appends its stderr to the result.
* ``before_finish``: when the model finishes; exit code 2 refuses finish with its stderr.
* ``task_end``: once the task has ended; only recorded.

The command gets the moment as JSON on stdin and runs in the task's working folder with bash, as the Bash tool
does. Exit code 0 lets things through; any code but 0 and 2, or no exit within ``TIMEOUT`` seconds, is only
recorded. These are Claude Code's conventions, and the JSON carries its field names (``hook_event_name``,
``tool_name``, ``tool_input``, ``tool_response``, ``cwd``) beside Familiar's ``event``, so an existing hook
script works as it is. The files take Familiar's event names or Claude Code's (``PreToolUse`` and so on), and
an entry is either ``{matcher, command}`` or Claude Code's ``{matcher, hooks: [{type: command, command}]}``.

A project's hooks are code from the repository run on this machine, so they run only once the user has allowed
that file's exact contents (the same reason a skill is never synced back from a server, invariant 30). The
allowed digest is kept in ``trusted_hooks.json`` in Familiar's home; a changed file is asked about again, and
with nobody to ask (an unattended run) it does not run.
"""

import hashlib
import json
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from familiar.config import home_dir
from familiar.procutil import kill_tree, new_group
from familiar.tools.shell import command_env, find_bash
from familiar.tools.workspace import Workspace

EVENTS = ("before_tool", "after_tool", "before_finish", "task_end")
CLAUDE_NAMES = {"before_tool": "PreToolUse", "after_tool": "PostToolUse", "before_finish": "Stop",
                "task_end": "SessionEnd"}
_BY_NAME = {**{name: name for name in EVENTS}, **{claude: ours for ours, claude in CLAUDE_NAMES.items()}}
USER_FILE = "hooks.yaml"
PROJECT_FILE = Path(".familiar") / "hooks.yaml"
TRUST_FILE = "trusted_hooks.json"
TIMEOUT = 10  # seconds per command
REFUSE = 2  # the exit code that refuses
MAX_FEEDBACK = 2000  # characters of a refusing hook's stderr given to the model
MAX_RESPONSE = 20_000  # characters of a tool's result put in after_tool's JSON
BASH_SYNTAX_ERROR = re.compile(r"(?m)^\S*bash: -c: line \d+: syntax error")

_trust_lock = threading.Lock()


@dataclass
class Hook:
    """One command at one moment, for the tools its matcher names (``""``: all)."""

    event: str
    command: str
    matcher: str = ""
    source: str = "user"  # "user" or "project"

    def matches(self, tool: str) -> bool:
        # finish and the task's end name no tool: a matcher there is ignored, as Claude Code does for Stop. Measured
        # (H22): a model proposed a before_finish check with matcher "Write|Edit", which would never have run.
        if self.matcher in ("", "*") or self.event in ("before_finish", "task_end"):
            return True
        try:
            return re.fullmatch(self.matcher, tool) is not None
        except re.error:
            return self.matcher == tool


@dataclass
class Outcome:
    """How one command ended: its exit code (``None`` after a timeout or when it could not start) and stderr."""

    hook: Hook
    code: int | None
    stderr: str
    status: str = "ok"  # ok / timeout / error

    @property
    def refused(self) -> bool:
        return self.status == "ok" and self.code == REFUSE and not self.syntax_error

    @property
    def syntax_error(self) -> bool:
        """bash could not parse the command, which it reports with exit code 2, the code that refuses: such a hook
        would refuse every call with its own syntax error as the reason."""
        return self.code == REFUSE and BASH_SYNTAX_ERROR.search(self.stderr) is not None

    def describe(self) -> str:
        """One line for the record: what ran and how it ended."""
        how = {"timeout": f"did not finish in {TIMEOUT}s", "error": "could not start"}.get(
            self.status, f"exited {self.code}")
        first = next((line.strip() for line in self.stderr.splitlines() if line.strip()), "")
        return f"hook `{short(self.hook.command)}` ({self.hook.event}) {how}" + (f": {first[:200]}" if first else "")

    @property
    def broken(self) -> bool:
        """The command itself failed (timed out, could not start, or exited other than 0 and 2): it checked nothing."""
        return self.status != "ok" or self.code not in (0, REFUSE) or self.syntax_error

    def failure(self) -> str:
        """For a broken run: how it ended and the last line of stderr, which names the error (a traceback's
        first line does not)."""
        how = {"timeout": f"did not finish in {TIMEOUT}s", "error": "could not start"}.get(
            self.status, f"exited {self.code}")
        lines = [line.strip() for line in self.stderr.splitlines() if line.strip()]
        # bash's own syntax error is followed by the line it could not parse: name the error, not the line.
        last = next((line for line in lines if BASH_SYNTAX_ERROR.match(line)), "") if self.syntax_error else ""
        last = last or (lines[-1] if lines else "")
        return f"hook `{short(self.hook.command)}` ({self.hook.event}) {how}" + (f": {last[:200]}" if last else "")


def event_name(name: str) -> str | None:
    """Familiar's name for an event named either way (``PreToolUse`` is ``before_tool``); ``None`` if unknown."""
    return _BY_NAME.get(name)


def short(command: str, limit: int = 80) -> str:
    one = " ".join(command.split())
    return one if len(one) <= limit else one[: limit - 1] + "…"


def parse(text: str, source: str) -> list[Hook]:
    """The hooks in a file's text; raises ``ValueError`` saying what is wrong."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ValueError(f"not valid YAML ({error})") from None
    if data is None:
        return []
    if isinstance(data, dict) and isinstance(data.get("hooks"), dict) and len(data) == 1:
        data = data["hooks"]  # Claude Code's settings.json keeps them under "hooks"
    if not isinstance(data, dict):
        raise ValueError("expected a mapping from event names to lists of hooks")
    hooks: list[Hook] = []
    for name, entries in data.items():
        event = _BY_NAME.get(str(name))
        if event is None:
            raise ValueError(f"unknown event {name!r}; the events are {', '.join(EVENTS)}")
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise ValueError(f"{name}: expected a list of hooks")
        for entry in entries:
            if isinstance(entry, str):
                entry = {"command": entry}
            if not isinstance(entry, dict):
                raise ValueError(f"{name}: each hook is a mapping with a command")
            matcher = str(entry.get("matcher") or "")
            commands = ([entry] if "command" in entry else entry.get("hooks"))
            if not isinstance(commands, list) or not commands:
                raise ValueError(f"{name}: a hook needs a command")
            for item in commands:
                command = item.get("command") if isinstance(item, dict) else None
                if not isinstance(command, str) or not command.strip():
                    raise ValueError(f"{name}: a hook needs a command")
                hooks.append(Hook(event, command.strip(), matcher, source))
    return hooks


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _trust_path() -> Path:
    return home_dir() / TRUST_FILE


def _key(path: Path) -> str:
    return str(path.resolve()).casefold()


def trusted(path: Path, text: str) -> bool:
    """Whether the user allowed this project hooks file with exactly this text."""
    try:
        known = json.loads(_trust_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(known, dict) and known.get(_key(path)) == digest(text)


def trust(path: Path, text: str) -> None:
    """Remember that the user allowed this project hooks file with this text."""
    with _trust_lock:
        target = _trust_path()
        try:
            known = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            known = {}
        if not isinstance(known, dict):
            known = {}
        known[_key(path)] = digest(text)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(known, indent=2, sort_keys=True), encoding="utf-8")
        temporary.replace(target)


def run(hook: Hook, payload: dict[str, Any], ws: Workspace, project: Path) -> Outcome:
    """Run *hook* with *payload* on stdin in the workspace; a timeout ends the command and all it started."""
    env = command_env(ws)
    env["FAMILIAR_PROJECT_DIR"] = str(project)
    try:
        process = subprocess.Popen([find_bash(), "-c", hook.command], cwd=ws.root, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **new_group())
    except OSError as error:
        return Outcome(hook, None, str(error), "error")
    try:
        _, stderr = process.communicate(json.dumps(payload, ensure_ascii=False).encode("utf-8"), timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        kill_tree(process)
        try:
            _, stderr = process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError):
            stderr = b""
        return Outcome(hook, None, (stderr or b"").decode("utf-8", "replace"), "timeout")
    return Outcome(hook, process.returncode, (stderr or b"").decode("utf-8", "replace").replace("\r\n", "\n"))


def payload(event: str, cwd: Path, **fields: Any) -> dict[str, Any]:
    """The JSON a hook reads: Familiar's ``event`` and Claude Code's names for the same things."""
    return {"event": event, "hook_event_name": CLAUDE_NAMES[event], "cwd": str(cwd), **fields}


def feedback(outcome: Outcome) -> str:
    """What a refusing hook tells the model: its stderr, cut to ``MAX_FEEDBACK`` characters."""
    text = outcome.stderr.strip() or "(the hook gave no reason)"
    if len(text) > MAX_FEEDBACK:
        text = text[:MAX_FEEDBACK] + " […]"
    return text


class _Literal(str):
    """A command of several lines, written as a YAML block so it reads as the script it is."""


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(_Literal, lambda dumper, text: dumper.represent_scalar("tag:yaml.org,2002:str", text,
                                                                              style="|"))


# What a check is tried on before it is kept (H22): a call it should let through, for whichever of these tools
# its matcher names.
SAMPLE_CALLS = (("Write", {"file_path": "example.txt", "content": "example\n"}),
                ("Edit", {"file_path": "example.txt", "old_string": "a", "new_string": "b"}),
                ("Bash", {"command": "true"}), ("Read", {"file_path": "example.txt"}))


def trial(root: Path, hook: Hook) -> Outcome:
    """Run *hook* once, in the project, on an event it should let through. Only after the user's Keep: the
    command is the model's, shown to the user before they chose to keep it."""
    tool, tool_input = next(((name, given) for name, given in SAMPLE_CALLS if hook.matches(name)), SAMPLE_CALLS[-1])
    fields: dict[str, Any] = {
        "before_tool": {"tool_name": tool, "tool_input": tool_input},
        "after_tool": {"tool_name": tool, "tool_input": tool_input, "tool_response": "ok", "is_error": False},
        "before_finish": {"success": True, "summary": "Done."},
        "task_end": {"success": True, "verdict": "n/a", "reason": "finished", "summary": "Done."},
    }[hook.event]
    return run(hook, payload(hook.event, root, mode="code", **fields), Workspace(root), root)


def add_check(root: Path, event: str, matcher: str, script: str, why: str) -> Path:
    """Append a check the user kept from a task's proposal (H22) to the project's hooks file; return its path.

    The script goes into the file itself, not a file beside it: the user's allowing covers the file's text, so a
    script edited later is asked about again. The file is read and written back as YAML, so comments in it are
    lost; the entry keeps the reason as its own ``why`` key, which ``parse`` ignores. Writing the file is the user's
    Keep, so it counts as allowing it -- unless the file as it was had not been allowed, which Keep does not vouch
    for: then it is asked about at the next task as before.
    """
    path = root / PROJECT_FILE
    try:
        before = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        before = None
    data = (yaml.safe_load(before) if before else None) or {}
    holder = data["hooks"] if isinstance(data, dict) and isinstance(data.get("hooks"), dict) and len(data) == 1 else data
    if not isinstance(holder, dict):
        raise ValueError(f"{PROJECT_FILE.as_posix()} is not a mapping of events; add the check by hand")
    key = next((name for name in holder if _BY_NAME.get(str(name)) == event), event)
    entries = holder.get(key) or []
    if not isinstance(entries, list):
        raise ValueError(f"{PROJECT_FILE.as_posix()}: {key} is not a list; add the check by hand")
    entry: dict[str, Any] = {"matcher": matcher} if matcher else {}
    entry["command"] = _Literal(script.rstrip() + "\n") if "\n" in script.strip() else script.strip()
    entry["why"] = why
    holder[key] = [*entries, entry]
    text = yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=1000)
    parse(text, "project")  # what was written must load
    tried = trial(root, Hook(event, entry["command"], matcher, "project"))
    if tried.broken:  # measured: a model's script that is a syntax error on every run, so it never checks anything
        raise ValueError(f"the check was tried once on a harmless example and failed, so it was not kept: "
                         f"{tried.failure()}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if before is None or trusted(path, before):
        trust(path, text)
    return path
