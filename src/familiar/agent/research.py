"""Research mode: read papers through readers, keep their notes in files, and check the citations.

The main agent of a research task never reads a whole paper itself. Twenty
pages are 15-30K tokens; with three or four papers in one conversation a 27B
model starts mixing them up and answering from whichever it read last. So each
paper goes to a *reader*, a read-only sub-agent with its own context, which gets
the paper's text in its first message together with the research question and
returns structured notes in which every item cites ``[file, page N]``. The
harness, not the model, writes the notes to ``notes/<paper>.md`` -- they outlive
handoffs and later tasks of the chat -- and checks them against the paper: that
cited pages exist and that each quote is on the page it cites.

A paper that does not fit the reader's window is read in parts (whole pages
each); a later part sees the notes of the earlier ones.
"""

import hashlib
import json
import os
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from pypdfium2 import PdfDocument, PdfiumError

from familiar.agent.subtask import MIN_SUBTASK_CONTEXT, NO_ROOM, SUBAGENT_ROLE
from familiar.attachments import PPTX_SUFFIXES, extract_pdf
from familiar.config import home_dir
from familiar.docxtext import extract as extract_docx
from familiar.pptxtext import extract as extract_pptx
from familiar.models.registry import Registry
from familiar.tools.base import Tool, ToolError
from familiar.tools.workspace import Workspace

NOTES_DIR = "notes"
REPORT_DIR = "report"
WRITABLE_DIRS = (NOTES_DIR, REPORT_DIR)  # Write and Edit of a research agent stay inside these
#: A reader's window when the model sets no ``max_subtask_context``: a paper is 13-27K tokens, which with
#: the reply's room does not fit the coding default of 32K. The caller has read no paper itself, so its
#: own conversation is small and the remainder of the window (``Agent._delegate_budget``) is large.
READER_CONTEXT = 65_536
READER_STEPS = 12
CHARS_PER_TOKEN = 3.0  # extracted paper text (measured 3.2 on ResNet's), set low so that a part errs on the small side
READER_OVERHEAD = 3_000  # the reader's system prompt, tools and the question
READER_REPLY = 16_384  # the reply that writes the notes: thinking (13.7K at most on the 27B) plus the notes
MIN_PART_TOKENS = 3_000
MAX_RETURNED_CHARS = 16_000  # notes beyond this stay in the file; the caller reads them there

# A PDF page, or a slide of a deck (pptxtext marks hidden slides): both are "pages" here.
PAGE_MARKER = re.compile(r"^--- (?:page|slide) (\d+)(?: \(hidden\))? ---.*$", re.MULTILINE)

DOCUMENT_LIST_READING = """\
- The documents in the working directory are listed at the start of the task, with their titles \
and page counts. When a title is not enough to decide whether a document is relevant, read its \
abstract (Read its first 40 lines). Use Glob only for other files."""
GLOB_READING = """\
- Find the documents with Glob (for example **/*.pdf, **/*.docx and **/*.pptx). To decide which are relevant, \
Read only their first 40 lines (title and abstract)."""

RESEARCH_SYSTEM = """\
You are Familiar in research mode, a careful research assistant. You answer the user's questions \
from the documents in the working directory -- papers and slides as PDF, Word or PowerPoint files -- \
and write notes and \
reports when asked. Every claim you make comes from a source you cite, and you check what you are \
unsure of.

<environment>
- Working directory: {root}. Relative paths resolve here.
- Shell: {shell}, for charts and data processing. Python: {python}
</environment>

<reading>
{document_reading}
- Never read a whole paper yourself: it would fill your context, and over several papers you would \
mix them up. Give each relevant paper to ReadPaper(file_path, question). A reader with its own \
context reads all of it and returns notes in which every item cites [file, page N]; the notes are \
also saved in {notes}/<paper>.md. Ask each reader the specific question its paper should answer, \
with the terms and numbers you need, not just "summarize". Call ReadPaper for several papers in the \
same turn.
- Check a point before you rely on it, above all a number or a quote that decides the answer: \
Read(file_path, pages="N") gives the text of page N, and Read(file_path, page_number=N) shows the \
page as an image (figures, tables, formulas).
- Notes in {notes}/ outlive handoffs and later tasks. Read them instead of reading a paper again; \
ReadPaper itself returns the saved notes when it gets the same question again.{ask}</reading>

<writing>
- Write and Edit only create and change files under {notes}/ and {report}/ (Markdown, HTML, data, \
chart scripts). The documents themselves are never changed.
- Synthesize across the papers: compare their methods, settings and numbers, reconcile them, and \
say where they disagree or measure different things. Keep what a paper shows (experiments, \
numbers) apart from what it only claims. Give the citation [file, page N] for every claim.
- If the notes do not answer part of the question, say so and say what is missing, instead of \
filling it in from memory.
</writing>

<finish>
- Every response must include at least one tool call. When the work is done, or cannot be done, \
call finish(success, summary).
- The summary is the only thing the user sees: your thinking is not shown and there is no other \
reply, so never point to one. It is the complete answer, with its citations, in the language of the \
question; name the report file when you wrote one.
- The summary is Markdown; a ```mermaid block in it (a flowchart, a timeline) is drawn as a diagram.
- If the question is ambiguous or refers to documents that do not exist, call finish with \
success=false and explain instead of guessing.
</finish>
"""

