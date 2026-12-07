"""What is plainly wrong with the file the agent just wrote, said in the same step (docs/harness-plan.md H4).

``diagnose`` looks at that one file only and at nothing the project would have to run: Python is parsed
(never compiled to disk, never imported), JSON / TOML / YAML are parsed in this process, JavaScript goes
through ``node --check``, and the project's own ruff runs on the file when the project configures it and has
it installed. A file it has no quick check for (TypeScript needs the whole project: that is the lint gate's,
H6) gets nothing, and so does a file without a problem: silence means "nothing found", so the result of a
good edit stays one line. Everything is bounded: ``TIMEOUT`` seconds a child process, ``LIMIT`` characters.

When in doubt it says nothing. A false alarm sends a small model off to "fix" a correct file, which costs
more than a missed error does: the tests still catch that one.
"""

import ast
import json
import re
import shutil
import subprocess
import sys
import tomllib
import warnings
from pathlib import Path

import yaml

from familiar.config import env
from familiar.procutil import quiet
from familiar.tools.workspace import Workspace, decode

DIAGNOSTICS_ENV = "FAMILIAR_DIAGNOSTICS"  # off: no diagnostics (a project whose linter is too loud)
TIMEOUT = 5.0  # seconds, each child process
LIMIT = 600  # characters of diagnostics per edit
MAX_BYTES = 256_000  # nobody writes a larger file by hand; parsing one could take long
RUFF_HEADER = "ruff check (the project's linter) on this file:"
PYTHON_SUFFIXES = (".py", ".pyi")
NODE_SUFFIXES = (".js", ".mjs", ".cjs")
# JSON files that by convention allow comments and trailing commas: json.loads would cry wolf.
JSONC_NAMES = re.compile(r"^(tsconfig|jsconfig)(\..+)?\.json$|^\.eslintrc(\.json)?$|^devcontainer\.json$|"
                         r"^\.babelrc$|^(settings|launch|tasks|extensions|keybindings)\.json$|\.jsonc$|\.code-workspace$")
# What node --check says about a file that is fine for the tool that will really read it: ES modules in a
# package node takes for CommonJS, and JSX.
NODE_NOT_AN_ERROR = ("outside a module", "Unexpected token 'export'", "Unexpected token '<'", "import.meta")
PARSE_SCRIPT = (
    "import ast, sys, warnings\n"
    "warnings.simplefilter('ignore')\n"
    "path = sys.argv[1]\n"
    "try:\n"
    "    ast.parse(open(path, 'rb').read(), path)\n"
    "except SyntaxError as e:\n"
    "    print(f'{e.lineno or 0}:{e.offset or 0}: {type(e).__name__}: {e.msg}')\n"
    "    print('    ' + (e.text or '').rstrip())\n"
    "except Exception as e:\n"
    "    print(f'0:0: {type(e).__name__}: {e}')\n"
)


def enabled(setting: bool = True) -> bool:
    """On unless the ``edit_diagnostics`` setting (Settings → General, passed with each run) or the environment says off."""
    return setting and env(DIAGNOSTICS_ENV).strip().lower() not in ("off", "0", "false", "none")


def diagnose(ws: Workspace, path: Path) -> str:
    """The problems found in *path* alone, at most ``LIMIT`` characters; ``""`` when there is nothing to say."""
    suffix = path.suffix.lower()
    try:
        if path.stat().st_size > MAX_BYTES:
            return ""
        if suffix in PYTHON_SUFFIXES:
            found = _python(ws, path) or _ruff(ws, path)
        elif suffix in NODE_SUFFIXES:
            found = _node(ws, path)
        elif suffix in (".json", ".toml", ".yaml", ".yml"):
            found = _data(ws, path, suffix)
        else:
            return ""
    except (OSError, subprocess.SubprocessError, RecursionError, MemoryError):
        return ""  # the check could not run: that is not a problem with the file
    found = found.strip()
    return found if len(found) <= LIMIT else found[:LIMIT].rstrip() + "\n[... more omitted ...]"


def _run(args: list[str], ws: Workspace) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=ws.root, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=TIMEOUT, stdin=subprocess.DEVNULL, **quiet())


