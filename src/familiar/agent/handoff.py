"""A deterministic session record, used when the model cannot write its own handoff notes.

KISS Sorcar handles a crashed or overflowing session by dumping the trajectory
to a file and running a summarizer agent over it. With a local model that
costs a cold prefill plus several tool steps, so Familiar first asks for
notes inside the (already cached) conversation and only falls back to this
free, mechanical digest when that is impossible.
"""

import itertools
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from familiar.agent.checks import CODE_SUFFIXES, CheckLog
from familiar.tools.search import IGNORED_DIRS

MAX_DIGEST_CHARS = 6000
MAX_RETAINED_CHARS = 2000
MAX_FACT_FILES = 60  # of the files a task changed, listed for the next session (the latest changed kept)
MAX_TASK_STATE_CHARS = 4000
_STATUS_LINE = re.compile(r"\n*\[step \d+/\d+ · context [^\]]*\]\s*$")
_EXIT_CODE = re.compile(r"\[exit code -?\d+\]|\[tests \w+[^\]]*\]|\[timed out[^\]]*\]")
_HEADINGS = re.compile(r"^## ([^\n]+)\s*$", re.MULTILINE)
_BULLET = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)")
_DROPPED = re.compile(r"^\((\d+) older entries dropped\)$")
_RETAINED = {"decisions": "Decisions", "do_not_retry": "Do not retry"}
CLAIMS_PASSING = re.compile(r"\b(all (the )?(tests|checks) pass|tests? (now )?pass(es|ed)?\b|verified|"
                            r"complete and verified|全部通过|测试通过|已验证)", re.IGNORECASE)
_PATH_WORD = re.compile(r"`([^`\n]+)`|(?<![\w:/\\.-])[\w.@-]+(?:/[\w.@-]+)*/?(?![\w/\\*-])")
_PATH_SUFFIXES = (*CODE_SUFFIXES, ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".xml", ".txt", ".md",
                  ".html", ".css", ".scss", ".sql", ".sh", ".ps1", ".env")


def note_sections(text: str) -> list[tuple[str, str]]:
    """Read model-written Markdown headings, retaining unstructured text and unfamiliar sections."""
    pieces = _HEADINGS.split(text)
    return [("", pieces[0].strip()), *[(pieces[i].strip().removesuffix(" (kept by the program from every session)"),
                                      pieces[i + 1].strip())
                                      for i in range(1, len(pieces), 2)]]


def accumulate_notes(text: str, retained: dict[str, list[str]]) -> None:
    """Keep each decision and failed approach verbatim, once, with the newest entries fitting the cap."""
    sections = dict(note_sections(text))
    for key, title in _RETAINED.items():
        entries = retained[key]
        marker = _DROPPED.fullmatch(entries[0]) if entries else None
        dropped = int(marker[1]) if marker else 0
        if marker:
            entries.pop(0)
        seen = {_BULLET.sub("", entry.strip()).casefold() for entry in entries}
        for line in sections.get(title, "").splitlines():
            entry = line.strip()
            normalized = _BULLET.sub("", entry).strip().casefold()
            if normalized and normalized not in seen and normalized not in ("none", "none."):
                entries.append(entry)
                seen.add(normalized)
        while entries and len("\n".join(([f"({dropped} older entries dropped)"] if dropped else []) + entries)) \
                > MAX_RETAINED_CHARS:
            entries.pop(0)
            dropped += 1
        if dropped:
            entries.insert(0, f"({dropped} older entries dropped)")


def retained_notes(text: str, retained: dict[str, list[str]]) -> str:
    """Replace the latest notes' two cumulative sections, rather than showing both versions."""
    sections = note_sections(text)
    titles = set(_RETAINED.values())
    structured = any(title in ("Next", "Done", *titles) for title, _ in sections)
    parts = ([f"## {title}\n{body}" if title else body for title, body in sections if title not in titles]
             if structured else [text])
    kept = []
    for key, title in _RETAINED.items():
        if key in retained and (retained[key] or structured):
            kept.append(f"## {title} (kept by the program from every session)\n"
                        + ("\n".join(retained[key]) or "None"))
    # capped_progress keeps the beginning of an overlong note; the bounded program lists must survive it.
    return "\n\n".join(part for part in [*kept, *parts] if part)