READER_SYSTEM = """\
You are a reader working for a research agent. You get the text of one document, or of one part of \
it, and a research question. You return notes that the agent will rely on without reading the \
document itself, so they must be accurate and self-contained. You cannot ask the agent anything.

<rules>
- The text was extracted from the document. A line `--- page N ---` starts page N; it lists the \
figures and tables whose captions are on that page. In a PowerPoint deck a line `--- slide N ---` \
starts slide N, its speaker notes follow `[notes]`, and its pictures are marked [image N: …].
- Cite every item as [<file name>, page N], with the page whose marker comes before the text it is \
taken from. Add the figure, table or section when there is one: [paper.pdf, page 7, Table 2]. Cite a \
slide as [deck.pptx, slide N].
- Copy numbers exactly as printed, with their unit and setting (dataset, model, baseline, metric).
- Quotes are short (at most 25 words), in double quotes, copied character for character.
- When the question needs a figure or a table that the text only mentions, look at it: \
Read(file_path, page_number=N) shows page N as an image (in a Word document or a deck: its image N). \
Do not look at pages you do not need.
- Report what the document says, not what you know from elsewhere. Mark what the authors only claim \
or speculate. If the document does not address part of the question, say so.
- Write the notes in English unless the question is in another language.
</rules>

<notes>
Call finish(success=true, summary=<the notes>), in Markdown with these headings:
### Answer
What this document says about the question, in 2-6 sentences, with citations.
### Claims
- One finding per line: what was done or shown, under which setting. [file, page N]
### Numbers
- metric, value, setting, compared with what. [file, page N, Table K]
### Quotes
- "exact words" [file, page N]
### Limits
- What the document does not cover, its caveats, and what you could not read (for example a figure).
Leave out a section only if it would be empty. Keep the notes under about 1,200 words.
</notes>
"""

READER_TASK = """\
# Research question
{question}

# Document
{file}: {pages}{part}. Cite it as [{name}, page N].{earlier}

<document file="{file}" pages="{span}">
{text}
</document>

Write the notes on {where} for this question: {question}"""

EARLIER_NOTES = """

# Notes on the earlier pages
Another reader wrote these notes on pages {span} of the same document. Do not repeat them; add what \
the pages below say, and correct them if these pages contradict them.

{notes}"""


@dataclass
class Page:
    """One page of extracted text, marker line included."""

    number: int
    text: str


@dataclass
class ReaderReport:
    """What one reader returned."""

    success: bool
    notes: str
    steps: int
    tokens: int
    model: str


#: ``(file shown to the model, question, opening message, headline, budget) -> report``
Reader = Callable[[str, str, str, int], ReaderReport]


def reader_role(registry: Registry) -> str:
    """Readers may have a role of their own (another model, thinking off); otherwise they are sub-agents."""
    return "reader" if "reader" in registry.roles else SUBAGENT_ROLE


def split_pages(text: str) -> list[Page]:
    """The pages of extracted PDF text, by its ``--- page N ---`` markers.

    Text before the first marker (or text with none, such as a Word document) is page 0.
    """
    marks = list(PAGE_MARKER.finditer(text))
    if not marks:
        return [Page(0, text.strip())] if text.strip() else []
    pages = [Page(0, text[:marks[0].start()].strip())] if text[:marks[0].start()].strip() else []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        pages.append(Page(int(mark.group(1)), text[mark.start():end].strip()))
    return pages


def estimate_tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) + 1


def parts(pages: list[Page], limit: int) -> list[list[Page]]:
    """Group whole pages into parts of at most *limit* estimated tokens (a page larger than that is alone)."""
    groups: list[list[Page]] = []
    size = 0
    for page in pages:
        tokens = estimate_tokens(page.text)
        if groups and size + tokens <= limit:
            groups[-1].append(page)
            size += tokens
        else:
            groups.append([page])
            size = tokens
    return groups


def part_limit(window: int) -> int:
    """How much paper text one reader of *window* tokens gets, leaving room for its prompt and reply."""
    return int(0.9 * window) - READER_OVERHEAD - READER_REPLY


def _span(group: list[Page]) -> str:
    numbers = [p.number for p in group if p.number] or [0]
    return str(numbers[0]) if numbers[0] == numbers[-1] else f"{numbers[0]}-{numbers[-1]}"


def page_range(text: str, spec: str) -> tuple[int, int]:
    """The 1-based line range ``(first, count)`` of pages *spec* ("7" or "7-9") in extracted text."""
    match = re.fullmatch(r"\s*(\d+)\s*(?:[-–]\s*(\d+))?\s*", spec or "")
    if not match:
        raise ToolError(f'pages must be a page number or a range such as "7" or "7-9", not {spec!r}')
    first, last = int(match.group(1)), int(match.group(2) or match.group(1))
    if last < first:
        first, last = last, first
    marks = {int(m.group(1)): m.start() for m in PAGE_MARKER.finditer(text)}
    if not marks:
        raise ToolError("this document has no page markers; use start_line and max_lines")
    if first not in marks:
        raise ToolError(f"page {first} does not exist: the document has pages {min(marks)}-{max(marks)}")
    start = marks[first]
    after = [offset for number, offset in marks.items() if number > last]
    end = min(after) if after else len(text)
    return text.count("\n", 0, start) + 1, text[start:end].rstrip("\n").count("\n") + 1


