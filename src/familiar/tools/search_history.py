"""On-demand retrieval of earlier task requests and results."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from familiar.config import is_chat
from familiar.store import Store, search_terms
from familiar.tools.base import Tool, ToolError

RESULT_CHARS = 600
BEFORE_HIT = 150  # of the excerpt, the characters shown before the first hit in a long result


def excerpt(result: str, query: str) -> str:
    """The result's opening, or, when the first term found starts past it, the part around that term."""
    if len(result) <= RESULT_CHARS:
        return result
    lowered = result.lower()
    first = min((at for term in search_terms(query) if (at := lowered.find(term.lower())) >= 0), default=0)
    start = first - BEFORE_HIT if first > RESULT_CHARS - BEFORE_HIT else 0
    text = result[start:start + RESULT_CHARS]
    return ("..." if start else "") + text + ("..." if start + RESULT_CHARS < len(result) else "")


def make_search_history_tool(store: Store, work_dir: Path, current_task: Callable[[], str]) -> Tool:
    def search(query: str) -> str:
        if not query.strip():
            raise ToolError("query must not be empty")
        found = store.search_history(query, work_dir, current_task())
        if not found:
            return "No earlier task matched."
        rows = []
        for task, title in found:
            outcome = "failed checks" if task.verdict == "failing" else (
                "completed" if task.reason in ("finished", "implicit_finish") else "unfinished")
            when = datetime.fromtimestamp(task.created).strftime("%Y-%m-%d %H:%M")
            first_line = task.task.partition("\n")[0]
            rows.append(f"{when} | {title} | {first_line} | {outcome} | {task.id}\n" + excerpt(task.result, query))
        return "\n\n".join(rows)

    scope = "Chat conversations" if is_chat(work_dir) else "tasks and results in this project"
    return Tool("SearchHistory", f"Search previous {scope}, e.g. earlier fixes or decisions. Query with a few "
                "keywords, not a sentence. Each result shows its opening, or the part around the first keyword "
                "found. Results may be outdated; check the files.", {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                }, search)