def note_comparison(text: str, files: Iterable[str], checks: CheckLog) -> tuple[str, dict[str, list[str]]]:
    """The same coverage and passing claims for live corrections and historical audit (H19d)."""
    # A program-added list of omitted files must not count as the model mentioning those files.
    sections = note_sections(text)
    if any(title == "Program corrections" for title, _ in sections):
        text = "\n\n".join(f"## {title}\n{body}" if title else body for title, body in sections
                             if title != "Program corrections" and (title or body))
    return text, {
        "failed_checks": [check.command for check in checks.unresolved()] if CLAIMS_PASSING.search(text) else [],
        "unmentioned_files": [path for path in files if path not in text and path.rsplit("/", 1)[-1] not in text],
    }


def note_corrections(text: str, root: Path, compared: dict[str, list[str]]) -> dict[str, list[str]]:
    """Only unambiguous workspace path references are checked; commands, symbols and URLs are not paths."""
    missing = []
    for match in _PATH_WORD.finditer(text):
        word = (match[1] or match[0]).strip().rstrip("/.")
        if not re.fullmatch(r"[\w.@ /-]+", word) or " " in word and "/" not in word.split()[0]:
            continue
        # A command that starts with a program's path: `.venv/Scripts/python -m pytest tests -q` (measured).
        if " " in word and (any(part.startswith("-") for part in word.split()[1:])
                            or (root / word.split()[0]).is_file()):
            continue
        if re.search(r"(?:NN|XX)(?=\.)", word):  # conventional numbered-file placeholders, e.g. rates/rNN.py
            continue
        path = Path(word)
        # A slash without a known suffix needs an existing parent: 'and/or' is ordinary prose.
        looks_like_path = (path.suffix.lower() in _PATH_SUFFIXES or word in ("Dockerfile", "Makefile")
                           or "/" in word and (root / path.parent).is_dir())
        resolved = (root / path).resolve()
        if looks_like_path and resolved.is_relative_to(root.resolve()) and not resolved.exists() and word not in missing:
            missing.append(word)
    return {"missing_paths": _nowhere(missing, root), **compared}


def _nowhere(paths: list[str], root: Path) -> list[str]:
    """The *paths* that no file under *root* ends with: notes call ``src/engine/roof.js`` ``roof.js``.

    Measured on the runs of 2026-12-10: of 34 paths seven handoffs were told do not exist, at least 30 did, in
    a subfolder. A built file counts (``dist/x.html``); what is installed or cached does not.
    """
    left = list(paths)
    skipped = IGNORED_DIRS - {"dist", "build"}
    for folder, names, files in os.walk(root) if left else ():
        names[:] = [n for n in names if n not in skipped]
        here = Path(folder).relative_to(root).as_posix()
        for name in files:
            left = [p for p in left if not f"/{here}/{name}".endswith(f"/{p}")]
        if not left:
            break
    return left


def render_corrections(found: dict[str, list[str]]) -> str:
    labels = {"missing_paths": "Workspace paths that do not exist",
              "failed_checks": "Checks whose latest run FAILED, despite the notes' passing claim",
              "unmentioned_files": "Changed files not mentioned in the notes (coverage only)"}
    parts = [labels[key] + ":\n" + "\n".join(f"- `{entry}`" for entry in entries)
             for key, entries in found.items() if entries]
    return "\n\n## Program corrections\n\n" + "\n\n".join(parts) if parts else ""


def _short_args(arguments: str) -> str:
    try:
        args = json.loads(arguments or "{}")
    except ValueError:
        return arguments[:160]
    if not isinstance(args, dict):
        return str(args)[:160]
    parts = []
    for key, value in args.items():
        text = str(value).replace("\n", "\\n")
        parts.append(f"{key}={text[:60] + '…' if len(text) > 60 else text}")
    return ", ".join(parts)[:200]