# ----- citations -------------------------------------------------------------

BRACKET = re.compile(r"\[([^\[\]\n]{1,240})\]")
# "page 6", "p. 6", "pages 7-8", "pp. 1, 7–8", wherever they stand in the bracket ("[Table 4, page 6]").
PAGE_REF = re.compile(r"\b(?:pages?|slides?|pp?\.)\s*(\d+(?:\s*[-–—]\s*\d+)?(?:\s*(?:,|and|&)\s*\d+(?:\s*[-–—]\s*\d+)?)*)",
                      re.IGNORECASE)
CHINESE_PAGE_REF = re.compile(r"第\s*(\d+(?:\s*[-–—]\s*\d+)?)\s*[页张]")
COMPACT_PAGE_REF = re.compile(r"(?<![\w./-])pp?(\d+(?:\s*[-–—]\s*\d+)?)(?![\w./-])", re.IGNORECASE)
FILE_NAME = re.compile(r"[^\[\],;，；]*?\.(?:pdf|docx|pptx|pptm|txt|md)\b", re.IGNORECASE)
TABLE_FILE_NAME = re.compile(r"\(([^()\n]+\.(?:pdf|docx|pptx|pptm|txt|md))\)|`([^`\n]+\.(?:pdf|docx|pptx|pptm|txt|md))`",
                             re.IGNORECASE)
DOCUMENT_SUFFIXES = {".pdf", ".docx", *PPTX_SUFFIXES}
CURLY_QUOTE = re.compile(r"“([^“”\n]{1,400})”")
HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
NUMBER = re.compile(r"(?<!\d)(?<!\d\.)\d+(?:,\d{3})*(?:\.\d+)?(?:[ \t]*[%％])?(?!\d|\.\d)")
SOURCE_DIRS = {".git", NOTES_DIR, REPORT_DIR, ".la-worktrees"}
REPORT_SUFFIXES = {".md", ".html", ".txt", ".csv"}
MAX_CITATION_FINDINGS = 10


def document_pages(path: Path) -> list[Page]:
    """Extract the document's text and divide it at its page markers."""
    return _document_pages(path, path.read_bytes())


def _document_pages(path: Path, data: bytes) -> list[Page]:
    if path.suffix.lower() == ".pdf" or data.startswith(b"%PDF-"):
        text, _ = extract_pdf(data)
    elif path.suffix.lower() == ".docx":
        text, _ = extract_docx(data)
    elif path.suffix.lower() in PPTX_SUFFIXES:
        text, _, _ = extract_pptx(data)
    else:
        text = data.decode("utf-8", errors="replace")
    return split_pages(text)


@dataclass
class AnswerCheck:
    citations: int = 0
    documents: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    unread_pages: list[str] = field(default_factory=list)
    numbers_unmatched: list[str] = field(default_factory=list)


@dataclass
class CitationReport(AnswerCheck):
    reports: list[str] = field(default_factory=list)
    web_read: int = 0
    web_cited: int = 0
    web_unread: list[str] = field(default_factory=list)
    review: dict | None = None

    @property
    def unsupported(self) -> list[str]:
        return self.review["unsupported"] if self.review is not None else []

    def verdict(self) -> str:
        if self.problems or self.unread_pages or self.web_unread or self.unsupported:
            return "citation problems"
        return "cited" if self.citations or self.web_cited else "uncited"

    def to_result(self) -> dict:
        return {key: value for key, value in vars(self).items() if key != "reports"}


def _quotes(line: str) -> list[str]:
    """The quoted passages of a line, straight quotes paired in order (a term like "plain" is a pair too)."""
    pieces = line.split('"')
    straight = pieces[1::2] if len(pieces) % 2 else pieces[1:-1:2]
    return [q for q in CURLY_QUOTE.findall(line) + straight if 12 <= len(q) <= 400]


def _normalized(text: str) -> str:
    text = re.sub(r"\^(\([^)\s]*\)|\S+?)(?=[\s,.;:)]|$)", " ", text)  # footnote marks: "leaderboard^10, BERT"
    return " ".join(re.sub(r"[^0-9a-z]+", " ", text.lower()).split())


def _cited_pages(bracket: str, *, answer: bool = False) -> list[int]:
    pages: list[int] = []
    groups = PAGE_REF.findall(bracket)
    if answer:
        groups.extend(CHINESE_PAGE_REF.findall(bracket))
        groups.extend(COMPACT_PAGE_REF.findall(bracket))
    for group in groups:
        for first, last in re.findall(r"(\d+)(?:\s*[-–—]\s*(\d+))?", group):
            low, high = int(first), int(last or first)
            pages += list(range(low, high + 1)) if 0 < high - low < 50 else [low]
    return pages


def _references(text: str) -> list[tuple[list[str], list[int]]]:
    return [([name.strip().replace("\\", "/") for name in FILE_NAME.findall(bracket)], pages)
            for bracket in BRACKET.findall(text) if (pages := _cited_pages(bracket, answer=True))]


def _document_names(text: str) -> dict[str, str]:
    names: dict[str, str] = {}
    references = _references(text)
    for files, _ in references:
        for name in files:
            names.setdefault(name.lower(), name)
    if any(not files for files, _ in references):
        for line in text.splitlines():
            if line.lstrip().startswith("|"):
                for parenthesized, code in TABLE_FILE_NAME.findall(line):
                    name = (parenthesized or code).strip().replace("\\", "/")
                    names.setdefault(name.lower(), name)
    return names


