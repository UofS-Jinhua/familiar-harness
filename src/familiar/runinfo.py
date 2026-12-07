"""What a run was made with, recorded with its task so a result can be traced to the harness that made it.

A transcript alone does not say which version of Familiar ran it: the code moves on, and the system
prompt and tool schemas with it. Each task_start carries ``harness``: the version, the checkout's
commit (with ``+dirty`` when it had uncommitted changes), and hashes of the system prompt and of the tool
schemas the model was given -- enough to tell two runs apart, or to find the commit to check out. No
paths, keys or host names.
"""

import functools
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from familiar import __version__
from familiar.worktree import git

CHECKOUT = Path(__file__).resolve().parents[2]


@functools.cache
def revision() -> str:
    """The checkout's short commit, ``+dirty`` when tracked files have changed; ``""`` for an installed wheel."""
    if not (CHECKOUT / "pyproject.toml").is_file() or not (CHECKOUT / ".git").exists():
        return ""
    try:
        head = git.git("rev-parse", "--short=12", "HEAD", cwd=CHECKOUT, check=False, timeout=10)
        dirty = git.git("status", "--porcelain", "--untracked-files=no", cwd=CHECKOUT, check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if head.returncode != 0:
        return ""
    return head.stdout.strip() + ("+dirty" if dirty.stdout.strip() else "")


def digest(value: Any) -> str:
    """A short, stable hash of text or of JSON-able data."""
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def harness(system_prompt: str, schemas: list[dict[str, Any]], rules: str = "", *,
            enabled: list[str] | None = None) -> dict[str, str | list[str] | None]:
    """The ``harness`` field of task_start, with the rules setting and enabled names when *rules* is nonempty."""
    found: dict[str, str | list[str] | None] = {
        "version": __version__, "revision": revision(), "prompt": digest(system_prompt), "tools": digest(schemas),
    }
    if rules:
        found["rules"] = rules
        found["rules_enabled"] = enabled
    return found