def _outcome(content: str) -> str:
    body = _STATUS_LINE.sub("", content or "").strip()
    if not body:
        return "(no output)"
    first = body.splitlines()[0][:160]
    codes = _EXIT_CODE.findall(body)
    if codes and codes[-1] not in first:
        return f"{first} … {codes[-1]}"
    return first


def facts(files: dict[str, dict[str, Any]], checks: Any) -> dict[str, Any]:
    """What the program knows for certain about a task so far, for the next session and the record (H19a).

    ``files``: each file Write / Edit changed -- path, whether the task created it, the step of its last
    change (0: in the run this one continues). ``checks``: each check's latest run -- command, exit code,
    passed (``None``: hidden by a pipe), stale (a file was written since). *checks* is the task's ``CheckLog``.
    """
    return {
        "files": [{"path": path, **change} for path, change in files.items()],
        "checks": [
            {"command": c.command, "exit_code": c.exit_code, "passed": c.passed, "stale": checks.stale(c),
             **({"unrepeatable": reason} if (reason := checks.unrepeatable_reason(c)) else {})}
            for c in checks.latest()
        ],
    }


def render_facts(found: dict[str, Any] | None, earlier: bool = False) -> str:
    """The facts as the section a fresh session opens with, or ``""`` when there are none.

    *earlier*: the checks ran in the run this one continues, so none of them is news about the files now.
    """
    files = list((found or {}).get("files") or [])
    checks = list((found or {}).get("checks") or [])
    if not files and not checks:
        return ""
    parts = ["# Recorded by the program\n\nThese are facts from the tool calls themselves, not from the notes."]
    if files:
        shown = sorted(files, key=lambda f: f.get("step") or 0)[-MAX_FACT_FILES:]
        lines = []
        for f in shown:
            when = f"last changed in step {f['step']}" if f.get("step") else "changed in the earlier run"
            lines.append(f"- {f.get('path')} ({'created' if f.get('created') else 'modified'}, {when})")
        left_out = f" (the {len(shown)} changed last, of {len(files)})" if len(shown) < len(files) else ""
        parts.append(f"Files this task changed{left_out}. They are on disk: Read one before you edit it.\n"
                     + "\n".join(lines))
    if checks:
        lines = []
        for c in checks:
            if c.get("passed") is None:
                said = "outcome unknown (its exit code was hidden by a pipe): run it on its own"
            elif not c.get("passed"):
                said = f"FAILED (exit code {c.get('exit_code')})"
            elif earlier or c.get("stale"):
                said = (f"passed (exit code {c.get('exit_code')}), but "
                        + ("in the earlier run" if earlier else "files were changed after it ran")
                        + ": run it again before relying on it")
            else:
                said = f"passed (exit code {c.get('exit_code')}) after the last change to a file"
            lines.append(f"- `{c.get('command')}`: {said}")
        parts.append("Checks, as each last ran:\n" + "\n".join(lines))
    return "\n\n".join(parts)


OUT_OF_CONTEXT = "The previous session ran out of context before writing notes."
STOPPED = "The session was stopped before it wrote notes."
FAILED = "The session ended with an error before it wrote notes."
NO_RECORD = "The earlier run ended without writing notes (it crashed or was interrupted)."
MECHANICAL_INTRO = ("This is a mechanical record, with no next-step guidance. "
                    "Compare the plan and the files to establish progress before continuing.")


def _kept(lines: list[str]) -> list[str]:
    """The newest lines that fit ``MAX_DIGEST_CHARS``, with a count of the ones left out."""
    kept: list[str] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) > MAX_DIGEST_CHARS:
            kept.append(f"- ... {len(lines) - len(kept)} earlier steps omitted")
            break
        kept.append(line)
        used += len(line) + 1
    kept.reverse()
    return kept