def _fragments(quote: str) -> list[str]:
    return [f for f in map(_normalized, re.split(r"\.\.\.|…", quote)) if f]


def _answer_quotes(line: str) -> Iterator[str]:
    """A translated quotation can contain several English terms without quoting an English passage."""
    return (quote for quote in _quotes(line) if not HAN.search(quote) and len(_normalized(quote).split()) >= 4)


def _number_key(number: str) -> str:
    return number.rstrip("%％").rstrip().replace(",", "")


def _unmatched_numbers(line: str, cited_text: str, integers: bool) -> list[str]:
    claimed = NUMBER.findall(re.sub(r"\[[^\[\]\n]*\]", " ", line))
    available = {_number_key(number) for number in NUMBER.findall(PAGE_MARKER.sub("", cited_text))}
    return list(dict.fromkeys(number for number in claimed
                              if (not number.isdecimal() or (integers and len(number) >= 2))
                              and _number_key(number) not in available))


def check_numbers(line: str, cited_text: str) -> list[str]:
    """Find decimal, percentage and grouped numbers claimed outside citations but absent from the page text."""
    return _unmatched_numbers(line, cited_text, integers=False)


def check_answer(text: str, documents: dict[str, list[Page] | str],
                 read_pages: dict[str, set[int]] | None = None) -> AnswerCheck:
    """Check page citations by line. A string in documents describes a resolution error."""
    names = _document_names(text)
    sources = {name.lower(): pages for name, pages in documents.items()}
    raw = {key: {page.number: page.text for page in pages}
           for key, pages in sources.items() if not isinstance(pages, str)}
    by_name = {key: {number: _normalized(body) for number, body in pages.items()} for key, pages in raw.items()}
    check = AnswerCheck(documents=list(names.values()))
    problems: list[str] = []
    unread: dict[str, None] = {}
    for line in text.splitlines():
        cited: dict[str, set[int]] = defaultdict(set)
        display = line.strip()[:160]
        for files, pages in _references(line):
            check.citations += 1
            if not files:
                if len(names) != 1:
                    problems.append(f"cites page {pages[0]} without naming the document: {display}")
                    continue
                files = list(names.values())
            for name in files:
                key = name.lower()
                if key not in by_name:
                    problem = sources.get(key, f"cites {name}, which is not in the working directory")
                    problems.append(problem)
                    continue
                document = by_name[key]
                for number in pages:
                    if number not in document:
                        problems.append(f"cites page {number}, which does not exist: {display}")
                    else:
                        cited[key].add(number)
                        if read_pages is not None and number not in read_pages[key]:
                            unread[f"{names[key]} page {number}"] = None
        if not cited:
            continue
        refs = [(key, n) for key, pages in cited.items() for n in sorted(pages)]
        cited_text = "\n".join(raw[key][n] for key, n in refs)
        if unmatched := check_numbers(line, cited_text):
            locations = "; ".join(f"{names[key]} page {n}" for key, n in refs)
            check.numbers_unmatched.extend(f"{number} ({locations})" for number in unmatched)
        spans = {key: " ".join(by_name[key][n] for n in sorted(pages)) for key, pages in cited.items()}
        for quote in _answer_quotes(line):
            fragments = _fragments(quote)
            if any(all(f in span for f in fragments) for span in spans.values()):
                continue
            for key, pages in cited.items():
                whole = " ".join(by_name[key].values())
                if all(f in whole for f in fragments):
                    elsewhere = next((n for n, body in by_name[key].items() if all(f in body for f in fragments)), None)
                    where = f"page {elsewhere} of {names[key]}" if elsewhere is not None else f"{names[key]}, across a page break"
                    refs = ", ".join(map(str, sorted(pages)))
                    problems.append(f'quote is on {where}, but the line cites page {refs}: "{quote[:120]}"')
                    break
            else:
                problems.append(f'quote not found in the document: "{quote[:120]}"')
    check.problems = list(dict.fromkeys(problems))[:MAX_CITATION_FINDINGS]
    check.unread_pages = list(unread)
    check.numbers_unmatched = list(dict.fromkeys(check.numbers_unmatched))[:MAX_CITATION_FINDINGS]
    return check


_SENTENCE_END = re.compile(BRACKET.pattern + r"|(?P<end>[。！？]|[.!?](?=\s|$))")
_LIST_ITEM = re.compile(r"^\s*(?:[-+*]|\d+[.)])\s+")


def _sentences(text: str) -> Iterator[str]:
    for line in text.splitlines():
        if _LIST_ITEM.match(line):
            yield line.strip()
            continue
        start = 0
        for match in _SENTENCE_END.finditer(line):
            if match["end"]:
                yield line[start:match.end()].strip()
                start = match.end()
        if line[start:].strip():
            yield line[start:].strip()


