"""Research-mode acceptance run: questions with known answers over a folder of papers.

The papers are copied into a temporary folder (not a git repository, so the
agent works in place), each question runs as a task of one chat in research
mode with the registry's models, and the answers are checked for the expected
facts. It prints, and with --out writes as JSON, what the run cost: the main
agent's context peak and time, and for every reader its window, context peak,
first prompt (the paper), time and citation check.

    .venv/Scripts/python scripts/demo_research.py --papers DIR --plan questions.json [--model NAME]

The plan is a JSON list of {"question": "...", "expect": [["4.49"], ["82.1", "82,1"]]}:
every inner list is one fact, found when any of its spellings is in the answer.
"""

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from rich.console import Console

from familiar.agent import ChatSession
from familiar.cli.output import prepare_streams
from familiar.cli.render import TerminalRenderer
from familiar.fsutil import remove_tree
from familiar.models.registry import Registry
from familiar.store import Store


def usage_of(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Context peak, first prompt, and token totals from a task's usage events."""
    usage = [e for e in events if e.get("type") == "usage"]
    return {
        "steps": len(usage),
        "context_peak": max((e.get("context_tokens") or 0 for e in usage), default=0),
        "first_prompt": usage[0].get("prompt_tokens", 0) if usage else 0,
        "first_ttft": round(usage[0].get("ttft") or 0, 1) if usage else 0,
        "prompt_tokens": sum(e.get("prompt_tokens") or 0 for e in usage),
        "completion_tokens": sum(e.get("completion_tokens") or 0 for e in usage),
        "model_seconds": round(sum(e.get("elapsed") or 0 for e in usage), 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--papers", required=True, help="folder with the papers (PDF or Word)")
    parser.add_argument("--plan", required=True, help="JSON file with the questions and the expected facts")
    parser.add_argument("--model", help="model for the main agent (default: the main role)")
    parser.add_argument("--no-thinking", action="store_true")
    parser.add_argument("--out", help="write the measurements here as JSON")
    parser.add_argument("--keep", action="store_true", help="keep the temporary folder (notes and report)")
    args = parser.parse_args()
    prepare_streams()
    console = Console()
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    registry = Registry.load()
    temp = Path(tempfile.mkdtemp(prefix="la-research-"))
    work = temp / "papers"
    shutil.copytree(args.papers, work)
    store = Store(temp / "demo.db")
    events: list[dict[str, Any]] = []
    render = TerminalRenderer(console)

    def on_event(event: dict[str, Any]) -> None:
        events.append(event)
        render(event)

    session = ChatSession(registry, work, store=store, isolate=False, mode="research", on_event=on_event,
                          model=args.model, thinking=False if args.no_thinking else None, max_steps=40)
    report: list[dict[str, Any]] = []
    try:
        for number, item in enumerate(plan, 1):
            events.clear()
            console.rule(f"question {number}")
            started = time.monotonic()
            result = session.run(item["question"])
            elapsed = time.monotonic() - started
            answer = result.summary
            facts = [any(spelling.lower() in answer.lower() for spelling in fact) for fact in item.get("expect", [])]
            readers = []
            for start in (e for e in events if e["type"] == "subtask_start"):
                finish = next((e for e in events if e["type"] == "subtask_finish"
                               and e["task_id"] == start["task_id"]), {})
                readers.append({"headline": start["headline"], "model": start.get("model"),
                                "window": start.get("budget"), "success": finish.get("success"),
                                "elapsed": round(finish.get("elapsed") or 0, 1),
                                **usage_of(store.events(start["task_id"]))})
            report.append({
                "question": item["question"], "success": result.success, "elapsed": round(elapsed, 1),
                "main": usage_of(events), "readers": readers, "facts_found": f"{sum(facts)}/{len(facts)}",
                "missing": [fact for fact, ok in zip(item.get("expect", []), facts) if not ok],
                "answer": answer,
            })
        notes = {p.name: p.read_text(encoding="utf-8") for p in sorted((work / "notes").glob("*.md"))}
        checks = {name: [line for line in text.splitlines() if line.startswith("**Citation check:**")]
                  for name, text in notes.items()}
    finally:
        store.close()
    console.rule("measurements")
    for row in report:
        main_usage = row["main"]
        console.print(f"[bold]{row['question'][:90]}[/]\n  answer facts {row['facts_found']} "
                      f"(missing {row['missing']}) · {row['elapsed']} s · main: {main_usage['steps']} steps, "
                      f"context peak {main_usage['context_peak']:,}")
        for r in row["readers"]:
            console.print(f"  {r['headline']}: {r['elapsed']} s, window {r['window']:,}, first prompt "
                          f"{r['first_prompt']:,} (ttft {r['first_ttft']} s), peak {r['context_peak']:,}, "
                          f"{r['steps']} steps")
    for name, lines in checks.items():
        for line in lines:
            console.print(f"  {name}: {line}")
    if args.out:
        Path(args.out).write_text(json.dumps({"runs": report, "citation_checks": checks}, indent=2,
                                             ensure_ascii=False), encoding="utf-8")
    if args.keep:
        console.print(f"[dim]kept {temp}[/]")
    else:
        remove_tree(temp)
    return 0 if all(r["success"] and not r["missing"] for r in report) else 1


if __name__ == "__main__":
    sys.exit(main())