def events_digest(events: list[dict[str, Any]]) -> str:
    """Notes for a task that left none (a crash, an interrupt), from its stored events.

    The latest handoff notes it did write, then the tool calls made after them: the same mechanical list
    as ``session_digest``. ``""`` when it recorded neither.
    """
    last = max((i for i, e in enumerate(events) if e.get("type") == "handoff"), default=-1)
    notes = str(events[last].get("notes") or "").strip() if last >= 0 else ""
    later = events[last + 1:]
    results = {e.get("id"): str(e.get("output") or "") for e in later if e.get("type") == "tool_result"}
    lines = []
    for event in later:
        if event.get("type") != "tool_call":
            continue
        args = json.dumps(event.get("args") or {}, ensure_ascii=False)
        outcome = _outcome(results[event.get("id")]) if event.get("id") in results else "(interrupted: outcome unknown)"
        lines.append(f"- {event.get('name')}({_short_args(args)}) -> {outcome}")
    digest = f"{NO_RECORD} Its tool calls{' after these notes' if notes else ''} were:\n" + "\n".join(_kept(lines))
    return "\n\n".join(part for part in (notes, digest if lines else "") if part)


def interrupted_call(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The tool call the task was in when it was stopped or crashed: the last one with no result before the
    stop request. A command the stop killed has a result, but only after the request, and its effect is unknown.
    """
    before = list(itertools.takewhile(lambda e: e["type"] != "stop", events))
    results = {e["id"] for e in before if e["type"] == "tool_result"}
    return next((e for e in reversed(before) if e["type"] == "tool_call" and e["id"] not in results), None)


def interrupted_operation(events: list[dict[str, Any]]) -> str:
    """The interrupted call in words: its effects must be checked, never replayed automatically."""
    call = interrupted_call(events)
    if call is None:
        return ""
    args = _short_args(json.dumps(call["args"], ensure_ascii=False))
    return f"`{call['name']} {args}` was interrupted; check its effect before going on"


def render_task_state(state: dict[str, Any], interrupted: str = "", changed: list[str] | None = None) -> str:
    """Render the saved step evidence directly, in the order a task needs to pick up work (H17a)."""
    parts = ["### Where the previous run stopped\n\nVerified steps below are the program's records."]
    verified, reported, pending = [], [], []
    for step in state["plan"]:
        line = f"- {step['id']}. {step['step']}"
        if step["by"] == "check":
            verified.append(f"{line} — {step['evidence']}")
        elif step["status"] == "completed":
            reported.append(f"{line} (not verified)")
        else:
            if step["check"]:
                line += f"; check: `{step['check']}`"
            if step.get("rerun_failure"):
                line += f"; its check failed when the program ran it again: {step['rerun_failure']}"
            pending.append(line)
    for title, lines in (("Verified steps", verified), ("Self-reported completed steps", reported),
                         ("Unfinished steps", pending)):
        if lines:
            parts.append(title + ":\n" + "\n".join(lines))
    if state.get("steers"):
        parts.append("User corrections (verbatim):\n" + "\n".join(state["steers"]))
    if interrupted:
        parts.append(interrupted)
    if changed:
        parts.append("Files changed since the last checkpoint (use the files as they are):\n"
                     + "\n".join(f"- {path}" for path in changed))
    text = "\n\n".join(parts)
    return (text if len(text) <= MAX_TASK_STATE_CHARS else text[:MAX_TASK_STATE_CHARS]
            + f"\n[... {len(text) - MAX_TASK_STATE_CHARS} more characters]")


def session_digest(messages: list[dict[str, Any]], why: str = OUT_OF_CONTEXT,
                   recorded: dict[str, Any] | None = None) -> str:
    """Summarize a session's tool calls and outcomes, newest kept when over budget."""
    results = {m.get("tool_call_id"): m.get("content", "") for m in messages if m.get("role") == "tool"}
    lines = []
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            function = call.get("function", {})
            outcome = _outcome(results.get(call.get("id"), ""))
            lines.append(f"- {function.get('name')}({_short_args(function.get('arguments', ''))}) -> {outcome}")
    kept = _kept(lines)
    last_text = next(
        (m["content"] for m in reversed(messages) if m.get("role") == "assistant" and (m.get("content") or "").strip()),
        "",
    )
    text = f"{why} Its tool calls were:\n" + "\n".join(kept)
    if last_text:
        text += f"\nIts last message: {last_text.strip()[:500]}"
    if recorded is not None:
        text = "\n\n".join(part for part in (MECHANICAL_INTRO, render_facts(recorded), text) if part)
    return text