def citation_samples(texts: list[str], documents: dict[str, list[Page] | str]) -> list[tuple[str, str]]:
    """Pair each paraphrase with all of the page text it cited."""
    sources = {name: {page.number: page.text for page in pages}
               for name, pages in documents.items() if not isinstance(pages, str)}
    samples = []
    for text in texts:
        names = _document_names(text)
        default = list(names.values()) if len(names) == 1 else []
        for sentence in _sentences(text):
            refs = _references(sentence)
            if not refs or any(not (named or default) for named, _ in refs):
                continue
            cited = list(dict.fromkeys((name.lower(), number) for named, pages in refs
                                       for name in (named or default) for number in pages))
            if any(name not in sources or number not in sources[name] for name, number in cited):
                continue
            spans: dict[str, list[str]] = defaultdict(list)
            for name, number in cited:
                spans[name].append(sources[name][number])
            normalized = [_normalized(" ".join(pages)) for pages in spans.values()]
            if any(any(all(f in span for f in _fragments(quote)) for span in normalized)
                   for quote in _answer_quotes(sentence)):
                continue
            samples.append((sentence, "\n\n".join(sources[name][number] for name, number in cited)))
    return samples


def _noted_pages(ws: Workspace, path: Path) -> set[int]:
    notes = notes_path(ws.root, path)
    if not ws.contains(notes):
        return set()
    try:
        text = notes.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, UnicodeError):
        return set()
    source = re.search(r"^Source: (.+?)(?: \(\d+ pages\))?\. Written by readers", text, re.MULTILINE)
    relative = ws.display(path).lower()
    if source and source[1].lower() != relative:
        return set()
    aliases = {relative, path.name.lower()}
    return {number for names, numbers in _references(text)
            if not names or any(name.lower() in aliases for name in names) for number in numbers}


def cited_documents(ws: Workspace, texts: list[str], cache: dict[str, list[Page]],
                    reads: dict[str, set[int]]) -> tuple[dict[str, list[Page] | str], dict[str, set[int]]]:
    """Resolve cited paths within the workspace and reuse text extraction by content hash."""
    names = _document_names("\n".join(texts))
    documents: dict[str, list[Page] | str] = {}
    read_pages: dict[str, set[int]] = {}
    by_basename: dict[str, list[Path]] | None = None
    for key, name in names.items():
        try:
            path = ws.resolve(name)
            if not ws.contains(path) or not path.is_file():
                if by_basename is None:
                    by_basename = defaultdict(list)
                    for folder, dirs, files in os.walk(ws.root):
                        dirs[:] = [d for d in dirs if d not in SOURCE_DIRS]
                        for file in files:
                            by_basename[file.lower()].append(Path(folder) / file)
                matches = [candidate for candidate in by_basename[Path(key).name] if ws.contains(candidate)]
                if len(matches) != 1:
                    documents[key] = (f"{name} matches {len(matches)} files; cite it by its path" if matches else
                                      f"cites {name}, which is not in the working directory")
                    continue
                path = matches[0].resolve()
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if digest not in cache:
                cache[digest] = _document_pages(path, data)
            documents[key] = cache[digest]
            read_pages[key] = reads.get(ws.display(path), set()) | _noted_pages(ws, path)
        except (OSError, ValueError, PdfiumError, BadZipFile, ParseError) as error:
            documents[key] = f"could not read {name}: {error}"
    return documents, read_pages


def report_texts(ws: Workspace, written: list[str]) -> dict[str, str]:
    """Read the current text of report files written or edited in this task."""
    reports = {}
    for name in written:
        if name.startswith(f"{REPORT_DIR}/") and Path(name).suffix.lower() in REPORT_SUFFIXES:
            path = ws.resolve(name)
            if ws.contains(path) and path.is_file():
                reports[name] = path.read_text(encoding="utf-8-sig", errors="replace")
    return reports


def with_file_names(notes: str, name: str) -> str:
    """Give every citation the document's name: readers write it once and then just "[page 6, Table 4]".

    The notes are read next to other papers' notes, where a bare page number is ambiguous.
    """
    def named(match: re.Match[str]) -> str:
        inside = match.group(1)
        if not PAGE_REF.search(inside) or FILE_NAME.search(inside):
            return match.group(0)
        return f"[{name}, {inside.strip()}]"

    return BRACKET.sub(named, notes)


