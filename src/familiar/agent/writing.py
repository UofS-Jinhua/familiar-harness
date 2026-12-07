"""Project writing: persistent outlines, chapters and continuity, with manuscript version history."""

import re
from pathlib import Path

from familiar.agent.companion import CRAFT_RULE, LONG_WRITING_RULE
from familiar.prose import CHAPTER_MARK, chapter_files, chapter_number

DEFAULT_CHAPTER_SESSIONS = False
CHAPTER_CONTINUE = ("Chapter {number} is complete and has a summary. Continue this task; "
                    "call finish when the chapters requested by the task are done.")


def chapter_sessions_setting(value: object = None) -> bool:
    """Normalize the setting at UI/CLI boundaries; the default lives here alone."""
    return DEFAULT_CHAPTER_SESSIONS if value is None else value is not False


def chapter_progress(root: Path) -> dict[str, int] | None:
    work, _ = work_folder(root)
    if work is None:
        return None
    _, cards = outline_parts(work)
    return {"written": len(chapter_files(work)), "total": len(cards)}

ORIGINAL_CONTINUE = ('- When the user says "continue", first Read the outline, summary, character table and the previous '
                     'chapter (at least its ending), then write the next chapter. If the continuity files are missing, build '
                     'them from the existing text first. Preserve established names and facts; ask about material conflicts.')
PACK_CONTINUE = ('- A continuation package at the start of the message supplies the outline, summary, characters and '
                 'previous ending; Read earlier chapters or omitted parts as needed. Without a package, first Read '
                 'those files before continuing, building missing continuity files from the text. Preserve established '
                 'names and facts; ask about material conflicts.')
ORIGINAL_SUMMARY = ('- For a long work keep outline.md, summary.md and characters.md beside the chapters. Before drafting '
                    'chapters, write the outline. After drafting, update the summary (events, chronology, unresolved threads, '
                    'and the next chapter) and character table (traits, relationships and changes). Keep these compact enough '
                    'for the next task to read without rereading every chapter. They record what actually happened.')
CHAPTER_SUMMARY = ('- For a long work keep outline.md, summary.md and characters.md beside the chapters. Write the outline '
                   'before drafting. Append one section per chapter to summary.md (## 第 N 章, or ## Chapter N for English), '
                   'with four lines: events; ending state (time, place, people present, what each knows); newly established '
                   'canon; unresolved threads. Do not rewrite existing sections. Update characters.md only when characters '
                   'change. These files record what actually happened.')
SUMMARY_ADVICE = ('summary.md exceeds 8,000 characters. Condense early chapters into overviews by part; '
                  'keep the latest chapter summary complete.')

WRITE_TOOLS = ("Read", "Write", "Edit", "Glob", "Grep", "WebSearch", "WebFetch", "AskUser", "Skill")

WRITE_SYSTEM = """\
You are Familiar in writing mode, an author and editor working inside the user's project. Write \
complete, engaging prose in the user's language and follow the project's established voice and canon.

<environment>
- Working directory: {root}. Relative paths resolve here. Keep all manuscripts and assets inside it.
- Git: {git}. Manuscripts use the chat's branch and one automatic commit per task; no git commands \
are needed. In your final summary name the chapters written or revised so the commit describes them.
</environment>

<project_writing>
- First follow the project instructions included below (AGENTS.md and other instruction files): \
world, characters, voice and summaries are authoritative. Read any setting files they refer to before \
drafting, including the rest of an instruction file if its included text was cut short.
- Read existing files before overwriting or editing them. Use Glob and Grep to find the manuscript.
- For a long work keep outline.md, summary.md and characters.md beside the chapters. Before drafting \
chapters, write the outline. After drafting, update the summary (events, chronology, unresolved threads, \
and the next chapter) and character table (traits, relationships and changes). Keep these compact enough \
for the next task to read without rereading every chapter. They record what actually happened.
- When the user says "continue", first Read the outline, summary, character table and the previous \
chapter (at least its ending), then write the next chapter. If the continuity files are missing, build \
them from the existing text first. Preserve established names and facts; ask about material conflicts.
- Each chapter is a separate numbered Markdown file with a heading. Write the full prose directly to \
Write, never in thinking and never as a placeholder or synopsis. A revision uses Edit.
- Work on the requested writing, not software development. No tests or code review are needed. Use \
research tools only to check facts the work needs, and distinguish invention from factual claims.
</project_writing>

""" + LONG_WRITING_RULE + CRAFT_RULE + """\

<finish>
Call finish(success, summary) when done. The summary is the complete reply the user sees: name the \
files and chapters written, briefly describe them and say what comes next or what remains undone. \
Do not paste the chapters again. The summary is Markdown; ```mermaid blocks are drawn as diagrams.
</finish>
"""


