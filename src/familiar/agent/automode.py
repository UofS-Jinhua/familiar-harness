"""Auto mode: before a task starts, the task's model picks research, code or project writing.

The mode decides the system prompt and the tools (``Agent``), and the system prompt must stay the
same for a whole task (docs/architecture.md, invariant 2). So the choice is made once, before the
first request, by one short request of its own: the task's text, the attachments' names, a count of
what the folder holds and the mode the chat's previous task ran in. Thinking is off and the answer is
one word, so it costs one small prompt (a few hundred tokens) on the model that will run the task.

The alternative, a tool the model calls on its first step to switch modes, would start every
research task with the code prompt and then throw that prefix away, and the switch could only take
effect at a session boundary anyway. When the request fails or the answer has no mode word, the
folder decides: a manuscript with continuity files means write; documents and no code means research.
"""

import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from familiar.attachments import Attachment
from familiar.models import make_client
from familiar.models.registry import Registry, RegistryError, effective_thinking, select_effort
from familiar.models.types import Cancelled, ModelError
from familiar.tools.workspace import is_venv_dir

logger = logging.getLogger(__name__)

# The modes a task can be asked for. Chat is a separate place and Ask the user's own choice: Auto never picks them.
CHOICES = ("auto", "code", "ask", "research", "write")

DOCUMENTS = frozenset({".pdf", ".docx", ".doc", ".epub", ".pptx", ".pptm"})
SOURCES = frozenset({
    ".py", ".ipynb", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".html", ".css", ".scss",
    ".java", ".kt", ".scala", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".swift",
    ".m", ".sh", ".ps1", ".bat", ".sql", ".r", ".jl", ".lua", ".dart", ".zig",
})
PROJECT_FILES = frozenset({
    "pyproject.toml", "setup.py", "requirements.txt", "package.json", "cargo.toml", "go.mod", "pom.xml",
    "build.gradle", "makefile", "cmakelists.txt", "gemfile", "composer.json",
})
SKIPPED_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build", "target", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".idea", ".vscode", ".next", ".la-attachments",
})
MAX_FILES = 3000  # stop counting after this many: the counts only need to say "mostly papers" or "a project"
MAX_EXAMPLES = 8
MAX_TASK_CHARS = 3000

PROMPT = """\
Decide how an agent should run the user's task below. There are three project modes:
- WRITE: creative or literary writing: stories, novels, chapters, poems, scripts, characters, world \
building, or editing/continuing a manuscript. It writes anywhere in the project and keeps an outline, \
summary and character table. Literary Markdown is WRITE, not code. A report answering papers is RESEARCH.
- RESEARCH: the user wants documents (papers or slides as PDF, Word or PowerPoint files) read, compared or summarized, or \
questions answered from them, with the answer, notes or a report written in prose. In this mode the \
agent reads each paper through a reader and may write only under notes/ and report/; it cannot \
change other files.
- CODE: writing, fixing, running, testing or explaining software, changing project configuration or \
documentation, processing data, setting things up, or general questions outside the other two modes.
When the task needs both (for example, implement the method a paper describes), choose CODE: \
research mode cannot change the project.

The task:
{task}

{context}

Reply with one word: WRITE, RESEARCH or CODE."""


@dataclass
class Survey:
    """What the folder holds, counted without reading any file."""

    documents: int = 0
    sources: int = 0
    other: int = 0
    project: bool = False  # a pyproject.toml, package.json, ... at the top
    notes: bool = False  # a notes/ or report/ folder: a research task ran here before
    manuscript: bool = False  # an outline and a continuity file, independent of the chapter folder name
    examples: tuple[str, ...] = ()  # some document names
    truncated: bool = False

    def line(self) -> str:
        if not (self.documents or self.sources or self.other):
            return "The folder is empty."
        more = "+" if self.truncated else ""
        parts = [f"{self.documents}{more} PDF, Word or PowerPoint documents", f"{self.sources}{more} source code files",
                 f"{self.other}{more} other files"]
        text = "The folder holds " + ", ".join(parts) + "."
        if self.project:
            text += " It has a project file (package.json, pyproject.toml or the like)."
        if self.notes:
            text += " It has a notes/ or report/ folder."
        if self.manuscript:
            text += " It has a manuscript outline and continuity files."
        if self.examples:
            text += " Documents: " + ", ".join(self.examples) + "."
        return text


@dataclass
class ModeChoice:
    """What Auto chose, and how: ``by`` is ``"model"``, or ``"folder"`` when the model gave no answer."""

    mode: str
    by: str
    model: str = ""
    elapsed: float = 0.0
    prompt_tokens: int = 0
    detail: str = ""  # the folder's survey, and why the model was not asked or not followed

    def to_event(self) -> dict:
        return {"by": self.by, "model": self.model, "elapsed": round(self.elapsed, 2),
                "prompt_tokens": self.prompt_tokens, "detail": self.detail}