def check_citations(notes: str, name: str, pages: list[Page]) -> str:
    """Check the notes against the document: cited pages exist, and each quote is on the page it cites.

    A citation is a bracket that names a page; one naming another file is counted, not checked. A
    quote (four words or more) counts as found when it is on the pages its line cites, ignoring case,
    punctuation and an ellipsis. Returns a short report (one line, plus the problems found).
    """
    raw = {p.number: p.text for p in pages}
    by_number = {number: _normalized(text) for number, text in raw.items()}
    whole = " ".join(by_number.values())
    numbers = [n for n in by_number if n]
    citations = bad_pages = other_files = 0
    problems: list[str] = []
    quotes = found = unplaced = 0
    unmatched_numbers: list[str] = []
    numbers_section = False
    stem = Path(name).stem.lower()
    for line in notes.splitlines():
        if line.strip().startswith("### "):
            numbers_section = line.strip().lower() == "### numbers"
        cited: list[int] = []
        for bracket in BRACKET.findall(line):
            refs = _cited_pages(bracket)
            if not refs:
                continue  # "[13]", a reference number, is not a page citation
            citations += 1
            files = [f.strip().lower() for f in FILE_NAME.findall(bracket)]
            if files and not any(stem in f or f in name.lower() for f in files):
                other_files += 1
                continue
            missing = [n for n in refs if numbers and n not in by_number]
            if missing:
                bad_pages += 1
                problems.append(f"cites page {missing[0]}, which does not exist: {line.strip()[:160]}")
            cited += [n for n in refs if n in by_number]
        if cited:
            cited = sorted(set(cited))
            cited_text = "\n".join(raw[n] for n in cited)
            if unmatched := _unmatched_numbers(line, cited_text, numbers_section):
                locations = "; ".join(f"{name} page {n}" for n in cited)
                unmatched_numbers.extend(f"number not found on the cited page: {n} ({locations})" for n in unmatched)
        for quote in _quotes(line):
            if len(_normalized(quote).split()) < 4:
                continue  # a term in quotes, not a quotation
            quotes += 1
            fragments = _fragments(quote)
            span = " ".join(by_number[n] for n in sorted(set(cited)))  # a quote may run across a page break
            if cited and all(f in span for f in fragments):
                found += 1
            elif not cited and all(f in whole for f in fragments):
                unplaced += 1  # in the document, on a line that names no page: a term or title, mostly
            elif all(f in whole for f in fragments):
                elsewhere = [n for n in numbers if all(f in by_number[n] for f in fragments)]
                where = f"page {elsewhere[0]}" if elsewhere else "the document, across a page break"
                cites = "page " + ", ".join(map(str, sorted(set(cited)))) if cited else "no page"
                problems.append(f'quote is on {where}, but the line cites {cites}: "{quote[:120]}"')
            else:
                problems.append(f'quote not found in the document: "{quote[:120]}"')
    summary = f"{citations} citation(s)"
    if numbers:
        summary += f", {bad_pages} to a page that does not exist" if bad_pages else ", all to existing pages"
    if other_files:
        summary += f"; {other_files} name another file"
    summary += f"; {quotes} quote(s), {found} found on the cited page" if quotes else "; no quotes"
    if unplaced:
        summary += f", {unplaced} in the document on a line without a page"
    if not citations:
        problems.insert(0, "the notes cite no pages")
    if unmatched_numbers:
        summary += f"; {len(unmatched_numbers)} number(s) not found on the cited page"
        problems.extend(unmatched_numbers)
    return summary + "".join(f"\n- {p}" for p in problems[:10])


# ----- the notes file --------------------------------------------------------


def notes_path(root: Path, document: Path) -> Path:
    """``notes/<document stem>.md`` (a name that is safe on every file system)."""
    stem = re.sub(r"[^\w.-]+", "-", document.stem).strip("-.") or "document"
    return root / NOTES_DIR / f"{stem[:80]}.md"


def _question_key(question: str) -> str:
    return " ".join(question.lower().split())


def _section_header(question: str, digest: str, model: str, detail: str) -> str:
    return f"## Question: {' '.join(question.split())}\n<!-- source {digest} · reader {model} · {detail} -->\n"