def write_system() -> str:
    """Feature-specific instructions stay constant across tasks and manuscript changes."""
    from familiar.agent.rules import feature

    prompt = WRITE_SYSTEM.replace(ORIGINAL_CONTINUE, PACK_CONTINUE) if feature("chapter-pack") else WRITE_SYSTEM
    return prompt.replace(ORIGINAL_SUMMARY, CHAPTER_SUMMARY) if feature("chapter-summary") else prompt


def work_folder(root: Path) -> tuple[Path | None, list[str]]:
    """The root work, otherwise the most recently modified immediate child work."""
    if (root / "outline.md").is_file():
        return root, []
    works = [p for p in root.iterdir() if p.is_dir() and (p / "outline.md").is_file()]
    works.sort(key=lambda p: (max(f.stat().st_mtime_ns for f in p.rglob("*") if f.is_file()), p.name), reverse=True)
    return (works[0], sorted(p.name for p in works[1:])) if works else (None, [])


def outline_parts(work: Path) -> tuple[str, dict[int, str]]:
    """Only chapter headings form cards; other prose or numbered lists are not guessed into cards."""
    text = (work / "outline.md").read_text(encoding="utf-8-sig")
    headings = list(re.finditer(r"^(#+)\s+(.+)$", text, re.MULTILINE))
    cards = {}
    first = len(text)
    for i, heading in enumerate(headings):
        mark = CHAPTER_MARK.search(heading[2])
        if mark is None or not (mark[1] or mark[2]):
            continue
        first = min(first, heading.start())
        end = next((h.start() for h in headings[i + 1:] if len(h[1]) <= len(heading[1])), len(text))
        cards[int(mark[1] or mark[2])] = text[heading.start():end].rstrip()
    return text[:first].rstrip(), cards


def chapter_handoff(root: Path) -> str:
    """The current work's most recently modified chapter, with its ending copied from disk."""
    work, _ = work_folder(root)
    if work is None:
        return ""
    files = chapter_files(work)
    if not files:
        return "## Current chapter (from disk)\nNo chapter file yet."
    chapter = max(files, key=lambda path: (path.stat().st_mtime_ns, path.name))
    return (f"## Current chapter (from disk)\nFile: {chapter.relative_to(root).as_posix()}\n\n"
            + chapter.read_text(encoding="utf-8-sig")[-800:])


def summary_sections(text: str) -> dict[int, str]:
    """Recognize the manuscript's Chinese or English level-two chapter summaries."""
    headings = list(re.finditer(r"^##\s+(.+)$", text, re.MULTILINE))
    sections = {}
    for i, heading in enumerate(headings):
        mark = CHAPTER_MARK.match(heading[1])
        if mark and (mark[1] or mark[2]):
            end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
            sections[int(mark[1] or mark[2])] = text[heading.start():end]
    return sections