def _venv_version(venv: Path) -> tuple[int, int] | None:
    """The Python version pyvenv.cfg records (read, not run)."""
    try:
        text = (venv / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = re.search(r"^version(?:_info)?\s*=\s*(\d+)\.(\d+)", text, re.MULTILINE)
    return (int(found.group(1)), int(found.group(2))) if found else None


def _python(ws: Workspace, path: Path) -> str:
    """A syntax error, as the project's Python sees the file.

    Parsed in this process when the project's virtualenv is the same Python version as ours or there is
    none (then the answer names our version: the project's may differ); otherwise by the virtualenv's
    interpreter, with ``-I -S`` so nothing of the project is imported. ``ast.parse``, not ``py_compile``:
    that would leave a ``__pycache__`` behind.
    """
    display = ws.display(path)
    venv = ws.venv()
    ours = sys.version_info[:2]
    python = ws.venv_program("python")
    if venv is not None and python is not None and _venv_version(venv) not in (ours, None):
        lines = _run([str(python), "-I", "-S", "-c", PARSE_SCRIPT, str(path)], ws).stdout.strip().splitlines()
        return f"{display}:{lines[0]}\n" + "\n".join(lines[1:]) if lines else ""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # an invalid escape is a warning, and would print to our stderr
            compile(path.read_bytes(), display, "exec", flags=ast.PyCF_ONLY_AST, dont_inherit=True)
        return ""
    except SyntaxError as e:
        found = f"{display}:{e.lineno or 0}:{e.offset or 0}: {type(e).__name__}: {e.msg}\n    {(e.text or '').rstrip()}"
    except ValueError as e:  # a null byte in the source
        found = f"{display}:0:0: {type(e).__name__}: {e}"
    if venv is None:
        found += f"\n(parsed as Python {ours[0]}.{ours[1]}; the project has no virtualenv, so its Python may differ)"
    return found


def _ruff(ws: Workspace, path: Path) -> str:
    """What the project's ruff says about this file, when the project configures ruff and has it installed."""
    from familiar.agent.checks import lint_command  # here: agent.checks imports the tools package

    ruff = ws.venv_program("ruff")
    if ruff is None or "ruff check" not in (lint_command(ws.root) or ""):
        return ""
    result = _run([str(ruff), "check", "--no-fix", "--no-cache", "--output-format", "concise", str(path)], ws)
    if result.returncode != 1:  # 0: clean; anything else: ruff could not run (an old version, a broken config)
        return ""
    lines = [line.replace(str(path), ws.display(path)) for line in result.stdout.strip().splitlines()]
    lines = [line for line in lines if not line.startswith(("[*]", "No fixes"))]
    return "\n".join([RUFF_HEADER, *lines]) if lines else ""


def _node(ws: Workspace, path: Path) -> str:
    node = shutil.which("node")
    if node is None:
        return ""
    result = _run([node, "--check", str(path)], ws)
    if result.returncode == 0:
        return ""
    lines = result.stderr.strip().splitlines()
    end = next((n for n, line in enumerate(lines) if line.startswith("SyntaxError")), None)
    if end is None or any(mark in lines[end] for mark in NODE_NOT_AN_ERROR):
        return ""
    return "\n".join(lines[:end + 1]).replace(str(path), ws.display(path))


def _data(ws: Workspace, path: Path, suffix: str) -> str:
    """A JSON, TOML or YAML file that does not parse (syntax only: YAML tags are not constructed)."""
    display = ws.display(path)
    text = decode(path.read_bytes())[0].lstrip("\ufeff")
    if "{{" in text or "{%" in text:  # a template: it parses once it is rendered
        return ""
    try:
        if suffix == ".json":
            if not JSONC_NAMES.search(path.name) and ".vscode" not in path.parts:
                json.loads(text)
        elif suffix == ".toml":
            tomllib.loads(text)
        else:
            for _ in yaml.parse(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
                pass
    except json.JSONDecodeError as e:
        return f"{display}:{e.lineno}:{e.colno}: invalid JSON: {e.msg}"
    except tomllib.TOMLDecodeError as e:
        return f"{display}: invalid TOML: {e}"
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f":{mark.line + 1}:{mark.column + 1}" if mark is not None else ""
        return f"{display}{where}: invalid YAML: {getattr(e, 'problem', None) or e}"
    return ""