def saved_notes(path: Path, question: str, digest: str) -> str | None:
    """The notes saved earlier for this question on this version of the document, if any."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for section in text.split("\n## Question: ")[1:]:
        title, _, body = section.partition("\n")
        if _question_key(title) == _question_key(question) and f"source {digest}" in body.split("\n", 1)[0]:
            return body.split("\n", 1)[1].strip() if "\n" in body else ""
    return None


MAX_INDEX_CHARS = 3000
MAX_INDEX_QUESTION = 160
DOCUMENT_INDEX_HEAD = (
    "## Documents in the working directory\n"
    "Listed by the program at the start of this task: title, pages, and whether readers have notes on it."
)


def _load_document_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or any(
        not isinstance(entries, dict) or any(
            not isinstance(item, dict) or not isinstance(item.get("sha256"), str)
            or not isinstance(item.get("title"), str) or type(item.get("pages")) is not int
            for item in entries.values())
        for entries in data.values()
    ):
        return {}
    return data


def _save_document_cache(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            json.dump(data, handle, ensure_ascii=False)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _document_details(path: Path, data: bytes) -> dict:
    title, count = "", 0
    try:
        if path.suffix.lower() == ".pdf":
            pdf = PdfDocument(data)
            try:
                title, count = pdf.get_metadata_value("Title").strip(), len(pdf)
            finally:
                pdf.close()
            title_key = re.sub(r"\W+", "", title.lower())
            if (title.lower().startswith("microsoft word -")
                    or title_key in {re.sub(r"\W+", "", part.lower()) for part in (path.name, path.stem)}):
                title = ""
        if not title:  # Word and PowerPoint have none above: their first line stands in
            pages = _document_pages(path, data)
            if path.suffix.lower() in PPTX_SUFFIXES:
                count = max((page.number for page in pages), default=0)
            title = next((line.strip().lstrip("# ") for page in pages
                          for line in PAGE_MARKER.sub("", page.text).splitlines() if line.strip()), "")
    except (PdfiumError, BadZipFile, ParseError, ValueError):
        title = path.stem  # An unreadable document can still be listed by name.
    return {"sha256": hashlib.sha256(data).hexdigest(), "title": (title or path.stem)[:120], "pages": count}


def _document_notes(ws: Workspace, path: Path, digest: str) -> str:
    notes = notes_path(ws.root, path)
    if not ws.contains(notes) or not notes.is_file():
        return "no notes"
    text = notes.read_text(encoding="utf-8-sig", errors="replace")
    sections = text.split("\n## Question: ")[1:]
    source = f"source {digest[:12]}"
    questions = sum(source in section.partition("\n")[2].split("\n", 1)[0] for section in sections)
    if questions:
        return f"notes: {questions} question(s)"
    return "notes on an older version" if sections else "no notes"


def documents_index(root: Path) -> str:
    """A bounded inventory, with metadata cached by workspace and file stat."""
    ws = Workspace(root)
    excluded = SOURCE_DIRS | {"node_modules"}
    paths = []
    for folder, dirs, names in os.walk(ws.root):
        dirs[:] = [d for d in dirs if d not in excluded and not d.startswith(".")]
        paths.extend(path for name in names if (path := Path(folder) / name).suffix.lower() in DOCUMENT_SUFFIXES
                     and ws.contains(path))
    paths.sort(key=lambda path: path.relative_to(ws.root).as_posix())
    if not paths:
        return ""
    cache_path = home_dir() / "cache" / "documents.json"
    cache = _load_document_cache(cache_path)
    root_key = str(ws.root)
    old = cache.get(root_key, {})
    current = {}
    entries = [DOCUMENT_INDEX_HEAD]
    short = [DOCUMENT_INDEX_HEAD]
    for path in paths:
        name = path.relative_to(ws.root).as_posix()
        short.append(f"- {name}")
        stat = path.stat()
        key = json.dumps((name, stat.st_size, stat.st_mtime_ns), ensure_ascii=False)
        info = old[key] if key in old else _document_details(path, path.read_bytes())
        current[key] = info
        unit = "slides" if path.suffix.lower() in PPTX_SUFFIXES else "pages"
        pages = f" · {info['pages']} {unit}" if info["pages"] else ""
        notes = _document_notes(ws, path, info["sha256"])
        entries.append(f"- {name} — {info['title']}{pages} · {notes}")
    if current != old:
        cache[root_key] = current
        _save_document_cache(cache_path, cache)
    full = "\n".join(entries)
    if len(full) <= MAX_INDEX_CHARS:
        return full
    paths_only = "\n".join(short)
    if len(paths_only) <= MAX_INDEX_CHARS:
        return paths_only
    kept, size = [DOCUMENT_INDEX_HEAD], len(DOCUMENT_INDEX_HEAD)
    for index, entry in enumerate(short[1:]):
        more = f"({len(paths) - index} more documents; Glob **/*.pdf)"
        if size + len(entry) + len(more) + 2 > MAX_INDEX_CHARS:
            break
        kept.append(entry)
        size += len(entry) + 1
    return "\n".join([*kept, more])


def notes_index(root: Path) -> str:
    """What ``notes/`` already answers, for the first message of a research task, or ``""``.

    Measured: a new chat asked to summarize a paper went Glob, Read the first lines, ReadPaper -- ten
    minutes of a reader on a local GPU -- with notes on that paper sitting in ``notes/``. The system
    prompt says to read them first, but the model never looked. So the program lists them: each file,
    its document, the questions it answers, and whether the document changed since.
    """
    ws = Workspace(root)
    folder = root / NOTES_DIR
    files = sorted(folder.glob("*.md")) if ws.contains(folder) and folder.is_dir() else []
    entries: list[str] = []
    for path in files:
        if not ws.contains(path):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        source = re.search(r"^Source: (.+?)(?: \(\d+ pages\))?\. Written by readers", text, re.MULTILINE)
        document = source.group(1) if source else ""
        current = ""
        if document and ws.contains(root / document) and (root / document).is_file():
            current = hashlib.sha256((root / document).read_bytes()).hexdigest()[:12]
        questions = []
        for section in text.split("\n## Question: ")[1:]:
            title, _, body = section.partition("\n")
            stale = current and f"source {current}" not in body.split("\n", 1)[0]
            title = title if len(title) <= MAX_INDEX_QUESTION else title[:MAX_INDEX_QUESTION] + "…"
            questions.append(f"  - {title}" + (" (on an older version of the document)" if stale else ""))
        if not questions:
            continue
        gone = " (the document is no longer there)" if document and not current else ""
        entries.append(f"- {NOTES_DIR}/{path.name} — {document or '?'}{gone}\n" + "\n".join(questions))
    if not entries:
        return ""
    head = ("## Notes already in notes/ (from earlier tasks)\n"
            "Readers have answered these questions before. Read a notes file when it covers what you need, "
            "and give a paper to ReadPaper only for what the notes do not answer.")
    out, size = [head], len(head)
    for entry in entries:
        size += len(entry) + 1
        if size > MAX_INDEX_CHARS:
            out.append(f"({len(entries) - len(out) + 1} more notes files; Glob {NOTES_DIR}/*.md)")
            break
        out.append(entry)
    return "\n".join(out)


def save_notes(path: Path, display: str, page_count: int, question: str, digest: str, model: str,
               detail: str, body: str) -> None:
    """Add a section for *question* to the document's notes file (created with a header the first time)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    head = "" if path.exists() else (
        f"# Notes: {Path(display).name}\n\nSource: {display}"
        + (f" ({page_count} pages)" if page_count else "") + ". Written by readers; each section answers one question.\n")
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"{head}\n{_section_header(question, digest, model, detail)}\n{body.strip()}\n")