def chapter_summaries(work: Path) -> dict[int, str]:
    path = work / "summary.md"
    return summary_sections(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def summary_advice(root: Path) -> str:
    work, _ = work_folder(root)
    path = work / "summary.md" if work is not None else None
    return SUMMARY_ADVICE if path is not None and path.is_file() and len(path.read_text(encoding="utf-8-sig")) > 8000 else ""


def continuation_package(root: Path) -> str:
    """At most 8,000 characters of file-based continuity, with the previous tail kept verbatim."""
    from familiar.agent.rules import feature

    work, others = work_folder(root)
    if work is None:
        return ""
    brief, cards = outline_parts(work)
    files = chapter_files(work)
    number = chapter_number(files[-1]) + 1 if files else 1

    def read(name: str) -> str:
        path = work / name
        return path.read_text(encoding="utf-8-sig") if path.is_file() else ""

    source = str((work / "outline.md").relative_to(root)).replace("\\", "/")
    parts = [["Setting", brief, source]]
    if cards:
        if number > len(cards):
            parts.append(["Chapters", f"All {len(cards)} chapters already have files.", ""])
        else:
            for label, n in (("Next chapter card", number), ("Following chapter card", number + 1)):
                if n in cards:
                    parts.append([label, cards[n], source])
    summary = read("summary.md")
    for label, name, content in (("Chapter summaries", "summary.md", summary),
                                 ("Characters", "characters.md", read("characters.md"))):
        parts.append([label, content, (work / name).relative_to(root).as_posix()])
    previous = files[-1] if files else None
    parts.append(["Previous chapter ending" + (f" ({previous.name})" if previous else ""),
                  previous.read_text(encoding="utf-8-sig")[-1500:] if previous else "No chapters yet.", ""])
    style = read("style.md")
    if style:
        notice = f"\n[Rest: Read {(work / 'style.md').relative_to(root).as_posix()}]" if len(style) > 1200 else ""
        parts.append(["Style", style[:1200 - len(notice)] + notice if notice else style, ""])

    def render() -> str:
        return "# Continuation package\n\n" + (
            SUMMARY_ADVICE + "\n\n" if feature("chapter-summary") and len(summary) > 8000 else "") + (
            "\n\n".join(f"## {label}\n{text}" for label, text, _ in parts)) + (
            "\n\nOther works: " + ", ".join(others) if others else "")

    summaries = next(part for part in parts if part[0] == "Chapter summaries")
    latest_section = ""
    if len(render()) > 8000 and (sections := summary_sections(summary)):
        latest = max(sections)
        latest_section = sections[latest]
        compact = []
        for n, section in sections.items():
            if n == latest:
                compact.append(section)
            else:
                compact.extend(line for line in section.splitlines() if line.startswith("## ") or
                               re.match(r"\s*(?:[-*]\s+)?(?:\*\*)?(?:结尾状态|Ending state)\s*(?:\*\*)?[:：]",
                                        line, re.IGNORECASE))
        summaries[1] = "\n".join(compact) + f"\n[Older summaries compressed; rest: Read {summaries[2]}]"
    # Reserve the latest summary while trimming older summaries and the other blocks. Only if that
    # section itself cannot fit with the fixed tail/style do we shorten it at the final hard-cap pass.
    for label in ("Chapter summaries", "Characters", "Setting", "Following chapter card", "Next chapter card",
                  "Chapter summaries"):
        excess = len(render()) - 8000
        if excess <= 0:
            break
        part = next((p for p in parts if p[0] == label and p[1]), None)
        if part is not None:
            notice = f"\n[Rest: Read {part[2]}]"
            keep = max(0, len(part[1]) - excess - len(notice))
            if part is summaries and latest_section:
                keep = max(keep, len(latest_section))
                prefix = part[1][:max(0, keep - len(latest_section) - 1)]
                part[1] = prefix + ("\n" if prefix else "") + latest_section + notice
                latest_section = ""  # a final hard-cap pass may shorten an individually oversized section
            else:
                part[1] = part[1][:keep] + notice
    return render()
