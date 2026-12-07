"""Two tool-free editorial reads of a completed chapter, paid from the task's budget."""

import json
import threading
import time
from contextlib import closing
from pathlib import Path

from familiar.agent.budget import Budget
from familiar.agent.writing import outline_parts
from familiar.models import make_client
from familiar.models.presets import price_factor
from familiar.models.registry import Registry

FACTS_SYSTEM = """You are a continuity editor. Report only conflicts with the supplied sources: names, ages, \
family relationships, chronology, who knows what, dead or absent characters, and the chapter card's \
starting and ending states. Do not report style or invent missing canon. Return only a JSON array of \
at most 8 objects: {"line": integer, "quote": "chapter text", "conflict": "the contradiction", \
"source": "source file and section"}. Use the chapter's line numbers. No conflicts: []."""

PROSE_SYSTEM = """You are a prose editor. Mark at most 10 sentences that read as stock phrasing, explain \
emotions or motives, summarize meaning for the reader, or end the chapter with a reflection. Do not \
report facts or rewrite the text. Return only a JSON array of objects: {"line": integer, \
"quote": "chapter text", "reason": "one sentence"}. Use the chapter's line numbers. No findings: []."""


def parse_findings(text: str, kind: str, lines: int) -> dict:
    """Validate the model's entire response at this one boundary; a bad list has no findings."""
    try:
        items = json.loads(text)
        fields = ("quote", "conflict", "source") if kind == "facts" else ("quote", "reason")
        if not isinstance(items, list) or len(items) > (8 if kind == "facts" else 10):
            raise ValueError("expected a JSON array within the finding limit")
        for item in items:
            if (not isinstance(item, dict) or type(item.get("line")) is not int
                    or not 1 <= item["line"] <= lines
                    or any(not isinstance(item.get(key), str) or not item[key].strip() for key in fields)):
                raise ValueError("invalid finding fields or chapter line number")
        return {"count": len(items), "findings": items}
    except ValueError as error:
        return {"count": 0, "findings": [], "error": str(error)}


def review_chapter(registry: Registry, task_model: str, work: Path, chapter: Path, number: int,
                   budget: Budget, stop_event: threading.Event) -> dict:
    model, thinking = registry.helper("reviewer", task_model)
    resolved = registry.resolve("reviewer", model)
    lines = chapter.read_text(encoding="utf-8-sig").splitlines()
    setting, cards = outline_parts(work)
    materials = f"# Chapter: {chapter.name}\n" + "\n".join(f"L{n}: {line}" for n, line in enumerate(lines, 1))
    for name in ("characters.md", "summary.md"):
        path = work / name
        materials += f"\n\n# {name}\n" + (path.read_text(encoding="utf-8-sig") if path.is_file() else "")
    materials += f"\n\n# outline.md: setting\n{setting}\n\n# outline.md: chapter {number}\n{cards.get(number, '')}"
    result = {"model": resolved.model.name, "cost": 0.0, "tokens": 0}
    start = time.monotonic()
    with closing(make_client(resolved)) as client:
        for kind, system in (("facts", FACTS_SYSTEM), ("prose", PROSE_SYSTEM)):
            if budget.reached() or stop_event.is_set():
                result[kind] = {"count": 0, "findings": [], "error": "task budget reached or task stopped"}
                continue
            response = client.chat([{"role": "system", "content": system}, {"role": "user", "content": materials}],
                                   thinking=thinking, max_tokens=resolved.model.max_output_tokens or None,
                                   stop_event=stop_event)
            usage, spec = response.usage, resolved.model
            cached = min(usage.cached_tokens, usage.prompt_tokens)
            cost = ((usage.prompt_tokens - cached) * spec.price_input
                    + cached * (spec.price_cached or spec.price_input)
                    + usage.completion_tokens * spec.price_output) / 1_000_000 * price_factor(resolved.provider)
            budget.add(cost)
            result["cost"] += cost
            result["tokens"] += usage.total
            result[kind] = parse_findings(response.content, kind, len(lines))
    result["elapsed"] = time.monotonic() - start
    return result


def review_feedback(result: dict) -> str:
    parts = []
    for kind, label, field in (("facts", "Facts", "conflict"), ("prose", "Prose", "reason")):
        items = result[kind]["findings"]
        if items:
            parts.append(label + ":\n" + "\n".join(
                f"L{item['line']}: {item['quote']} — {item[field]}" for item in items))
    return ("Chapter editorial review\n\n" + "\n\n".join(parts)
            + "\n\nUse only Edit to change the places you agree with; do not rewrite the whole chapter. "
              "You may leave findings you disagree with unchanged, without explaining.") if parts else ""