# ----- the tool --------------------------------------------------------------


def make_read_paper_tool(ws: Workspace, reader: Reader, budget: Callable[[], int],
                         cap: Callable[[], int] = lambda: READER_CONTEXT, parallel: int = 1) -> Tool:
    """ReadPaper: a reader reads one document for a question; its notes are saved and returned.

    Args:
        reader: Runs one reader (``agent.delegation.make_reader``).
        budget: What is left of the caller's window for a sub-agent right now.
        cap: The largest window a reader gets even when more is left.
        parallel: How many ReadPaper calls of one turn the caller runs at once (only said in the description).
    """
    def read_paper(file_path: str, question: str, again: bool = False) -> str:
        question = question.strip()
        if not question:
            raise ToolError("question must say what the reader should find out from this document")
        path = ws.readable(file_path)
        if not path.is_file():
            raise ToolError(f"file not found: {ws.display(path)}")
        data = path.read_bytes()
        display = ws.display(path)
        try:
            pages = document_pages(path)
        except Exception as e:
            raise ToolError(f"could not extract the text of {display}: {e}") from None
        page_count = max((p.number for p in pages), default=0)
        if not pages:
            raise ToolError(f"{display} has no text layer; look at its pages with Read(page_number=N)")
        digest = hashlib.sha256(data).hexdigest()[:12]
        target = ws.writable(str(notes_path(ws.root, path)), WRITABLE_DIRS)
        shown = ws.display(target)
        earlier = None if again else saved_notes(target, question, digest)
        if earlier is not None:
            return (f"Notes on {display} for this question were saved earlier in {shown}; the document has not "
                    f"changed since (pass again=true to read it again):\n\n{_clipped(earlier, shown)}")

        available = budget()
        if available < MIN_SUBTASK_CONTEXT:
            return NO_ROOM.format(budget=max(0, available), minimum=MIN_SUBTASK_CONTEXT)
        window = min(available, max(MIN_SUBTASK_CONTEXT, cap()))
        limit = part_limit(window)
        if limit < MIN_PART_TOKENS:
            return NO_ROOM.format(budget=available, minimum=READER_OVERHEAD + READER_REPLY + MIN_PART_TOKENS)
        groups = parts(pages, limit)
        name = path.name
        size = f"{page_count} pages" if page_count else "a document without page numbers"
        sections: list[str] = []
        steps = tokens = 0
        model = ""
        complete = True
        for index, group in enumerate(groups):
            span = _span(group)
            part = f", part {index + 1} of {len(groups)} (pages {span})" if len(groups) > 1 else ""
            notes_so_far = EARLIER_NOTES.format(span=_span([p for g in groups[:index] for p in g]),
                                                notes="\n\n".join(sections)) if sections else ""
            opening = READER_TASK.format(
                question=question, file=display, pages=size, part=part, name=name, earlier=notes_so_far,
                span=span, text="\n\n".join(p.text for p in group),
                where=f"pages {span}" if len(groups) > 1 else "this document",
            )
            headline = f"Read {name}" + (f" (pages {span})" if len(groups) > 1 else "")
            report = reader(display, question, opening, headline, window)
            steps += report.steps
            tokens += report.tokens
            model = report.model
            complete = complete and report.success
            notes = report.notes.strip() or "(the reader returned no notes)"
            sections.append(f"#### Pages {span}\n\n{notes}" if len(groups) > 1 else notes)
        body = with_file_names("\n\n".join(sections), name)
        check = check_citations(body, name, pages)
        detail = f"{len(groups)} part(s), window {window:,}" + ("" if complete else " · a reader did not finish")
        target = ws.writable(str(target), WRITABLE_DIRS)
        save_notes(target, display, page_count, question, digest, model, detail,
                   f"{body}\n\n**Citation check:** {check}")
        verdict = "" if complete else " (a reader did not finish, so these notes may be incomplete)"
        return (f"Notes on {display} ({size}), saved in {shown}{verdict}:\n\n{_clipped(body, shown)}\n\n"
                f"[citation check: {check}]\n"
                f"[{len(groups)} reader(s) used {steps} step(s) and {tokens:,} tokens of their own context]")

    return Tool(
        "ReadPaper",
        "Give one document (PDF, Word, PowerPoint or text) and a research question to a reader: a sub-agent with "
        "its own context that reads the whole document and returns notes in which every item cites [file, page N] "
        "([file, slide N] for a deck). "
        f"The notes are saved in {NOTES_DIR}/<document>.md, and the same question on an unchanged document "
        "returns the saved notes without reading again. A long document is read in parts." + (
            f" ReadPaper calls made in the same turn run at the same time (up to {parallel})." if parallel > 1 else ""),
        {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "The document to read."},
                "question": {
                    "type": "string",
                    "description": "What to find out from this document, specifically: the claims, numbers and terms you need.",
                },
                "again": {"type": "boolean", "description": "Read it again even if notes for this question are saved."},
            },
            "required": ["file_path", "question"],
        },
        read_paper,
    )


def _clipped(notes: str, path: str) -> str:
    if len(notes) <= MAX_RETURNED_CHARS:
        return notes
    return notes[:MAX_RETURNED_CHARS] + f"\n[... {len(notes) - MAX_RETURNED_CHARS:,} more characters in {path}]"