def settings_mode(settings: dict) -> str:
    """The mode the page's status bar is set to: ``agent_mode``, or the older on/off ``research`` switch."""
    mode = settings.get("agent_mode")
    if mode in CHOICES:
        return mode
    return "research" if settings.get("research") else "code"


def survey(root: Path) -> Survey:
    """Count the documents, source files and other files under *root*, skipping tool and build folders."""
    found = Survey()
    examples: list[str] = []
    seen = 0
    try:
        top = {entry.name.lower(): entry.is_dir() for entry in os.scandir(root)}
    except OSError:
        return found
    found.project = any(name in PROJECT_FILES and not is_dir for name, is_dir in top.items())
    found.notes = top.get("notes", False) or top.get("report", False)
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in SKIPPED_DIRS
                         and not d.startswith(".") and not is_venv_dir(Path(current) / d))
        for name in sorted(files):
            seen += 1
            if seen > MAX_FILES:
                found.truncated = True
                found.examples = tuple(examples)
                return found
            suffix = Path(name).suffix.lower()
            if name.lower() == "outline.md":
                siblings = {p.lower() for p in files}
                found.manuscript |= bool({"summary.md", "characters.md"} & siblings)
            if suffix in DOCUMENTS:
                found.documents += 1
                if len(examples) < MAX_EXAMPLES:
                    examples.append(os.path.relpath(os.path.join(current, name), root).replace(os.sep, "/"))
            elif suffix in SOURCES:
                found.sources += 1
            else:
                found.other += 1
    found.examples = tuple(examples)
    return found


def by_folder(folder: Survey, attachments: list[Attachment]) -> str:
    """Fallback from the folder: manuscripts, papers, then code; never send a project to Chat."""
    documents = folder.documents + sum(Path(a.name).suffix.lower() in DOCUMENTS for a in attachments)
    if folder.manuscript and not folder.sources and not folder.project:
        return "write"
    return "research" if documents and not folder.sources and not folder.project else "code"


def parse(answer: str) -> str | None:
    """The first whole mode word in *answer*, or ``None``; partial matches such as "researcher" do not count."""
    found = re.search(r"\b(WRITE|RESEARCH|CODE)\b", answer, re.IGNORECASE)
    return found.group(1).lower() if found else None


def context_block(folder: Survey, attachments: list[Attachment], previous: str, previous_task: str) -> str:
    lines = [folder.line()]
    if attachments:
        lines.append("Attached to the task: " + ", ".join(a.name for a in attachments) + ".")
    if previous:
        task = " ".join(previous_task.split())[:300]
        lines.append(f"The chat's previous task ran in {previous.upper()} mode: \"{task}\". A follow-up usually "
                     "stays in the same mode unless it asks for the other kind of work.")
    return "\n".join(lines)


def choose_mode(registry: Registry, root: Path, task: str, *, attachments: list[Attachment] | None = None,
                role: str = "main", model: str | None = None, previous: str = "", previous_task: str = "",
                stop_event=None) -> ModeChoice:
    """Ask the task's model whether *task* is research, code or project writing.

    *previous* is the mode of the chat's last task ("" in a new chat). Never raises: without an
    answer the folder decides (``by_folder``).
    """
    attachments = attachments or []
    folder = survey(root)
    fallback = by_folder(folder, attachments)
    started = time.monotonic()
    try:
        resolved = registry.resolve(role, model)
    except RegistryError as e:
        return ModeChoice(fallback, "folder", detail=f"{folder.line()} No model to ask: {e}")
    resolved.thinking = effective_thinking(resolved.model, False)
    prompt = PROMPT.format(task=task.strip()[:MAX_TASK_CHARS],
                           context=context_block(folder, attachments, previous, previous_task))
    client = make_client(resolved)
    try:
        response = client.chat([{"role": "user", "content": prompt}], thinking=resolved.thinking,
                               effort=select_effort(resolved.model, thinking=False),
                               # A model that always thinks spends its budget there first.
                               max_tokens=2048 if resolved.thinking else 16, stop_event=stop_event)
    except (ModelError, Cancelled) as e:
        logger.info("auto mode: the model gave no answer: %s", e)
        return ModeChoice(fallback, "folder", resolved.model.name, time.monotonic() - started,
                          detail=f"{folder.line()} The model gave no answer ({type(e).__name__}).")
    finally:
        client.close()
    elapsed = time.monotonic() - started
    mode = parse(response.content)
    if mode is None:
        return ModeChoice(fallback, "folder", resolved.model.name, elapsed, response.usage.prompt_tokens,
                          detail=f"{folder.line()} The model answered {response.content.strip()[:80]!r}.")
    return ModeChoice(mode, "model", resolved.model.name, elapsed, response.usage.prompt_tokens, folder.line())
