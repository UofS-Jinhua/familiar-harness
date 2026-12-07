"""Verifier scripts worth keeping (docs/harness-plan.md H24b).

A task that verified its work by writing a script and running it (a page driver, an API probe, a data round
trip) leaves that script in ``./tmp``, which the program deletes at the end of a task in the user's folder (H7),
or on a chat branch nobody merges. The next task writes it again. Here the program, not the model, picks the
latest such check that passed: a command that runs a file this task created with an interpreter. It is offered
as a ``verifier`` proposal carrying the script's text, so nothing has to be kept on disk until the user decides;
Keep makes it a project skill (``skills.add_verifier``) that later tasks see in their catalogue.
"""

import re
import shlex
from pathlib import Path, PurePosixPath

from familiar.agent import escapes
from familiar.agent.checks import Check
from familiar.memory import MAX_ITEM_CHARS, MemoryItem
from familiar.tools.base import ToolError
from familiar.tools.workspace import Workspace

INTERPRETERS = {"python", "python3", "py", "node", "bash", "sh", "deno", "bun", "tsx", "ts-node"}
SCRIPT_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".sh")
MAX_SCRIPT_CHARS = 20_000
MAX_COMMAND_CHARS = 500


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "check"


def proposal(ws: Workspace, checks: list[Check], created: set[str], task: str) -> MemoryItem | None:
    """The latest passing check that ran a script this task created, as a ``verifier`` proposal; else ``None``.

    *created* holds the display paths of the files the task created. A test file is not offered: it is already
    in the project's suite.
    """
    for check in reversed(checks):
        if check.passed is not True or check.by != "author" or check.args or len(check.command) > MAX_COMMAND_CHARS:
            continue
        try:
            words = shlex.split(check.command)
        except ValueError:
            continue
        if not words or Path(words[0]).name.lower().removesuffix(".exe") not in INTERPRETERS:
            continue
        script = next((word for word in words[1:] if not word.startswith("-")), None)
        if script is None or not script.lower().endswith(SCRIPT_SUFFIXES):
            continue
        try:
            path = ws.resolve(script)
        except (OSError, ValueError, RuntimeError, ToolError):
            continue
        relative = ws.display(path)
        if relative not in created or escapes.is_test(PurePosixPath(relative)) or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not text.strip() or len(text) > MAX_SCRIPT_CHARS:
            continue
        name = "verify-" + slug(re.sub(r"^(?:verify|check)[-_]", "", path.stem, flags=re.IGNORECASE))
        why = " ".join(task.split())[:120]
        return {"type": "verifier", "text": f"Checks the work of a task like: {why}"[:MAX_ITEM_CHARS],
                "scope": "project", "name": name, "file": path.name, "command": check.command,
                "script": text}
    return None
